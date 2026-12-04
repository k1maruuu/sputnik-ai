"""Private, bounded Telegram history. Never use another member's chat as context."""
from datetime import timedelta
import re
from sqlalchemy import select, delete, func, literal
from sqlalchemy.dialects.postgresql import insert
from app.domain.models import ChatMessage, User, now
from app.security import redact_text, model_secrets


def clean(text, settings):
    if not text:
        return ''
    if re.fullmatch(r'[A-Za-z0-9_-]{24}', text.strip()) or 'О себе —' in text or 'Приглашение действует 30 минут' in text or 'Подтвердите удаление' in text:
        return '[служебное сообщение: данные скрыты]'
    # Invitation/deletion commands and generated invitation codes must not become memory.
    if text.lstrip().lower().startswith(('/join ', '/demo ', '/delete_confirm ', '/revoke_invite ')):
        return '[служебная команда: данные скрыты]'
    if any(x in text.lower() for x in ('код приглашения', 'код доступа', '/join ', '/delete_confirm ', '/revoke_invite ')):
        return '[служебное сообщение: данные скрыты]'
    return redact_text(text, model_secrets(settings))[:12000]


async def record(sessions, settings, uid, key, role, content):
    content = clean(content, settings)
    if not content:
        return
    async with sessions.begin() as s:
        actor = select(User.id, User.family_id, literal(key), literal(role), literal(content)).where(User.id == uid)
        statement = insert(ChatMessage).from_select(['user_id', 'family_id', 'event_key', 'role', 'content'], actor)
        await s.execute(statement.on_conflict_do_update(index_elements=['user_id', 'event_key'],
                                                        set_={'content': content}))


async def recent(svc, limit=30, query=None, before_id=None, exclude=None, *, budget=16000):
    # Limit the text transferred from PostgreSQL, not just the final prompt.
    q = select(ChatMessage.id, ChatMessage.role, func.substr(ChatMessage.content, 1, budget + 1).label('content'),
               ChatMessage.created_at).where(ChatMessage.user_id == svc.u.id, ChatMessage.family_id == svc.f.id)
    if query:
        q = q.where(ChatMessage.content.icontains(query, autoescape=True))
    if before_id:
        q = q.where(ChatMessage.id < before_id)
    if exclude:
        q = q.where(ChatMessage.event_key != exclude)
    rows = (await svc.s.execute(q.order_by(ChatMessage.id.desc()).limit(limit))).all()
    result=[]
    for r in rows:
        if budget <= 0: break
        value=r.content
        if len(value) > budget:
            marker = '… [сокращено]'
            if budget <= len(marker): break
            value = value[:budget-len(marker)] + marker
        result.append({'id':r.id,'role':r.role,'content':value,'created_at':r.created_at.isoformat()})
        budget-=len(value)
    return list(reversed(result))


async def purge_history(sessions, days):
    async with sessions.begin() as s:
        await s.execute(delete(ChatMessage).where(ChatMessage.created_at < now() - timedelta(days=days)))
