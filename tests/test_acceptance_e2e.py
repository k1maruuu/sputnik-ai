"""Telegram → agent → PostgreSQL → scheduler → parent, with synthetic network boundaries."""

import json
import os
import re
import secrets
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import Settings
from app.domain.models import Notification, Task, TaskOccurrence, User
from app.integrations.llm import Message as ModelMessage
from app.scheduler import tick

pytestmark = pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL") or not os.getenv("TEST_REDIS_URL"),
    reason="requires isolated PostgreSQL and Redis",
)


def call(name, arguments, ident):
    return ModelMessage(tool_calls=[{"id": ident, "function": {"name": name, "arguments": json.dumps(arguments)}}])


async def test_family_text_voice_delivery_and_restart(monkeypatch):
    from aiogram import Bot, Dispatcher
    from aiogram.types import CallbackQuery, Chat, Message, Update, User as TelegramUser, Voice
    from redis.asyncio import Redis

    from app.agent.graph import Agent
    from app.agent.tools import Registry
    from app.bot.handlers import build_router
    from app.bot.views import REGISTER
    from app.integrations.diary import PostgresDiaryProvider

    settings = Settings(_env_file=None, team_key="", bot_token="", demo_mode=False)
    engine = create_async_engine(os.environ["TEST_DATABASE_URL"])
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    redis = Redis.from_url(os.environ["TEST_REDIS_URL"], decode_responses=True)
    parent = secrets.randbelow(10**12) + 10**12
    child = parent + 10**12
    llm = SimpleNamespace(
        settings=settings,
        budget_mode=AsyncMock(return_value="normal"),
        cached_budget_mode=lambda: "normal",
        json=AsyncMock(return_value={"allow": True, "answer": "Проверено"}),
        chat=AsyncMock(),
        transcribe=AsyncMock(return_value="Я собрал портфель"),
    )
    registry = Registry(PostgresDiaryProvider, None, settings)
    agent = Agent(llm, registry, sessions)
    answer = AsyncMock(return_value=SimpleNamespace(message_id=7))
    delivery = AsyncMock()

    async def download(_voice, destination):
        destination.write(b"synthetic ogg payload")
        return destination

    monkeypatch.setattr(Message, "answer", answer)
    toast=AsyncMock()
    monkeypatch.setattr(CallbackQuery, "answer", toast)
    monkeypatch.setattr(Bot, "me", AsyncMock(return_value=SimpleNamespace(username="synthetic_bot")))
    monkeypatch.setattr(Bot, "set_my_commands", AsyncMock())
    monkeypatch.setattr(Bot, "edit_message_text", AsyncMock())
    monkeypatch.setattr(Message, "edit_reply_markup", AsyncMock())
    monkeypatch.setattr(Bot, "edit_message_reply_markup", AsyncMock())
    monkeypatch.setattr(Bot, "send_chat_action", AsyncMock())
    monkeypatch.setattr(Bot, "download", AsyncMock(side_effect=download))
    monkeypatch.setattr(Bot, "send_message", delivery)

    def dispatcher(current_agent):
        dp = Dispatcher()
        dp.include_router(build_router(settings, sessions, current_agent, llm, None, redis))
        return dp

    dp = dispatcher(agent)
    update_id = 0

    async def send(bot, uid, *, text=None, voice=None, callback=None, message_id=None):
        nonlocal update_id
        update_id += 1
        actor = TelegramUser(id=uid, is_bot=False, first_name="Synthetic")
        msg = Message(
            message_id=message_id or update_id,
            date=datetime.now(timezone.utc),
            chat=Chat(id=uid, type="private"),
            from_user=actor if callback is None else TelegramUser(id=bot.id, is_bot=True, first_name="Bot"),
            text=text,
            voice=voice,
        )
        if callback is None:
            update = Update(update_id=update_id, message=msg)
        else:
            update = Update(
                update_id=update_id,
                callback_query=CallbackQuery(
                    id=str(update_id),
                    from_user=actor,
                    chat_instance="synthetic",
                    message=msg,
                    data=callback,
                ),
            )
        answer.reset_mock(); toast.reset_mock()
        await dp.feed_update(bot, update)
        replies=[str(c.kwargs.get("text", c.args[0] if c.args else "") or "") for c in [*answer.await_args_list,*toast.await_args_list]]
        assert any(replies), "Telegram handler must return a user-visible reply or toast"
        return "\n".join(filter(None,replies))

    try:
        async with Bot("123456:test_token") as bot:
            assert "Спутник" in await send(bot, parent, text="/start")
            assert "Семья создана" in await send(bot, parent, text="/register_parent Анна")
            invite = await send(bot, parent, text="/invite")
            join = re.search(r"https://t.me/synthetic_bot\?start=(join_[A-Za-z0-9_-]{24})", invite)
            assert join
            await send(bot, child, text="/start " + join[1])
            await send(bot, child, text="Саша")
            assert "Школьник" in await send(bot, child, text="6")
            day = datetime.now(ZoneInfo(settings.timezone)).date().isoformat()
            llm.chat.side_effect = [
                call("create_task", {"description": "Собрать портфель", "day": day, "clock": "23:59"}, "create"),
                ModelMessage(content="Готово"),
            ]
            text = "Поручи собрать портфель сегодня до 23:59"
            reply = await send(bot, parent, text=text, message_id=10001)
            assert "Собрать портфель" in reply
            async with sessions() as s:
                user = await s.get(User, child)
                task = await s.scalar(select(Task).where(Task.child_id == child))
                assert task and task.family_id == user.family_id
                oid = await s.scalar(select(TaskOccurrence.id).where(TaskOccurrence.task_id == task.id))
                assert oid
            # Recreating the agent and dispatcher must not repeat a committed Telegram update.
            dp = dispatcher(Agent(llm, registry, sessions))
            calls_before = llm.chat.await_count
            assert await send(bot, parent, text=text, message_id=10001) == reply
            assert llm.chat.await_count == calls_before
            async with sessions() as s:
                assert len((await s.scalars(select(Task).where(Task.child_id == child))).all()) == 1
            assert "Собрать портфель" in await send(bot, child, text="/tasks")
            llm.chat.side_effect = [
                call("get_tasks", {}, "read"),
                call("mark_task_done", {"oid": oid}, "done"),
                ModelMessage(content="Готово"),
            ]
            voice = Voice(file_id="synthetic-file", file_unique_id="unique", duration=2, file_size=32)
            await send(bot, child, voice=voice)
            llm.transcribe.assert_awaited_once_with(b"synthetic ogg payload")
            result = json.loads(llm.chat.await_args_list[-2].args[0][-1]["content"])
            assert result["status"] == "success" and result["data"][0]["id"] == oid
            async with sessions() as s:
                occurrence = await s.get(TaskOccurrence, oid)
                assert occurrence.status == "done" and occurrence.completed_at
            await tick(sessions, bot)
            await tick(sessions, bot)
            notes = [c for c in delivery.await_args_list if c.args[0] == parent and "Выполнено" in c.args[1]]
            assert len(notes) == 1
            keyboard = notes[0].kwargs["reply_markup"]
            callback = next(
                b.callback_data
                for row in keyboard.inline_keyboard
                for b in row
                if b.callback_data.startswith("ui:confirm:")
            )
            await send(bot, parent, callback=callback)
            await send(bot, parent, callback=callback)
            await tick(sessions, bot)
            async with sessions() as s:
                occurrence = await s.get(TaskOccurrence, oid)
                assert occurrence.status == "confirmed" and occurrence.confirmed_at
                done = await s.scalar(select(Notification).where(Notification.dedupe_key == f"done:{oid}:{parent}"))
                confirmed = await s.scalar(select(Notification).where(Notification.dedupe_key == f"confirm:{oid}"))
                assert done and confirmed
                assert done.status == confirmed.status == "sent"
            report = await send(bot, parent, text="/reports")
            assert "Собрать портфель" in report
    finally:
        await redis.aclose()
        await engine.dispose()
