from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.types import CallbackQuery, Chat, Message, Update, User as TelegramUser

from app.bot import handlers, views
from app.domain.models import User
from app.domain.services import DomainError


@pytest.fixture
def telegram(monkeypatch):
    user = TelegramUser(id=1, is_bot=False, first_name='Тест')
    chat = Chat(id=1, type='private')
    state = SimpleNamespace(role=None)
    family = SimpleNamespace(id=1, city='Якутск')

    def lookup(model, key):
        if model is User:
            return User(id=key, family_id=family.id, role=state.role) if state.role else None
        return family

    session = SimpleNamespace(get=AsyncMock(side_effect=lookup))
    sessions = MagicMock()
    sessions.return_value.__aenter__.return_value = session
    sessions.begin.return_value.__aenter__.return_value = session
    service = SimpleNamespace(
        today=date(2026, 11, 30), f=family, tasks=AsyncMock(return_value=[]), shopping=AsyncMock(return_value=[]),
        review_tasks=AsyncMock(return_value=[]), done=AsyncMock(return_value={'id':4,'status':'done'}), events=AsyncMock(return_value=[]), reports=AsyncMock(return_value={'tasks': [], 'homework': []}),
    )
    accounts = SimpleNamespace(register_parent=AsyncMock(), join=AsyncMock(return_value='child'))
    diary = SimpleNamespace(schedule=AsyncMock(return_value=[]))
    agent = SimpleNamespace(registry=SimpleNamespace(diary=diary), run=AsyncMock())
    forecast = AsyncMock(return_value={
        'city': 'Якутск', 'min_c': -25, 'max_c': -17, 'precipitation_probability': 20,
        'clothes': 'тёплая одежда', 'source': 'Open-Meteo',
    })
    answer = AsyncMock()
    monkeypatch.setattr(handlers, 'Services', lambda *_: service)
    monkeypatch.setattr(handlers, 'Accounts', lambda *_: accounts)
    monkeypatch.setattr(handlers, 'weather', forecast)
    monkeypatch.setattr(Message, 'answer', answer)
    monkeypatch.setattr(CallbackQuery,'answer',AsyncMock())
    settings = SimpleNamespace(default_city=family.city, timezone='Asia/Yakutsk')
    dispatcher = Dispatcher()
    dispatcher.include_router(handlers.build_router(settings, sessions, agent, None, None, None))

    async def send(text):
        answer.reset_mock()
        message = Message(message_id=1, date=datetime.now(timezone.utc), chat=chat, from_user=user, text=text)
        async with Bot('123456:test_token') as bot:
            await dispatcher.feed_update(bot, Update(update_id=1, message=message))
        agent.run.assert_not_awaited()
        return answer.await_args_list

    async def click(data, chat_id=1):
        answer.reset_mock()
        message=Message(message_id=7,date=datetime.now(timezone.utc),chat=Chat(id=chat_id,type='private'),from_user=TelegramUser(id=123456,is_bot=True,first_name='Bot'),text='Поручение')
        callback=CallbackQuery(id='test',from_user=user,chat_instance='test',message=message,data=data)
        async with Bot('123456:test_token') as bot:
            await dispatcher.feed_update(bot,Update(update_id=2,callback_query=callback))
        agent.run.assert_not_awaited()
        return answer.await_args_list

    return SimpleNamespace(send=send,click=click,state=state,service=service,accounts=accounts,diary=diary,forecast=forecast)


def keyboard_labels(reply):
    return [button.text for row in reply.kwargs['reply_markup'].keyboard for button in row]


async def test_registration_screen_and_buttons(telegram):
    welcome, = await telegram.send('/start')
    assert 'Зайчик' in welcome.kwargs['text']
    assert keyboard_labels(welcome) == [views.REGISTER, views.HAVE_CODE]
    guide, = await telegram.send(views.HAVE_CODE)
    assert '/join КОД 6' in guide.kwargs['text']
    assert any(entity.type == 'code' for entity in guide.kwargs['entities'])
    telegram.accounts.register_parent.assert_not_awaited()

    prompt, = await telegram.send(views.REGISTER)
    assert '/register_parent' in prompt.args[0]
    telegram.accounts.register_parent.assert_not_awaited()
    registered, = await telegram.send('/register_parent Анна')
    telegram.accounts.register_parent.assert_awaited_once_with(1, 'Анна', 'Якутск', 'Asia/Yakutsk')
    assert views.REPORTS in keyboard_labels(registered)

    invalid, = await telegram.send('/join example-code 6')
    assert 'ИМЯ' in invalid.args[0]
    telegram.accounts.join.assert_not_awaited()
    joined, = await telegram.send('/join example-code 6 Маша')
    telegram.accounts.join.assert_awaited_once_with(1, 'Маша', 'example-code', 6)
    assert 'Школьник' in joined.kwargs['text']
    assert views.REPORTS not in keyboard_labels(joined)


@pytest.mark.parametrize('role', ['parent', 'child'])
async def test_main_menu_for_role(telegram, role):
    telegram.state.role = role
    reply, = await telegram.send('/start')
    labels = keyboard_labels(reply)
    assert {views.TODAY, views.TASKS, views.SHOPPING, views.SCHEDULE, views.WEATHER, views.HELP,views.REMINDERS,views.SETTINGS} <= set(labels)
    assert (views.REPORTS in labels) == (role == 'parent')
    assert (views.CHILDREN in labels)==(role=='parent')
    assert (views.BOOKS in labels)==(role=='parent')
    assert (views.HOMEWORK in labels)==(role=='child')


@pytest.mark.parametrize(('text', 'target'), [(views.TASKS, None), ('/tasks sample-child', 'sample-child')])
async def test_task_button_and_existing_command(telegram, text, target):
    telegram.state.role = 'parent'
    telegram.service.tasks.return_value = [
        {'id': 4, 'description': 'Прочитать <главу> & записать вопросы', 'due': '2026-11-30T19:00:00+09:00'},
    ]
    reply, = await telegram.send(text)
    telegram.service.tasks.assert_awaited_once_with(target)
    assert 'Прочитать <главу> & записать вопросы' in reply.kwargs['text']
    assert '№4 · До 30.11 в 19:00' in reply.kwargs['text']
    assert 'due:' not in reply.kwargs['text']
    assert reply.kwargs['parse_mode'] is None
    assert any(entity.type == 'bold' for entity in reply.kwargs['entities'])


@pytest.mark.parametrize(('label', 'heading'), [
    (views.SHOPPING, 'Покупки'), (views.HOMEWORK, 'Помощь с уроками'), (views.SCHEDULE, 'Расписание на неделю'),
    (views.WEATHER, 'Погода · Якутск'), (views.REPORTS, 'Отчёты'), (views.HELP, 'Как пользоваться Зайчиком'),
])
async def test_navigation_buttons_open_screens(telegram, label, heading):
    telegram.state.role = 'parent'
    reply, = await telegram.send(label)
    assert heading in reply.kwargs['text']


async def test_reports_button_surfaces_access_denial(telegram):
    telegram.state.role = 'child'
    telegram.service.reports.side_effect = DomainError('Нет доступа к этому действию.')
    reply, = await telegram.send(views.REPORTS)
    assert reply.args == ('Нет доступа к этому действию.',)


async def test_today_keeps_schedule_when_weather_fails(telegram):
    telegram.state.role = 'child'
    telegram.service.events.return_value = [
        {'id': 2, 'title': 'Прогулка', 'calendar': 'family', 'time': '2026-11-30T18:30:00+09:00'},
    ]
    telegram.diary.schedule.return_value = [
        {'title': 'Математика', 'calendar': 'school', 'time': '2026-11-30T08:30', 'source': 'Демонстрационный дневник'},
    ]
    telegram.forecast.side_effect = TimeoutError()
    reply, = await telegram.send(views.TODAY)
    text = reply.kwargs['text']
    assert 'Понедельник, 30 ноября' in text
    assert text.index('08:30  Математика') < text.index('18:30  Прогулка')
    assert 'Демонстрационный дневник' in text
    assert 'Прогноз временно недоступен.' in text


async def test_shopping_groups_purchased_items(telegram):
    telegram.state.role = 'child'
    telegram.service.shopping.return_value = [
        {'id': 1, 'title': 'Хлеб', 'purchased': True}, {'id': 2, 'title': 'Молоко', 'purchased': False},
    ]
    reply, = await telegram.send(views.SHOPPING)
    assert 'Купить\n• Молоко  №2\n\nКуплено\n• Хлеб  №1' in reply.kwargs['text']


async def test_long_task_list_is_split_between_cards(telegram):
    telegram.state.role = 'child'
    telegram.service.tasks.return_value = [
        {'id': i, 'description': f'Поручение {i}. ' + 'а' * 380, 'due': '2026-11-30T19:00:00+09:00'}
        for i in range(20)
    ]
    replies = await telegram.send(views.TASKS)
    assert len(replies) > 1
    assert all(len(reply.kwargs['text']) <= handlers.MESSAGE_LIMIT for reply in replies)
    assert sum(reply.kwargs['text'].count('До 30.11 в 19:00') for reply in replies) == 20


async def test_done_button_uses_callback_actor_and_version(telegram):
    telegram.state.role='child'
    telegram.service.tasks.return_value=[{'id':4,'description':'Тест','due':'2026-11-30T19:00:00+09:00','attempt':2}]
    reply,=await telegram.send('/done')
    assert any(b.callback_data=='ui:done:4:2' for row in reply.kwargs['reply_markup'].inline_keyboard for b in row)
    reply,=await telegram.click('ui:done:4:2')
    telegram.service.done.assert_awaited_once_with(4,attempt=2)
    assert 'выполнено' in reply.kwargs['text']
    await telegram.click('ui:done:4:2',chat_id=99)
    assert telegram.service.done.await_count==1
    await telegram.click('ui:done:4:bad')
    assert telegram.service.done.await_count==1


def test_unicode_chunk_limit():
    text='🐰'*4000+'текст'
    chunks=list(handlers.split_message(text))
    assert ''.join(chunks)==text
    assert all(handlers.text_size(chunk)<=handlers.MESSAGE_LIMIT for chunk in chunks)
