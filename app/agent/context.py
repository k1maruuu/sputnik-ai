"""Authoritative identity and bounded conversation context for the single agent."""
from datetime import datetime
from zoneinfo import ZoneInfo
from sqlalchemy import select, and_, or_
from app.agent.history import recent
from app.agent.drafts import summary
from app.domain.models import AgentOperation, AgentRequest, DialogFlow, now


async def profile(svc):
    members = await (svc.children() if svc.u.role == 'parent' else svc.parent_profiles())
    selected = getattr(svc.u, 'selected_child', None) if svc.u.role == 'parent' else None
    selected = selected if any(x['id'] == selected for x in members) else None
    return {'actor': {'id': svc.u.public_id, 'name': svc.u.name, 'role': svc.u.role, 'grade': svc.u.grade},
            'linked_members': members, 'selected_child': selected,
            'city': svc.f.city, 'timezone': svc.f.timezone, 'now': datetime.now(ZoneInfo(svc.f.timezone)).isoformat()}


async def load_context(svc, settings, exclude=None, *, history_chars=None):
    budget = settings.agent_history_chars if history_chars is None else history_chars
    rows = await recent(svc, 50, exclude=exclude, budget=budget)
    kept = [{'role': row['role'], 'content': row['content'], 'at': row['created_at']} for row in rows]
    flows = (await svc.s.scalars(select(DialogFlow).where(DialogFlow.user_id == svc.u.id,
        DialogFlow.family_id == svc.f.id, DialogFlow.expires_at > now(), DialogFlow.event_change_id.is_(None),
        or_(and_(DialogFlow.active.is_(True), DialogFlow.status == 'CONFIRMATION_REQUIRED',
                 DialogFlow.payload['mcp'].as_boolean().is_(True)),
            and_(DialogFlow.status == 'CLARIFICATION_REQUIRED', DialogFlow.payload['agent_draft'].as_boolean().is_(True))))
        .order_by(DialogFlow.active.desc(), DialogFlow.updated_at.desc()).limit(settings.max_suspended_flows + 2))).all()
    pending = [row for row in flows if row.status == 'CONFIRMATION_REQUIRED']
    drafts = [row for row in flows if row.status == 'CLARIFICATION_REQUIRED'][:settings.max_suspended_flows + 1]
    operations = (await svc.s.execute(select(AgentOperation.tool,AgentOperation.result).join(AgentRequest, AgentRequest.id==AgentOperation.request_id).where(AgentRequest.user_id==svc.u.id,AgentRequest.family_id==svc.f.id).order_by(AgentOperation.created_at.desc()).limit(5))).all()
    import json
    from app.security import redact_data, model_secrets
    actions = []
    for name,result in operations:
        if len(json.dumps(result,ensure_ascii=False,default=str)) <= 2000:
            actions.append({'tool':name,'result':redact_data(result, model_secrets(settings))})
    return {'profile': await profile(svc), 'recent_operations': actions, 'history': kept,
            'saved_requests': [summary(r) for r in drafts if r.payload.get('agent_draft')],
            'pending_confirmations': [{'id': r.id, 'revision': r.revision, 'message': r.payload.get('message'), 'goal': r.payload.get('goal')}
                                      for r in pending if r.payload.get('mcp')],
            'history_note': 'Старые сообщения доступны через telegram_get_history.'}
