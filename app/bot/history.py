"""Capture real Telegram updates and successful outgoing messages, not guessed delivery."""
from app.agent.history import record
from app import observability as obs


def outgoing_history(sessions, settings):
    async def middleware(make_request, bot, method):
        result = await make_request(bot, method)
        # Telegram returns Message (or True for some operations). Do not log group chats.
        chat = getattr(result, 'chat', None)
        if chat is not None and chat.type == 'private' and getattr(result, 'message_id', None):
            content = getattr(result, 'text', None) or getattr(result, 'caption', None)
            if content and content != 'Обрабатываю запрос…':
                try:
                    await record(sessions, settings, chat.id, f'out:{result.message_id}', 'assistant', content)
                except Exception:
                    # Sending already succeeded; raising would trigger an unsafe repeat.
                    obs.event('history.failed', component='telegram_outgoing')
        return result
    return middleware
