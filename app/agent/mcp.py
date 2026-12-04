"""Private FastMCP transport; the authenticated actor is bound by the host."""
import asyncio
import logging
from contextlib import AsyncExitStack, asynccontextmanager
from copy import deepcopy
from functools import lru_cache
from datetime import timedelta
from pydantic import ValidationError
from app.agent.tools import TOOLS, available_tools, READ_ONLY, PARALLEL_READS
from app.agent.schemas import result_contract
from app.agent.operations import stable_id
from app.agent.state import Flows, destructive, end, CONFIRMATION_REQUIRED, COMPLETED, CANCELLED
from app.domain.models import User, Family, DialogFlow, now
from app.domain.services import Services, DomainError, require
from app.security import redact_data, model_secrets

@lru_cache(maxsize=2)
def _definitions(role):
    return tuple({'name': t.name, 'description': t.description, 'inputSchema': t.definition()['function']['parameters']}
                 for t in available_tools(role))


def definitions(role):
    # No caller may mutate the process-wide role catalogue.
    return deepcopy(list(_definitions(role)))


@lru_cache(maxsize=2)
def allowed_names(role):
    return frozenset(t['name'] for t in _definitions(role))


def tool_outcome(result):
    outcome = result_contract(result).model_dump()
    if isinstance(result, dict) and result.get('status') == 'queued':
        outcome['status'] = 'queued'
    if isinstance(result, dict) and result.get('unavailable'):
        outcome['status'] = 'partial'
    return outcome


def confirmation_text(row):
    return row.payload['message'] + '\nПодтвердите кнопкой или ответьте «да» / «нет» на это сообщение.'


async def _flow_receipt(ident):
    return {'flow_id': ident, 'flow_status': 'confirmation_required'}


class ToolServer:
    def __init__(self, sessions, registry, journal, settings, user, family_id, rid):
        self.sessions, self.registry, self.journal, self.settings = sessions, registry, journal, settings
        self.user, self.family_id, self.rid = user, family_id, rid
        self.flows = Flows(sessions, settings, registry, journal)
        self.prior_request_ids = []
        self.goal = None
        self.allowed_goals = None
        self.plan_dependencies = []
        self.user_text = ""

    async def service(self, s):
        actor = await s.get(User, self.user.id)
        family = await s.get(Family, self.family_id)
        require(actor and family and actor.family_id == self.family_id and actor.role == self.user.role,
                'Доступ изменился.', 'forbidden')
        return Services(s, actor, family, self.settings.task_recovery_days)

    async def snapshot(self, svc, name, args):
        if name == 'shopping_batch':
            await svc.lock_shopping()
            rows = await svc.shopping_selection(args['scope'], args['item_ids'])
            labels = ', '.join(r['title'] for r in rows)[:1200]
            return stable_id(rows), f'Удалить {len(rows)} позиций: {labels}?'
        return await self.flows.snapshot(svc, name, args)

    async def execute(self, name, arguments):
        try:
            async with self.sessions.begin() as s:
                svc = await self.service(s)
                require(name in allowed_names(svc.u.role), 'Инструмент недоступен.', 'forbidden')
                require(self.allowed_goals is None or name in READ_ONLY or name in self.allowed_goals, 'Действие вне сохраненного шага.', 'forbidden')
                args = TOOLS[name].schema.model_validate(arguments).model_dump(mode='json')
                if name == 'study_answer':
                    require(args['answer'].strip() in getattr(self, 'user_text', '').strip() and bool(args['answer'].strip()),
                            'Используйте фактический ответ ученика из текущего сообщения.', 'validation_error')
                if name in READ_ONLY:
                    result = await self.registry.execute(svc, name, args)
                else:
                    # Reject replays before offering a second confirmation or doing a write.
                    from app.domain.models import AgentOperation
                    from app.agent.operations import operation_id
                    prior = await s.get(AgentOperation, operation_id(self.rid, name, args))
                    for prior_id in self.prior_request_ids:
                        if prior: break
                        prior = await s.get(AgentOperation, operation_id(prior_id, name, args))
                    if prior:
                        return tool_outcome(prior.result)
                    duplicate = name in ('add_to_shopping_list', 'add_shopping_items') and bool(
                        await svc.shopping_duplicates(args.get('titles') or [args['title']]))
                    if duplicate or destructive(name, args) or name == 'shopping_batch' and args['action'] == 'delete':
                        digest, message = await self.snapshot(svc, name, args)
                        row = await self.flows.create(svc, CONFIRMATION_REQUIRED,
                            {'mcp': True, 'tool': name, 'args': args, 'snapshot': digest, 'message': message,
                             'goal': self.goal, 'allowed_goals': sorted(self.allowed_goals) if self.allowed_goals is not None else None, 'request_ids': list(dict.fromkeys([*self.prior_request_ids, self.rid]))},
                            timedelta(minutes=self.settings.destructive_confirmation_minutes))
                        if self.allowed_goals is not None:
                            await self.journal.mutate(s, self.rid, 'dialog_action', {'confirmation': row.id},
                                lambda: _flow_receipt(row.id))
                        return {'status': 'confirmation_required', 'data': {'id': row.id, 'revision': row.revision},
                                'message': confirmation_text(row)}
                    result = await self.journal.mutate(s, self.rid, name, args,
                        lambda: self.registry.execute(svc, name, args))
                if isinstance(result, dict) and result.get('pending_approval'):
                    await self.flows.waiting_parent(svc, name, args, result)
            return tool_outcome(result)
        except ValidationError:
            return {'status': 'validation_error', 'message': 'Некорректные параметры. Проверьте схему инструмента.'}
        except DomainError as exc:
            return {'status': exc.code, 'message': str(exc)}
        except Exception:
            return {'status': 'error', 'message': 'Операция не подтверждена: техническая ошибка.'}

    async def confirm(self, ident, revision, accepted):
        """Only authenticated Telegram callback/reply can authorize a saved snapshot."""
        async with self.sessions.begin() as s:
            svc = await self.service(s)
            row = await s.get(DialogFlow, ident, with_for_update=True)
            require(row and row.user_id == svc.u.id and row.family_id == svc.f.id and row.active and
                    row.status == CONFIRMATION_REQUIRED and row.payload.get('mcp') and row.revision == revision and
                    row.expires_at > now(), 'Подтверждение устарело или недоступно.', 'conflict')
            if not accepted:
                end(row, CANCELLED)
                return 'Действие отменено.', None, None
            name, args = row.payload['tool'], row.payload['args']
            goals = row.payload.get('allowed_goals')
            self.allowed_goals = set(goals) if goals is not None else None
            require(self.allowed_goals is None or name in self.allowed_goals, 'Действие вне сохраненного шага.', 'forbidden')
            require(name in allowed_names(svc.u.role))
            digest, _ = await self.snapshot(svc, name, args)
            require(digest == row.payload['snapshot'], 'Данные изменились. Запросите действие заново.', 'conflict')
            async def perform():
                if name == 'add_to_shopping_list':
                    return await svc.add_item(args['title'], allow_duplicates=True)
                if name == 'add_shopping_items':
                    return await svc.add_items(args['titles'], allow_duplicates=True)
                return await self.registry.execute(svc, name, args)
            result = await self.journal.mutate(s, self.rid, name, args, perform)
            if isinstance(result, dict) and result.get('pending_approval'):
                await self.flows.waiting_parent(svc, name, args, result)
            goal, original = row.payload.get('goal'), row.payload.get('request_ids', [])
            if self.allowed_goals is not None:
                from app.agent.plans import context_data
                row.payload = {**row.payload, 'plan_context': context_data([(name,result)], self.allowed_goals, self.settings)}
                goal = None  # Resume the saved plan explicitly, not via a second copy of this step.
            end(row, COMPLETED)
        from app.agent.orchestrator import render
        return render(name, result), goal, original

@lru_cache(maxsize=1)
def configure_mcp():
    # FastMCP installs its own Rich handlers on import. Route SDK messages through
    # the application's allowlisted JSON formatter instead of logging tool payloads.
    import fastmcp
    fastmcp.settings.log_enabled = False
    for name in ('fastmcp', 'mcp'):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True
        logger.setLevel(logging.WARNING)


@asynccontextmanager
async def open_client(host):
    """One private in-memory MCP session for this authenticated request.

    Use the original flat Pydantic JSON schemas; no inferred kwargs or actor IDs.
    The adapter does not replace ToolServer.execute or its transaction checks.
    """
    configure_mcp()
    from fastmcp import Client, FastMCP
    from fastmcp.tools.tool import Tool, ToolResult
    from mcp.types import ToolAnnotations

    class BoundTool(Tool):
        async def run(self, arguments):
            outcome = await host.execute(self.name, arguments)
            safe = redact_data(outcome, model_secrets(host.settings))
            return ToolResult(structured_content=safe)

    mcp = FastMCP('sputnik', mask_error_details=True)
    for spec in definitions(host.user.role):
        mcp.add_tool(BoundTool(name=spec['name'], description=spec['description'],
                               parameters=spec['inputSchema'],
                               annotations=ToolAnnotations(readOnlyHint=spec['name'] in PARALLEL_READS)))
    async with Client(mcp) as client:
        yield client


class MCPClient:
    def __init__(self, server):
        self.server = server
        self._stack = AsyncExitStack()
        self._lock = asyncio.Lock()
        self._client = None

    async def __aenter__(self):
        await self._stack.__aenter__()
        return self

    async def __aexit__(self, *exc):
        try:
            return await self._stack.__aexit__(*exc)
        finally:
            self._client = None

    async def tools(self):
        # The same catalogue registers FastMCP tools and builds model definitions.
        # No handshake/discovery round trip is needed on each user message.
        return [{'type': 'function', 'function': {'name': t['name'], 'description': t['description'],
                 'parameters': t['inputSchema']}} for t in definitions(self.server.user.role)]

    async def connect(self):
        async with self._lock:
            if self._client is None:
                self._client = await self._stack.enter_async_context(open_client(self.server))
            return self._client

    async def call(self, name, args):
        if name not in allowed_names(self.server.user.role):
            return {'status': 'forbidden', 'message': 'Инструмент недоступен.'}
        try:
            client = await self.connect()
            result = await client.call_tool_mcp(name, args)
            if result.isError or not isinstance(result.structuredContent, dict) or not isinstance(result.structuredContent.get('status'), str):
                raise DomainError('Операция не подтверждена: ошибка MCP.')
            return result.structuredContent
        except DomainError:
            raise
        except Exception:
            # Never include raw SDK exception text (may contain arguments or secrets).
            raise DomainError('Операция не подтверждена: ошибка MCP.') from None
