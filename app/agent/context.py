"""Authoritative identity and bounded conversation context for the single agent."""
from datetime import datetime
from zoneinfo import ZoneInfo
from sqlalchemy import select
from app.agent.history import recent
from app.domain.models import AgentOperation, AgentRequest, DialogFlow, now


async def profile(svc):
    members = await (svc.children() if svc.u.role == 'parent' else svc.parent_profiles())
    return {'actor': {'id': svc.u.public_id, 'name': svc.u.name, 'role': svc.u.role, 'grade': svc.u.grade},
            'linked_members': members, 'selected_child': await svc.selected_child(),
            'city': svc.f.city, 'timezone': svc.f.timezone, 'now': datetime.now(ZoneInfo(svc.f.timezone)).isoformat()}


async def load_context(svc, settings, exclude=None):
    rows = await recent(svc, 50, exclude=exclude)
    kept = []
    remaining = settings.agent_history_chars
    for row in reversed(rows):
        if len(row['content']) > remaining:
            if remaining > 200:
                kept.append({'role':row['role'],'content':row['content'][:remaining-30]+'… [сокращено]'})
            break
        kept.append({'role': row['role'], 'content': row['content']})
        remaining -= len(row['content'])
    pending = (await svc.s.scalars(select(DialogFlow).where(DialogFlow.user_id == svc.u.id,
        DialogFlow.family_id == svc.f.id, DialogFlow.active.is_(True), DialogFlow.status == 'CONFIRMATION_REQUIRED',
        DialogFlow.expires_at > now(), DialogFlow.event_change_id.is_(None)))).all()
    operations = (await svc.s.execute(select(AgentOperation.tool,AgentOperation.result).join(AgentRequest, AgentRequest.id==AgentOperation.request_id).where(AgentRequest.user_id==svc.u.id,AgentRequest.family_id==svc.f.id).order_by(AgentOperation.created_at.desc()).limit(5))).all()
    import json
    from app.security import redact_data, model_secrets
    actions = []
    for name,result in operations:
        if len(json.dumps(result,ensure_ascii=False,default=str)) <= 2000:
            actions.append({'tool':name,'result':redact_data(result, model_secrets(settings))})
    return {'profile': await profile(svc), 'recent_operations': actions, 'history': list(reversed(kept)),
            'pending_confirmations': [{'id': r.id, 'revision': r.revision, 'message': r.payload.get('message'), 'goal': r.payload.get('goal')}
                                      for r in pending if r.payload.get('mcp')],
            'history_note': 'Старые сообщения доступны через telegram_get_history.'}
