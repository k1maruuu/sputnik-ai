"""Telegram → agent → PostgreSQL → scheduler → parent, with synthetic network boundaries."""

import json
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import Settings
from app.domain.models import Document, Event, EventChange, Notification, Task, TaskOccurrence, User
from app.domain.services import Services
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
    from app.integrations.llm import LLMError
    from app.agent.tools import Registry
    from app.bot.handlers import build_router
    from app.integrations.diary import PostgresDiaryProvider
    from app.integrations.rag import Rag
    from app.domain.tutor import Tutor

    demo_code = secrets.token_urlsafe(18)
    settings = Settings(
        _env_file=None,
        team_key="",
        bot_token="",
        demo_mode=True,
        demo_access_code=demo_code,
        user_requests_per_minute=100,
    )
    engine = create_async_engine(os.environ["TEST_DATABASE_URL"])
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    redis = Redis.from_url(os.environ["TEST_REDIS_URL"], decode_responses=True)
    parent = secrets.randbelow(10**12) + 10**12
    child = parent + 10**12
    llm = SimpleNamespace(
        settings=settings,
        budget_mode=AsyncMock(return_value="normal"),
        json=AsyncMock(
            return_value={"groups": ["family"], "complexity": "simple", "needs_tools": True, "goals": ["create_task"]}
        ),
        chat=AsyncMock(),
        transcribe=AsyncMock(return_value="Я собрал портфель"),
    )
    rag = Rag(llm)
    registry = Registry(PostgresDiaryProvider, Tutor(llm, rag), settings)
    agent = Agent(llm, registry, sessions)
    answer = AsyncMock()
    delivery = AsyncMock()

    async def download(_voice, destination):
        destination.write(b"synthetic ogg payload")
        return destination

    monkeypatch.setattr(Message, "answer", answer)
    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    monkeypatch.setattr(Bot, "send_chat_action", AsyncMock())
    monkeypatch.setattr(Bot, "me", AsyncMock(return_value=SimpleNamespace(username="synthetic_bot")))
    monkeypatch.setattr(Bot, "download", AsyncMock(side_effect=download))
    monkeypatch.setattr(Bot, "send_message", delivery)

    def dispatcher(current_agent):
        dp = Dispatcher()
        dp.include_router(build_router(settings, sessions, current_agent, llm, rag, redis))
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
        answer.reset_mock()
        await dp.feed_update(bot, update)
        assert answer.await_count, "Telegram handler must return a user-visible reply"
        return "\n".join(str(c.kwargs.get("text", c.args[0] if c.args else "")) for c in answer.await_args_list)

    try:
        async with Bot("123456:test_token") as bot:
            assert "Спутник" in await send(bot, parent, text="Привет")
            assert "Как к вам обращаться" in await send(bot, parent, text="я родитель")
            assert "Семья создана" in await send(bot, parent, text="Меня зовут Анна")
            invite = await send(bot, parent, text="Пригласи школьника")
            payload = re.search(r"https://t.me/synthetic_bot\?start=(join_[\w-]+)", invite)[1]
            assert "уже в семье" in await send(bot, parent, text="/start " + payload)
            assert "Как к вам обращаться" in await send(bot, child, text="/start " + payload)
            assert "классе" in await send(bot, child, text="Зови меня Саша")
            assert "от 1 до 11" in await send(bot, child, text="12")
            assert "Школьник" in await send(bot, child, text="в 6 классе")
            assert "использовано" in await send(bot, child + 1, text="/start " + payload)
            assert "Зови меня Саша" in await send(bot, parent, text="Кто я?")
            assert "Запомнил, Арина" in await send(bot, parent, text="Измени моё имя на Арина")
            assert "Запомнил, Миша" in await send(bot, child, text="Можешь звать меня Миша")
            assert "Сохранил заметку" in await send(bot, child, text="Запиши обо мне: люблю шахматы")
            assert "люблю шахматы" in await send(bot, child, text="Мой профиль")
            assert "люблю шахматы" not in await send(bot, parent, text="Мой профиль")
            async with sessions() as s:
                student = await s.get(User, child)
                assert (student.name, student.grade, student.profile_note) == ("Миша", 6, "люблю шахматы")
                assert (await s.get(User, parent)).name == "Арина"
            assert "Что записать" in await send(bot, child, callback="ui:profile_note")
            assert "без контактов" in await send(bot, child, text="mail@example.org")
            assert "Сохранил заметку" in await send(bot, child, text="люблю рисовать")
            assert "удалена" in await send(bot, child, text="удали заметку о себе")
            assert "люблю рисовать" not in await send(bot, child, text="Мой профиль")
            assert "Семейный календарь" in await send(bot, parent, text="Покажи семейный календарь на завтра")
            assert "Список пуст" in await send(bot, child, text="Покажи общий список покупок")
            llm.chat.assert_not_awaited()
            llm.json.assert_not_awaited()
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
            assert "Собрать портфель" in await send(bot, child, text="Покажи поручения")
            llm.json.return_value = {
                "groups": ["family"],
                "complexity": "simple",
                "needs_tools": True,
                "goals": ["mark_task_done"],
            }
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
            assert "подтверждено" in await send(bot, parent, text=f"Подтверди поручение №{oid}")
            await send(bot, parent, callback=callback)
            await tick(sessions, bot)
            async with sessions() as s:
                occurrence = await s.get(TaskOccurrence, oid)
                assert occurrence.status == "confirmed" and occurrence.confirmed_at
                done = await s.scalar(select(Notification).where(Notification.dedupe_key == f"done:{oid}:{parent}"))
                confirmed = await s.scalar(select(Notification).where(Notification.dedupe_key == f"confirm:{oid}"))
                assert done and confirmed
                assert done.status == confirmed.status == "sent"
            report = await send(bot, parent, text="Покажи отчёт за неделю")
            assert "Собрать портфель" in report

            source = "надо мише сделать дз по математике к завтрашнему дню, напомни ему"
            llm.json.side_effect = [
                {
                    "groups": ["family"],
                    "complexity": "simple",
                    "needs_tools": True,
                    "goals": ["create_task"],
                    "remind_assignee": True,
                },
                {"description": "сделать дз по математике", "day": "к завтрашнему дню"},
            ]
            llm.chat.side_effect = [
                call(
                    "request_clarification",
                    {"target": "create_task", "arguments": {}, "field": "description"},
                    "clarify",
                ),
            ]
            question = await send(bot, parent, text=source)
            assert "К какому времени" in question and "/" not in question
            keyboard = answer.await_args.kwargs["reply_markup"]
            pause = next(b.callback_data for row in keyboard.inline_keyboard for b in row if b.text == "Отложить")
            assert "пока не отправлено" in await send(bot, parent, text="уведомил?")
            assert "отложена" in await send(bot, parent, callback=pause)
            assert "К какому времени" in await send(bot, parent, text="Продолжить")
            reply = await send(bot, parent, text="10:30")
            assert "сделать дз по математике" in reply and "10:30" in reply and "10:15" in reply
            assert "запланировано" in await send(bot, parent, text="уведомил?")
            async with sessions.begin() as s:
                task = await s.scalar(
                    select(Task).where(Task.child_id == child, Task.description == "сделать дз по математике")
                )
                assert task.reminder_minutes == 15
                oid = await s.scalar(select(TaskOccurrence.id).where(TaskOccurrence.task_id == task.id))
                notice = await s.scalar(select(Notification).where(Notification.dedupe_key == f"task:{oid}"))
                assert notice.recipient_id == child and notice.status == "pending"
                notice.due_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            await tick(sessions, bot)
            assert "напоминание отправлено" in await send(bot, parent, text="уведомил?")

            llm.json.side_effect = [
                {"groups": ["tutor"], "complexity": "simple", "needs_tools": True, "goals": ["explain_homework_topic"]},
                {
                    "subject": "Математика",
                    "explanation": "Дробь показывает долю целого.",
                    "questions": [
                        {"question": "Что такое половина?", "criterion": "одна из двух равных частей"},
                        {"question": "Что такое четверть?", "criterion": "одна из четырёх равных частей"},
                    ],
                },
                {"explanation": "Представь яблоко, которое разделили на равные части."},
                {"points": [2, 2], "feedback": "Обе доли названы верно.", "recommendations": "Попробуй сравнить доли."},
            ]
            llm.chat.side_effect = [call("explain_homework_topic", {"topic": "Дроби", "count": 2}, "study")]
            lesson = await send(bot, child, text="Объясни, что такое дробь")
            assert "Дробь показывает долю" in lesson and "Начать проверку" in lesson and "/study" not in lesson
            assert "Представь яблоко" in await send(bot, child, text="Объясни по-другому")
            assert "Вопрос 1 из 2" in await send(bot, child, text="Начать проверку")
            assert "Вопрос 2 из 2" in await send(bot, child, text="Одна из двух равных частей")
            assert "Прогресс сохранён" in await send(bot, child, text="Отложи занятие")
            assert "Вопрос 2 из 2" in await send(bot, child, text="Продолжи занятие")
            assert "4 из 4 баллов" in await send(bot, child, text="Одна из четырёх равных частей")

            llm.json.side_effect = [
                {"groups": ["family"], "complexity": "simple", "needs_tools": True, "goals": ["add_shopping_items"]},
                {"groups": ["calendar"], "complexity": "simple", "needs_tools": True, "goals": ["set_reminder"]},
            ]
            tomorrow = datetime.now(ZoneInfo(settings.timezone)).date() + timedelta(days=1)
            llm.chat.side_effect = [
                call("add_shopping_items", {"titles": ["Хлеб", "Яблоки"]}, "add"),
                ModelMessage(content="Готово"),
                call("set_reminder", {"title": "Взять форму", "when": f"{tomorrow}T09:00"}, "remind"),
                ModelMessage(content="Готово"),
            ]
            assert "Яблоки" in await send(bot, parent, text="Добавь хлеб и яблоки в покупки")
            assert "Хлеб" in await send(bot, child, text="Покажи список покупок")
            assert "09:00" in await send(bot, child, text="Напомни завтра в 09:00 взять форму")
            assert "Взять форму" in await send(bot, child, text="Покажи напоминания")

            async with sessions.begin() as s:
                parent_actor, student = await s.get(User, parent), await s.get(User, child)
                from app.domain.models import Family

                family = await s.get(Family, parent_actor.family_id)
                event = await Services(s, parent_actor, family).create_event("Прогулка", f"{tomorrow}T17:00")
                change = await Services(s, student, family).event_change(event["id"], "move", f"{tomorrow}T18:00")
                request_id = change["pending_approval"]
                pdf = (Path(__file__).resolve().parents[1] / "demo" / "fractions.pdf").read_bytes()
                doc, _ = await rag.ingest(s, parent_actor, "Математика.pdf", pdf, "Математика", 6)
                doc_id = doc.id
                failed_notice = Notification(recipient_id=parent, text="Тестовое уведомление", status="failed")
                s.add(failed_notice)
                await s.flush()
                failed_id = failed_notice.id
            approvals = await send(bot, parent, text="Покажи согласования")
            assert f"Согласуй запрос №{request_id}" in approvals and "/approve" not in approvals
            assert "одобрен" in await send(bot, parent, text=f"Согласуй запрос №{request_id}")
            assert "Тестовое уведомление" in await send(bot, parent, text="Покажи недоставленные уведомления")
            assert "поставлено в очередь" in await send(bot, parent, text=f"Повтори доставку №{failed_id}")
            assert "Математика.pdf" in await send(bot, parent, text="Покажи учебники")
            assert "Да, удалить" in await send(bot, parent, text="Удали учебник Математика")
            assert "отменено" in await send(bot, parent, text="Нет")
            assert "Математика.pdf" in await send(bot, parent, text="Покажи учебники")
            await send(bot, parent, text=f"Удали учебник №{doc_id}")
            assert "удалён" in await send(bot, parent, text="Да, удалить")
            assert "Нет сохранённых планов" in await send(bot, parent, text="Покажи мои планы")
            async with sessions() as s:
                assert (await s.get(Event, event["id"])).starts_at.astimezone(ZoneInfo(settings.timezone)).hour == 18
                assert (await s.get(EventChange, request_id)).status == "approved"
                assert (await s.get(Notification, failed_id)).status == "pending"
                assert await s.get(Document, doc_id) is None

            llm.json.side_effect = None
            llm.json.return_value = {
                "groups": ["family"],
                "complexity": "simple",
                "needs_tools": True,
                "goals": ["get_shopping_list"],
            }
            llm.chat.side_effect = LLMError("test upstream failure")
            assert "Связь с орбитой прервалась" in await send(bot, parent, text="Покажи список на неделю")
            other_parent = child + 2
            shared = await send(bot, parent, text="Пригласи родителя")
            link = re.search(r"https://t.me/synthetic_bot\?start=join_[\w-]+", shared)[0]
            assert "Как к вам обращаться" in await send(bot, other_parent, text=link)
            assert "Родитель" in await send(bot, other_parent, text="Мира")
            async with sessions() as s:
                joined_parent = await s.get(User, other_parent)
                assert joined_parent.family_id == user.family_id and joined_parent.grade is None

            llm.json.return_value = {
                "groups": ["family"],
                "complexity": "simple",
                "needs_tools": True,
                "goals": ["get_children"],
            }
            llm.chat.side_effect = [
                call("get_family_members", {}, "family"),
                ModelMessage(
                    content="Арина, вы родитель. В Спутнике с вами Мира, тоже родитель, и Миша, школьник 6 класса."
                ),
            ]
            reply = await send(bot, parent, text="кто сейчас в моей семье и кем являюсь я")
            assert all(value in reply for value in ("Арина", "родитель", "Мира", "Миша", "6 класса"))
            family_data = json.loads(llm.chat.await_args.args[0][-1]["content"])["data"]
            assert family_data["you"] == {"label": "Арина", "role": "parent"}
            assert family_data["members"] == [
                {"label": "Мира", "role": "parent"},
                {"label": "Миша", "role": "child", "grade": 6},
            ]
            llm.json.return_value["goals"] = ["get_family_members"]
            llm.chat.side_effect = [call("get_family_members", {}, "child-family"), LLMError("synthesis unavailable")]
            fallback = await send(bot, child, text="Кто есть в моей семье и как я записан?")
            assert all(value in fallback for value in ("Миша", "школьник", "6 класс", "Арина", "Мира"))
            child_data = json.loads(llm.chat.await_args.args[0][-1]["content"])["data"]
            assert child_data["scope"] == "linked_parents"
            assert all(item["role"] == "parent" for item in child_data["members"])

            assert "отдельного" in await send(bot, parent, text="Демо")
            demo_parent, demo_child = child + 3, child + 4
            assert "Введите код" in await send(bot, demo_parent, text="Демо")
            created = await send(bot, demo_parent, text=demo_code)
            assert "Демосемья создана" in created
            link = re.search(r"https://t.me/synthetic_bot\?start=join_[\w-]+", created)[0]
            await send(bot, demo_child, text=link)
            await send(bot, demo_child, text="Ира")
            assert "Школьник" in await send(bot, demo_child, text="5")
            await send(bot, demo_parent, text="Демо")
            assert "Демо заполнено" in await send(bot, demo_parent, text=demo_code)
            assert "Подтвердите удаление" in await send(bot, demo_parent, text="Удали семью")
            assert "Данные удалены" in await send(bot, demo_parent, text="Да, удалить")
            async with sessions() as s:
                assert await s.get(User, demo_parent) is None
                assert await s.get(User, demo_child) is None
    finally:
        await redis.aclose()
        await engine.dispose()
