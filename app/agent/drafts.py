"""User-owned, non-executable continuation state using existing DialogFlow rows."""
from datetime import timedelta, timezone
import json
import re
from sqlalchemy import select
from app.agent.history import clean
from app.agent.state import CLARIFICATION_REQUIRED, CONFIRMATION_REQUIRED, COMPLETED, CANCELLED, end, touch
from app.domain.models import AgentRequest, AgentOperation, DialogFlow, now
from app.domain.services import DomainError, require
from app.security import redact_data, model_secrets

RECOVERY_QUESTION = 'Часть просьбы могла быть выполнена. Уточните, что ещё нужно сделать.'
CONTROL_TOOLS = frozenset({'defer_request', 'resume_request', 'discard_request'})


def safe_text(text, settings):
    value = clean(text, settings)
    return re.sub(r'\[\[(?:invite|study):[^\]\n]*\]\]|/(?:study_ready|study_resume|plan_resume|plan_cancel|plan_skip|plan_answer)\s+[0-9a-f]{1,32}(?: today\b)?', '', value).strip()


def payload(server, question, remaining, previous=None):
    previous = previous or {}
    turns = list(previous.get('turns', []))
    source = safe_text(server.user_text or server.goal or '', server.settings)
    stamp = now().isoformat()
    if source and previous.get('last_turn_request') != server.rid:
        turns.append({'text': source, 'at': stamp})
    # Keep the first goal and bounded recent corrections, rather than the assistant's paraphrase alone.
    return {'mcp': True, 'agent_draft': True, 'source': previous.get('source') or safe_text(server.goal or source, server.settings),
            'turns': turns[-8:], 'last_turn_request': server.rid,
            'started_at': previous.get('started_at') or stamp, 'question': safe_text(question, server.settings) or RECOVERY_QUESTION,
            'remaining': safe_text(remaining, server.settings),
            'request_ids': list(dict.fromkeys([*previous.get('request_ids', []), *server.prior_request_ids, server.rid]))}


async def owned_row(svc, ident):
    row = await svc.s.get(DialogFlow, ident, with_for_update=True)
    require(row and row.user_id == svc.u.id and row.family_id == svc.f.id and row.event_change_id is None
            and row.status == CLARIFICATION_REQUIRED and row.payload.get('agent_draft') and row.expires_at > now(),
            'Просьба недоступна или срок её хранения истёк.', 'conflict')
    return row


async def current_row(server, svc):
    row = await owned_row(svc, server.draft_id)
    require(row.payload.get('last_turn_request') == server.rid,
            'Просьба уже открыта в более новом запросе. Продолжите её заново.', 'conflict')
    return row


async def journal_requests(svc, ids):
    require(bool(ids) and len(ids) <= 64, 'Слишком длинная история просьбы. Проверьте уже выполненные действия.', 'conflict')
    rows = (await svc.s.scalars(select(AgentRequest).where(AgentRequest.id.in_(ids),
        AgentRequest.user_id == svc.u.id, AgentRequest.family_id == svc.f.id, AgentRequest.status != 'forgotten').with_for_update(read=True))).all()
    require(len(rows) == len(set(ids)), 'История операций недоступна. Проверьте выполненные действия перед новой просьбой.', 'conflict')
    return rows


def deadline(settings, requests):
    # A draft must not survive the operation journal it relies on for replay protection.
    return min(now() + timedelta(hours=settings.clarification_hours),
               min(r.created_at.replace(tzinfo=timezone.utc) if r.created_at.tzinfo is None else r.created_at for r in requests) + timedelta(days=settings.operation_retention_days))


async def save(server, svc, question, remaining, *, active, previous=None):
    if active:
        await server.flows.lock_user(svc)
    row = await current_row(server, svc) if server.draft_id else None
    data = payload(server, question, remaining, row.payload if row else previous)
    expires = deadline(server.settings, await journal_requests(svc, data['request_ids']))
    require(expires > now(), 'Срок восстановления просьбы истёк.', 'conflict')
    if row:
        if active:
            for other in await server.flows.rows(svc):
                if other.active and other.id != row.id:
                    other.active = False
                    touch(other)
            await svc.s.flush()
            row.active = True
        row.payload = data
        row.expires_at = min(row.expires_at, expires)
        touch(row)
    elif active:
        row = await server.flows.create(svc, CLARIFICATION_REQUIRED, data, expires - now())
    else:
        # Save in the SAME transaction as the first successful write. A process crash
        # cannot leave committed domain changes without a recoverable continuation.
        row = DialogFlow(user_id=svc.u.id, family_id=svc.f.id, status=CLARIFICATION_REQUIRED,
                         active=False, payload=data, expires_at=expires)
        svc.s.add(row)
        await svc.s.flush()
    return row


async def resume(server, svc, ident):
    require(not server.draft_id and not server.mutation_started, 'Сначала выберите одну сохранённую просьбу до записи данных.', 'conflict')
    await server.flows.lock_user(svc)
    row = await owned_row(svc, ident)
    ids = list(dict.fromkeys(row.payload.get('request_ids', [])))
    await journal_requests(svc, ids)
    require(len(ids) < 64, 'История просьбы слишком длинная. Проверьте выполненные действия.', 'conflict')
    data = payload(server, row.payload['question'], row.payload.get('remaining', ''), row.payload)
    row.payload = data
    touch(row)
    # No stored tool is executed here. The next model round decides what remains.
    operations = (await svc.s.scalars(select(AgentOperation).where(AgentOperation.request_id.in_(ids))
        .order_by(AgentOperation.created_at, AgentOperation.id))).all()
    receipts = [{'tool': r.tool, 'result': r.result} for r in operations if r.tool not in CONTROL_TOOLS and r.tool != 'dialog_action']
    result = redact_data({'source': data['source'], 'turns': data['turns'], 'remaining': data['remaining'],
        'question': data['question'], 'started_at': data['started_at'], 'already_committed': receipts}, model_secrets(server.settings))
    require(len(json.dumps(result, ensure_ascii=False)) <= min(24000, server.settings.agent_max_context_chars // 3),
            'Слишком большой объём сохранённых данных. Проверьте уже выполненные действия и уточните остаток отдельной просьбой.', 'conflict')
    return row, ids, result


async def invalidate_confirmation(svc, settings, row):
    """Free text invalidates the old approval, retaining only an unapproved draft."""
    previous = row.payload
    ids = list(dict.fromkeys(previous.get('request_ids', [])))
    if not ids or previous.get('allowed_goals') is not None:
        end(row, CANCELLED)
        return
    try:
        requests = await journal_requests(svc, ids)
    except DomainError:
        end(row, CANCELLED)
        return
    stamp = min(r.created_at for r in requests).isoformat()
    source = safe_text(previous.get('goal') or '', settings)
    row.payload = {'mcp': True, 'agent_draft': True, 'source': source,
                   'turns': previous.get('draft_turns') or [{'text': source, 'at': stamp}], 'remaining': '',
                   'started_at': stamp,
                   'question': 'Прежнее подтверждение отменено. Уточните, какое действие нужно выполнить.', 'request_ids': ids}
    row.status = CLARIFICATION_REQUIRED
    row.active = False
    row.expires_at = deadline(settings, requests)
    touch(row)
    return row


def summary(row):
    return {'id': row.id, 'active': row.active, 'source': (row.payload.get('source') or '')[:1000],
            'remaining': (row.payload.get('remaining') or '')[:800], 'question': (row.payload.get('question') or '')[:500],
            'started_at': row.payload.get('started_at')}


async def invalidate_pending(server, svc):
    await server.flows.lock_user(svc)
    converted = []
    for row in await server.flows.rows(svc):
        if row.active and row.status == CONFIRMATION_REQUIRED and row.payload.get('mcp'):
            if await invalidate_confirmation(svc, server.settings, row):
                converted.append(row)
    await server.flows.trim(svc)
    return [summary(row) for row in converted if row.status == CLARIFICATION_REQUIRED]


async def finish(server, status):
    if not server.draft_id:
        return
    async with server.sessions.begin() as s:
        svc = await server.service(s)
        await server.flows.lock_user(svc)
        row = await s.get(DialogFlow, server.draft_id, with_for_update=True)
        if not (row and row.user_id == svc.u.id and row.family_id == svc.f.id and row.payload.get('agent_draft')
                and row.status == CLARIFICATION_REQUIRED and row.payload.get('last_turn_request') == server.rid):
            return
        if status == 'completed' and server.business_completed:
            end(row, COMPLETED)
        else:
            await server.flows.trim(svc)
        return row.status == CLARIFICATION_REQUIRED
