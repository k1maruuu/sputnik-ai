"""Private chat boundary. Rate limit before download, STT or agent execution."""
import asyncio
from aiogram import BaseMiddleware
from aiogram.types import Message, CallbackQuery
from aiogram.enums import ChatType
from app.security import allow
from app.domain.models import User


class SecurityMiddleware(BaseMiddleware):
    def __init__(self, settings, sessions, redis):
        self.settings, self.sessions, self.redis = settings, sessions, redis

    async def __call__(self, handler, event, data):
        m=event.message if isinstance(event,CallbackQuery) else event
        uid=event.from_user.id if event.from_user else None
        if not uid or not isinstance(m,Message) or m.chat.type!=ChatType.PRIVATE or m.chat.id!=uid:
            if isinstance(event,CallbackQuery): await event.answer('Недоступно.',show_alert=True)
            return
        async def reject(message):
            if isinstance(event,CallbackQuery): await event.answer(message,show_alert=True)
            else: await m.answer(message)
        try:
            s=self.settings
            if not await allow(self.redis,'user',uid,s.user_requests_per_minute,60):
                return await reject('Слишком много запросов. Повторите через минуту.')
            value=(m.text or '') if isinstance(event,Message) else ''
            cmd=value.split(maxsplit=1)[0].split('@')[0].lower() if value else ''
            # Interactive join/demo count the submitted code when it is actually checked.
            if (cmd=='/revoke_invite' or cmd=='/demo' and len(value.split())>1 or
                    cmd=='/join' and len(value.split())>2):
                limit=s.join_attempts_per_window if cmd!='/demo' else s.demo_attempts_per_window
                if not await allow(self.redis,cmd[1:],uid,limit,s.join_window_seconds):
                    return await reject('Слишком много попыток. Попробуйте позже.')
            if len(value)>s.max_input_chars:
                return await reject('Запрос слишком длинный.')
            if m.document and (m.document.file_size is None or m.document.file_size>s.max_pdf_bytes):
                return await reject('Файл слишком большой или размер неизвестен.')
            if m.voice and (m.voice.file_size is None or m.voice.file_size>s.max_voice_bytes or m.voice.duration>120):
                return await reject('Голосовое сообщение слишком большое.')
        except Exception:
            return await reject('Проверка безопасности временно недоступна. Повторите позже.')
        # Serialise all bot operations in a family, including account erasure. Distinct from agent lock.
        try:
            async with self.redis.lock(f'security:account:{uid}',timeout=s.agent_timeout+600,blocking_timeout=1):
                async with self.sessions() as db:
                    actor=await db.get(User,uid)
                if actor:
                    async with self.redis.lock(f'security:family:{actor.family_id}',timeout=s.agent_timeout+600,blocking_timeout=1):
                        # Re-check after waiting: another parent may have deleted the family.
                        async with self.sessions() as db:
                            current=await db.get(User,uid)
                        if not current or current.family_id!=actor.family_id:
                            return await reject('Доступ изменился. /start')
                        async with asyncio.timeout(s.agent_timeout+300):
                            return await handler(event,data)
                async with asyncio.timeout(s.agent_timeout+300):
                    return await handler(event,data)
        except Exception:
            return await reject('Не удалось обработать запрос. Проверьте результат перед повтором.')
