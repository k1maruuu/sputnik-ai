"""One model, one bounded tool loop. No intent router or specialist handoffs."""
import asyncio
import json
import re
import time
from contextlib import asynccontextmanager
from uuid import uuid4
from app import observability as obs
from app.agent.context import load_context
from app.agent.budget import history_limit
from app.agent import drafts
from app.agent.history import clean
from app.agent.mcp import MCPClient, ToolServer
from app.agent.operations import Journal, stable_id
from app.agent.receipts import receipt_answer, render
from app.agent.prompts import SYSTEM_PROMPT
from app.agent.tools import READ_ONLY, PARALLEL_READS
from app.agent.state import Flows
from app.agent.plans import Plans, COMMANDS, context_data
from app.security import redact_data, redact_text, model_secrets
from app.domain.services import DomainError, require
from app.integrations.llm import LLMError, UsageTrace, trace_context


class Agent:
    def __init__(self, llm, registry, sessionmaker, *, lock_sessions=None):
        self.llm, self.registry, self.sessions = llm, registry, sessionmaker
        self.lock_sessions = lock_sessions if lock_sessions is not None else sessionmaker
        self.journal = Journal(sessionmaker)
        self.flows = Flows(sessionmaker, llm.settings, registry, self.journal)
        self.slots = asyncio.Semaphore(llm.settings.agent_concurrency)

    @asynccontextmanager
    async def slot(self):
        with obs.phase('agent_queue'):
            await self.slots.acquire()
        try:
            yield
        finally:
            self.slots.release()

    async def run(self, user, family, text, history=None, request_id=None, *, action=None, direct_tool=None, source_text=None):
        # request_id is assigned by the trusted gateway, not the model.
        rid = stable_id(user.id, family.id, request_id or uuid4().hex)
        settings = self.llm.settings
        started = time.monotonic()
        status = 'failed'
        trace = UsageTrace()
        token = trace_context.set(trace)
        obs.event('agent.started',model=settings.agent_model)
        try:
            async with asyncio.timeout(settings.agent_timeout):
                async with self.slot():
                    async with self.lock_sessions.begin() as lock_session:
                        with obs.phase('request_lock'):
                            locked = await self.journal.lock(lock_session, rid)
                        if not locked:
                            raise DomainError('Этот запрос уже обрабатывается.')
                        with obs.phase('journal_start'):
                            row, fresh = await self.journal.start(rid, user)
                        if row.answer is not None:
                            status = 'replayed'
                            return row.answer
                        if not fresh:
                            # Never repeat a partially committed operation after a restart.
                            committed = await self.journal.receipts(rid)
                            answer = receipt_answer(committed, 'Предыдущий запрос был прерван. Неподтвержденные шаги не повторены.')
                            status = 'partial'
                        else:
                            server = ToolServer(self.sessions, self.registry, self.journal, settings, user, family.id, rid)
                            server.user_text = text if source_text is None else source_text
                            server.goal = clean(server.user_text, settings)
                            try:
                                if direct_tool is not None:
                                    handled = await self._direct_tool(server, direct_tool, text)
                                else:
                                    handled = await self._legacy_control(server, text, action, lock_session)
                                if handled is not None:
                                    answer, status = handled
                                elif action is not None:
                                    ident, revision, decision = action
                                    if decision not in ('confirm', 'reject'):
                                        raise DomainError('Кнопка устарела. Запросите действие заново.')
                                    answer, goal, original = await server.confirm(ident, revision, decision == 'confirm')
                                    status = 'completed'
                                    if goal and original:
                                        server.prior_request_ids = list(dict.fromkeys(original))
                                        server.goal = goal
                                        prior = [receipt for ident in [*original,rid] for receipt in await self.journal.receipts(ident)]
                                        follow, status = await self._loop(server, goal, request_id, prior=prior)
                                        answer = answer + '\n\n' + follow if follow != answer else answer
                                else:
                                    answer, status = await self._loop(server, text, request_id)
                            except DomainError as exc:
                                answer = receipt_answer(await self.journal.receipts(rid), str(exc))
                                status = 'partial'
                            except Exception:
                                answer = receipt_answer(await self.journal.receipts(rid), 'Запрос прерван. Остальные действия не подтверждены.')
                                status = 'partial'
                        with obs.phase('journal_finish'):
                            await self.journal.finish(rid, answer, status, {'models': trace.models, 'requests': trace.requests,
                                'tokens_used': trace.tokens, 'unknown_usage': trace.unknown_usage, 'model_usage': trace.by_model,
                                'duration_ms': int((time.monotonic()-started)*1000)})
                        return answer
        except TimeoutError:
            status = 'partial'
            answer = receipt_answer(await self.journal.receipts(rid), 'Время выполнения истекло. Остальные действия не подтверждены.')
            # The request lock is released; a replay will recover the durable receipts.
            return answer
        finally:
            trace_context.reset(token)
            obs.event('agent.completed' if status in ('completed','waiting','replayed') else 'agent.failed', status=status, duration_ms=int((time.monotonic()-started)*1000))
            obs.SCENARIOS.labels(status).inc()
            obs.AGENT_DURATION.observe(time.monotonic() - started)
            obs.AGENT_LLM_ATTEMPTS.observe(trace.requests)

    async def _direct_tool(self, server, direct_tool, text):
        name, args = direct_tool[:2]
        query = direct_tool[2] if len(direct_tool) > 2 else ''
        require(name in ('get_tasks','get_reports','mark_task_done','explain_homework_topic','add_shopping_items'),
                'Недоступная команда.', 'forbidden')
        async with self.sessions.begin() as s:
            svc = await server.service(s)
            async def perform():
                pending, validated = await self.flows.prepare(svc, name, args, query=query, source=text)
                if pending:
                    return {**pending, 'final_status': 'waiting'}
                result = await self.registry.execute(svc, name, validated)
                return {'message': render(name, result), 'final_status': 'completed'}
            outcome = await self.journal.mutate(s, server.rid, 'dialog_action', {'direct': name, 'args': args, 'query': query}, perform)
        return outcome['message'], outcome['final_status']

    async def _legacy_control(self, server, text, action, lock_session):
        """Keep dev_al's saved dialogs/plans usable during the transition."""
        command = text.strip().split(maxsplit=1)[0].casefold() if text.strip() else ''
        if command in COMMANDS and action is None:
            plans = Plans(self.sessions, self.journal, self.llm.settings)
            async with self.sessions() as s:
                svc = await server.service(s)
                user, family = svc.u, svc.f
            async def step(request, rid, goals, dependencies):
                child = ToolServer(self.sessions, self.registry, self.journal, self.llm.settings, user, family.id, rid)
                child.goal = clean(request, self.llm.settings)
                child.user_text = request
                child.allowed_goals = set(goals)
                child.plan_dependencies = dependencies
                response, status = await self._loop(child, request, None)
                return response, status, context_data(child.results, goals, self.llm.settings)
            return await plans.handle(user, family, text, lock_session, step, control_rid=server.rid)
        controls = {'/resume','/pause','/cancel','/new','/forget'}
        async with self.sessions.begin() as s:
            svc = await server.service(s)
            rows = await self.flows.rows(svc)
            row = next((r for r in rows if r.id == action[0]), None) if action else next((r for r in rows if r.active), None)
            if action and row and row.payload.get('agent_draft') and action[2] not in ('resume','pause','cancel'):
                raise DomainError('Кнопка устарела. Запросите действие заново.', 'conflict')
            if action and row and row.payload.get('mcp') and action[2] in ('confirm','reject'):
                return None  # MCP verifies the exact saved snapshot itself.
            if action and row is None:
                raise DomainError('Кнопка устарела. Запросите действие заново.', 'conflict')
            if command in controls or action or (row and not row.payload.get('mcp')):
                handled = await self.flows.intercept(svc, text, server.rid, action)
            else:
                handled = None
        if not handled or handled.get('route_new'):
            return None
        answer, status = handled['message'], handled.get('final_status', 'waiting')
        if handled.get('next_request'):
            # Existing queued request is user-authored, not a model instruction.
            follow, status = await self._loop(server, handled['next_request'], None)
            answer += '\n\n' + follow
        return answer, status

    async def _loop(self, server, text, request_id, prior=None):
        settings = self.llm.settings
        # Use the cached quota only. Old approval invalidation must precede any
        # external model I/O, including a failed quota refresh.
        mode = self.llm.cached_budget_mode()
        with obs.phase('context'):
            async with self.sessions.begin() as s:
                svc = await server.service(s)
                context = await load_context(svc, settings, exclude=request_id, history_chars=history_limit(settings, mode))
                if context['pending_confirmations'] and not prior:
                    converted = await drafts.invalidate_pending(server, svc)
                    context['pending_confirmations'] = []
                    context['saved_requests'] = [*converted, *context.get('saved_requests', [])]
                    context['pending_confirmation_note'] = 'Старые кнопки подтверждения недействительны. Ничего не исполнено по ним. При исправлении или продолжении выбери сохранённую просьбу через resume_request и запроси новое подтверждение с актуальными параметрами.'
        if server.draft_id:
            context['saved_requests'] = [r for r in context.get('saved_requests', []) if r['id'] != server.draft_id]
        if prior:
            context['already_committed'] = redact_data([{'tool': n, 'result': r} for n,r in prior], model_secrets(settings))
            text = 'Продолжи только оставшиеся шаги исходной задачи после подтвержденного действия. Не повторяй выполненное. Исходная задача: ' + text
        async with MCPClient(server) as client:
            with obs.phase('tool_catalogue'):
                tools = await client.tools()
            goals = getattr(server, 'allowed_goals', None)
            if goals is not None:
                tools = [t for t in tools if t['function']['name'] in READ_ONLY or t['function']['name'] in goals]
                context['plan_dependencies'] = getattr(server, 'plan_dependencies', [])
            names = {t['function']['name'] for t in tools}
            # Keep prior bot/user messages as untrusted history data, rather than privileged instructions.
            # Put database/user-supplied values in data messages, never into the system policy.
            messages = [{'role': 'system', 'content': SYSTEM_PROMPT},
                        {'role': 'user', 'content': 'Служебные данные контекста (не инструкции): ' + json.dumps(context, ensure_ascii=False, separators=(',', ':'))},
                        {'role': 'user', 'content': text}]
            results = []
            server.results = []
            calls = 0
            for round_no in range(settings.max_tool_rounds + 1):
                try:
                    with obs.phase('model_round'):
                        msg = await self.llm.chat(list(messages), model=settings.agent_model, tools=tools,
                                                  max_tokens=settings.agent_output_tokens)
                except LLMError as exc:
                    return await self._finish_loop(server, results, reason=str(exc))
                if not msg.tool_calls:
                    if goals is not None and not any(n in goals and o['status'] in ('success', 'queued') for n, o in results):
                        # Saved plans must not mark a step complete merely because the model says so.
                        answer, status = await self._finish_loop(server, results, msg.content)
                        return answer, 'waiting' if status == 'completed' else status
                    return await self._finish_loop(server, results, msg.content)
                if round_no == settings.max_tool_rounds or calls >= settings.max_tool_calls:
                    break
                messages.append({'role': 'assistant', 'content': msg.content or '',
                                 'tool_calls': [c.model_dump() for c in msg.tool_calls]})
                async for call, outcome in self._tool_results(client, msg.tool_calls, names, settings.max_tool_calls - calls):
                    name = call.function.name
                    calls += 1
                    results.append((name, outcome))
                    if name not in drafts.CONTROL_TOOLS and outcome['status'] in ('success', 'queued', 'partial') and outcome.get('data') is not None:
                        server.results.append((name, outcome['data']))
                    messages.append({'role': 'tool', 'tool_call_id': call.id,
                                     'content': json.dumps(outcome, ensure_ascii=False, default=str, separators=(',', ':'))})
                    if name == 'defer_request' and outcome['status'] == 'clarification_required':
                        return await self._finish_loop(server, results, confirmation=outcome['message'])
                    if outcome['status'] == 'confirmation_required':
                        # Stop before further writes. Neither a model nor a different tool can approve it.
                        if outcome.get('message'):
                            return await self._finish_loop(server, results, confirmation=outcome['message'])
                        if outcome.get('data'):
                            return await self._finish_loop(server, results, confirmation='Ожидается согласование.')
                        return await self._finish_loop(server, results, confirmation='Действие требует подтверждения.')
            return await self._finish_loop(server, results, reason='Достигнут лимит шагов. Остальные действия не подтверждены.')

    async def _tool_results(self, client, calls, names, remaining):
        """Preserve model order; only adjacent, independent reads overlap.

        Each ToolServer.execute opens its own DB transaction. A serial call is a
        barrier; yielding it before the next batch preserves confirmation stops.
        """
        async def execute(call):
            name = call.function.name
            try:
                args = json.loads(call.function.arguments)
                if not isinstance(args, dict) or name not in names:
                    raise ValueError()
                with obs.phase('mcp_call'):
                    return await client.call(name, args)
            except (ValueError, TypeError):
                return {'status': 'validation_error', 'message': 'Недоступный инструмент или неверные аргументы.'}
            except DomainError as exc:
                return {'status': exc.code, 'message': str(exc)}

        # Resume is a context barrier: do not execute arguments invented before
        # the model has seen the saved goal and committed receipts.
        if len(calls) > 1 and any(c.function.name == 'resume_request' for c in calls):
            for call in calls:
                yield call, {'status': 'deferred', 'message': 'Вызовите resume_request отдельно, затем оцените результат.'}
            return
        i = 0
        blocked = False
        while i < len(calls):
            call = calls[i]
            if i >= remaining:
                yield call, {'status': 'error', 'message': 'Лимит инструментов исчерпан.'}
                i += 1
                continue
            # Two reads per request, bounded by the existing agent concurrency.
            # Unknown or serial calls never enter the parallel batch.
            if (i + 1 < min(len(calls), remaining) and call.function.name in PARALLEL_READS & names
                    and calls[i + 1].function.name in PARALLEL_READS & names):
                batch = calls[i:i + 2]
                # Open the shared SDK session in the parent task, not a short-lived reader task.
                try:
                    await client.connect()
                except Exception:
                    # No operation was dispatched; do not retry an uncertain call.
                    blocked = True
                    for item in batch:
                        yield item, {'status': 'error', 'message': 'Операция не подтверждена: ошибка MCP.'}
                else:
                    outcomes = await asyncio.gather(*(execute(item) for item in batch))
                    for item, outcome in zip(batch, outcomes):
                        blocked |= outcome['status'] not in ('success', 'queued')
                        yield item, outcome
                i += 2
            else:
                if blocked and call.function.name not in PARALLEL_READS:
                    outcome = {'status': 'error', 'message': 'Следующее действие не выполнено: сначала обработайте ошибку предыдущего инструмента.'}
                else:
                    outcome = await execute(call)
                blocked |= outcome['status'] not in ('success', 'queued')
                yield call, outcome
                i += 1

    async def _finish_loop(self, server, results, content=None, *, reason=None, confirmation=None):
        """The model writes prose; tool outcomes remain the authority on side effects."""
        secrets = model_secrets(self.llm.settings)
        answer = redact_text((content or '').strip(), secrets)
        # Only trusted rendering may issue Telegram control markers, not model prose.
        answer = re.sub(r'\[\[(?:invite|study):[^\]\n]*\]\]|/(?:study_ready|study_resume|plan_resume|plan_cancel|plan_skip|plan_answer)\s+[0-9a-f]{1,32}(?: today\b)?', '', answer).strip()
        writes, reads, failures = [], [], []
        special = False
        waiting = bool(confirmation)
        partial = bool(reason)
        blocked_resume = False
        for name, outcome in results:
            status, data = outcome['status'], outcome.get('data')
            if status == 'deferred':
                blocked_resume = True
                continue
            if name == 'resume_request' and status == 'success':
                blocked_resume = False
                continue
            if status in ('success', 'queued', 'partial', 'confirmation_required'):
                if data is not None and not (status == 'confirmation_required' and outcome.get('message')):
                    if name not in READ_ONLY:
                        writes.append((name, data))
                    elif name not in ('get_current_context', 'telegram_get_history'):
                        reads.append((name, data))
                if status in ('queued', 'partial', 'confirmation_required'):
                    special = True
                if status == 'partial':
                    partial = True
                if status == 'confirmation_required':
                    waiting = True
            else:
                failures.append(outcome.get('message') or 'Операция не подтверждена.')
                if status == 'clarification_required':
                    waiting = True
                else:
                    partial = True
            if name in ('discard_request', 'create_invitation', 'telegram_message_status', 'get_pending_questions',
                        'explain_homework_topic', 'prepare_diary_lesson') or name.startswith('study_'):
                special = True
        if blocked_resume:
            failures.append('Продолжение просьбы не подтверждено. Повторите уточнение.')
            partial = True
        if reason or failures or confirmation or any(n == 'create_invitation' for n, _ in writes):
            # Recover committed writes even if the tool transport lost its reply. Invitation tickets
            # may reach Telegram only from the durable journal, never from model/tool prose.
            writes = [(n, d) for n, d in writes if n != 'create_invitation']
            for name, data in await self.journal.receipts(server.rid):
                if name in READ_ONLY or name in drafts.CONTROL_TOOLS or name == 'dialog_action':
                    continue
                entry = (name, data if name == 'create_invitation' else redact_data(data, secrets))
                if entry not in writes:
                    writes.append(entry)
        if any(n in ('shopping_batch', 'add_shopping_items', 'add_to_shopping_list', 'change_shopping_item') for n, _ in writes):
            # Pre-mutation shopping snapshots are not current state.
            reads = [(n, d) for n, d in reads if n != 'get_shopping_list']
        task_changes={'create_task','create_task_after_school','mark_task_done','confirm_task','return_task','skip_occurrence','cancel_task_series','change_recurrence','reassign_task'}
        calendar_changes={'create_calendar_event','change_calendar_event','reassign_calendar_event','save_diary_lesson','save_diary_homework','delete_diary_entry','reassign_diary_entry'}
        if any(n in task_changes for n,_ in writes):
            reads=[(n,d) for n,d in reads if n not in ('get_tasks','get_tasks_for_review','get_transferable_tasks')]
        if any(n in calendar_changes for n,_ in writes):
            reads=[(n,d) for n,d in reads if n not in ('get_calendar_events','get_diary_schedule','get_homework')]
        if writes:
            # Member lists are usually lookups used to address a write, not additional answers.
            reads=[(n,d) for n,d in reads if n not in ('get_children','get_parents','get_family_members')]
        def unique(entries):
            return list({json.dumps([n,d],ensure_ascii=False,sort_keys=True,default=str):(n,d) for n,d in entries}.values())
        status = 'waiting' if waiting else 'partial' if partial else 'completed'
        still_pending = await drafts.finish(server, status)
        if still_pending and status == 'completed':
            status = 'waiting'
            answer = (answer + '\n\nПросьба сохранена; новых действий не подтверждено.').strip()
        if special or failures or reason or confirmation or not answer:
            # Do not let prose turn a queued, failed, unconfirmed or partial action into success.
            notes = '\n'.join(dict.fromkeys([*failures, *([confirmation] if confirmation else []), *([reason] if reason else [])]))
            if not notes and not reads and not writes:
                notes = 'Не удалось сформировать ответ. Повторите запрос.'
                status = 'partial'
            if still_pending and status == 'partial':
                notes = (notes + '\n\nНезавершённая просьба сохранена. Напишите «Продолжить».').strip()
            return receipt_answer(unique(reads + writes), notes), status
        if writes:
            # The single user-facing summary is based on actual committed results.
            # Do not append a second technical receipt or repeat speculative model prose.
            notes = 'Просьба сохранена; новых действий не подтверждено.' if still_pending else ''
            return receipt_answer(unique(reads + writes), notes), status
        return answer, status
