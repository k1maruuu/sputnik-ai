import json
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.types import CallbackQuery, Chat, Message, Update, User as TelegramUser

from app.bot import handlers, onboarding, views
from app.config import Settings
from app.domain.models import User
from app.domain.services import DomainError


@pytest.fixture
def telegram(monkeypatch, request):
    user = TelegramUser(id=1, is_bot=False, first_name='Тест')
    chat = Chat(id=1, type='private')
    state = SimpleNamespace(role=None, name='Рин', grade=None)
    family = SimpleNamespace(id=1, city='Якутск')

    def lookup(model, key):
        if model is User:
            return User(id=key, family_id=family.id, role=state.role, name=state.name, grade=state.grade) if state.role else None
        return family

    session = SimpleNamespace(get=AsyncMock(side_effect=lookup), execute=AsyncMock())
    sessions = MagicMock()
    sessions.return_value.__aenter__.return_value = session
    sessions.begin.return_value.__aenter__.return_value = session
    service = SimpleNamespace(
        rename_self=AsyncMock(),
        today=date(2026, 11, 30), f=family, tasks=AsyncMock(return_value=[]), shopping=AsyncMock(return_value=[]),
        change_item=AsyncMock(), review_tasks=AsyncMock(return_value=[]), done=AsyncMock(return_value={'id':4,'status':'done'}), events=AsyncMock(return_value=[]), reports=AsyncMock(return_value={'tasks': [], 'homework': []}),
    )
    accounts = SimpleNamespace(register_parent=AsyncMock(), join=AsyncMock(return_value='child'))
    diary = SimpleNamespace(schedule=AsyncMock(return_value=[]))
    agent = SimpleNamespace(registry=SimpleNamespace(diary=diary), run=AsyncMock(),
                            flows=SimpleNamespace(active=AsyncMock(return_value=None),suspended=AsyncMock(return_value=[])))
    forecast = AsyncMock(return_value={
        'city': 'Якутск', 'min_c': -25, 'max_c': -17, 'precipitation_probability': 20,
        'clothes': 'тёплая одежда', 'source': 'Open-Meteo',
    })
    answer = AsyncMock(return_value=SimpleNamespace(message_id=7))
    monkeypatch.setattr(handlers, 'Services', lambda *_: service)
    monkeypatch.setattr(handlers, 'Accounts', lambda *_: accounts)
    monkeypatch.setattr(onboarding, 'Accounts', lambda *_: accounts)
    monkeypatch.setattr(onboarding, 'Services', lambda *_: service)
    monkeypatch.setattr(handlers, 'weather', forecast)
    monkeypatch.setattr(Message, 'answer', answer)
    toast=AsyncMock(); edit=AsyncMock(); clear=AsyncMock(); commands=AsyncMock()
    monkeypatch.setattr(CallbackQuery,'answer',toast)
    monkeypatch.setattr(Bot,'edit_message_text',edit)
    monkeypatch.setattr(Bot,'edit_message_reply_markup',clear)
    monkeypatch.setattr(Message,'edit_reply_markup',clear)
    monkeypatch.setattr(Bot,'set_my_commands',commands)
    settings = Settings(_env_file=None, default_city=family.city, timezone='Asia/Yakutsk')
    dispatcher = Dispatcher()
    redis = None
    if getattr(request, 'param', False):
        stored = {}
        def discard(*keys):
            return sum(stored.pop(key, None) is not None for key in keys)
        redis = SimpleNamespace(eval=AsyncMock(return_value=1), lock=MagicMock(),
                                get=AsyncMock(side_effect=stored.get),
                                set=AsyncMock(side_effect=lambda k,v,ex: stored.update({k:v})),
                                delete=AsyncMock(side_effect=discard))
    dispatcher.include_router(handlers.build_router(settings, sessions, agent, None, None, redis))

    async def send(text, reply_to_message=None, *, message_id=1, runs_agent=False):
        answer.reset_mock()
        message = Message(message_id=message_id, date=datetime.now(timezone.utc), chat=chat, from_user=user,
                          text=text, reply_to_message=reply_to_message)
        async with Bot('123456:test_token') as bot:
            await dispatcher.feed_update(bot, Update(update_id=1, message=message))
        if not runs_agent: agent.run.assert_not_awaited()
        return answer.await_args_list

    async def click(data, chat_id=1, reply_markup=None):
        answer.reset_mock(); toast.reset_mock(); edit.reset_mock(); clear.reset_mock()
        message=Message(message_id=7,date=datetime.now(timezone.utc),chat=Chat(id=chat_id,type='private'),from_user=TelegramUser(id=123456,is_bot=True,first_name='Bot'),text='Поручение',reply_markup=reply_markup)
        callback=CallbackQuery(id='test',from_user=user,chat_instance='test',message=message,data=data)
        async with Bot('123456:test_token') as bot:
            await dispatcher.feed_update(bot,Update(update_id=2,callback_query=callback))
        agent.run.assert_not_awaited()
        return answer.await_args_list

    return SimpleNamespace(send=send,click=click,state=state,service=service,accounts=accounts,diary=diary,
                           forecast=forecast,agent=agent,redis=redis,session=session,toast=toast,edit=edit,clear=clear,commands=commands)


@pytest.mark.parametrize('telegram', [True], indirect=True)
async def test_chat_uses_persistent_history_and_can_forget(telegram, monkeypatch):
    telegram.state.role='parent'
    monkeypatch.setattr(Bot, 'send_chat_action', AsyncMock())
    record = AsyncMock()
    monkeypatch.setattr(handlers, 'record', record)
    for i in range(10):
        telegram.agent.run.return_value='К какому времени?' if i==8 else 'Понял.'
        await telegram.send(f'Просьба {i}',message_id=i+1,runs_agent=True)
    assert [c.args[-1] for c in record.await_args_list]==[f'Просьба {i}' for i in range(10)]
    assert telegram.agent.run.await_args.kwargs['request_id']=='telegram:1:10'
    assert await telegram.redis.get('chat:1') is None
    telegram.agent.run.reset_mock()
    await telegram.send('/forget',message_id=11)
    assert telegram.session.execute.await_count >= 4
    assert await telegram.redis.get('chat:1') is None


def keyboard_labels(reply):
    return [button.text for row in reply.kwargs['reply_markup'].keyboard for button in row]


@pytest.mark.parametrize(('text','expected'), [
    ('Я учусь в шестом классе',6), ('во втором',2), ('11-й класс',11), ('в 7Б классе',7),
    ('двенадцатый',None), ('в 13 классе',None), ('наверное 5 или 6',None),
])
def test_conversational_grade(text, expected):
    assert onboarding.school_grade(text) == expected


async def test_registration_screen_and_buttons(telegram):
    welcome, = await telegram.send('/start')
    assert 'Спутник' in welcome.kwargs['text']
    assert keyboard_labels(welcome) == [views.REGISTER, views.HAVE_CODE]
    guide, = await telegram.send(views.HAVE_CODE)
    assert 'пришлите код сюда отдельным сообщением' in guide.kwargs['text']
    assert '/' not in guide.kwargs['text']
    telegram.accounts.register_parent.assert_not_awaited()

    prompt, = await telegram.send(views.REGISTER)
    assert 'Попробуйте чуть позже' in prompt.args[0]
    telegram.accounts.register_parent.assert_not_awaited()
    registered, = await telegram.send('/register_parent Анна')
    telegram.accounts.register_parent.assert_awaited_once_with(1, 'Анна', 'Якутск', 'Asia/Yakutsk')
    assert views.REPORTS in keyboard_labels(registered)

    invalid, = await telegram.send('/join example-code 6')
    assert 'имя школьника' in invalid.args[0]
    telegram.accounts.join.assert_not_awaited()
    joined, = await telegram.send('/join example-code 6 Маша')
    telegram.accounts.join.assert_awaited_once_with(1, 'Маша', 'example-code', 6)
    assert 'Школьник' in joined.kwargs['text']
    assert views.REPORTS not in keyboard_labels(joined)


@pytest.mark.parametrize('telegram', [True], indirect=True)
async def test_registration_in_plain_chat(telegram):
    prompt, = await telegram.send(views.REGISTER)
    assert 'Как к вам обращаться' in prompt.args[0]
    await telegram.send('а что тут делать?')
    telegram.accounts.register_parent.assert_not_awaited()
    await telegram.send('Меня зовут саша!')
    telegram.accounts.register_parent.assert_awaited_once_with(1, 'Саша', 'Якутск', 'Asia/Yakutsk')


@pytest.mark.parametrize('telegram', [True], indirect=True)
async def test_existing_user_name_without_command_argument(telegram):
    telegram.state.role = 'parent'
    await telegram.send('/my_name')
    await telegram.send('имя123')
    telegram.service.rename_self.assert_not_awaited()
    saved, = await telegram.send('Александр')
    telegram.service.rename_self.assert_awaited_once_with('Александр')
    assert 'Запомнил, Александр' in saved.args[0]
    await telegram.click('ui:own_name')
    await telegram.send('отмена')
    await telegram.send('привет')
    assert telegram.service.rename_self.await_count == 1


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


@pytest.mark.parametrize('telegram', [True], indirect=True)
@pytest.mark.parametrize('text', ['прив','Прив! 👋','приветик','доброе утро'])
async def test_short_greetings_open_menu_without_model(telegram,text):
    telegram.state.role = 'parent'
    reply, = await telegram.send(text)
    assert 'с возвращением' in reply.kwargs['text']
    assert views.TASKS in keyboard_labels(reply)


@pytest.mark.parametrize('telegram', [True], indirect=True)
async def test_profile_questions_without_model(telegram):
    telegram.state.role = 'parent'
    parent, = await telegram.send('Кто  я?')
    assert 'Рин' in parent.kwargs['text']
    assert 'Роль в семье — родитель.' in parent.kwargs['text']
    assert parent.kwargs['reply_markup'].inline_keyboard[0][0].callback_data == 'ui:own_name'

    telegram.state.role = 'child'
    telegram.state.name = 'Саша'
    telegram.state.grade = 6
    student, = await telegram.send('как меня зовут')
    assert 'Саша' in student.kwargs['text']
    assert 'Роль в семье — школьник.' in student.kwargs['text']
    assert 'Класс — 6.' in student.kwargs['text']


@pytest.mark.parametrize(('text', 'target'), [(views.TASKS, None), ('/tasks sample-child', 'sample-child')])
async def test_task_button_and_existing_command(telegram, text, target):
    telegram.state.role = 'parent'
    telegram.service.tasks.return_value = [
        {'id': 4, 'description': 'Прочитать <главу> & записать вопросы', 'due': '2026-11-30T19:00:00+09:00'},
    ]
    reply, = await telegram.send(text)
    telegram.service.tasks.assert_awaited_once_with(target)
    assert 'Прочитать <главу> & записать вопросы' in reply.kwargs['text']
    assert 'До 30.11 в 19:00' in reply.kwargs['text'] and '№4' not in reply.kwargs['text']
    assert 'due:' not in reply.kwargs['text']
    assert reply.kwargs['parse_mode'] is None
    assert any(entity.type == 'bold' for entity in reply.kwargs['entities'])


@pytest.mark.parametrize(('label', 'heading'), [
    (views.SHOPPING, 'Покупки'), (views.HOMEWORK, 'Помощь с уроками'), (views.SCHEDULE, 'Расписание на неделю'),
    (views.WEATHER, 'Погода · Якутск'), (views.REPORTS, 'Отчёты'), (views.HELP, 'Как пользоваться Спутником'),
])
async def test_navigation_buttons_open_screens(telegram, label, heading):
    telegram.state.role = 'parent'
    reply, = await telegram.send(label)
    assert heading in reply.kwargs['text']


@pytest.mark.parametrize(('message','role','heading'), [
    ('Покажи расписание на неделю','child','Расписание на неделю'),
    ('Что у меня сегодня?','child','понедельник'),
    ('Покажи список покупок','parent','Покупки'),
    ('Покажи поручения','child','Поручения'),
    ('Погода на сегодня','parent','Погода'),
    ('Покажи отчёт за месяц','parent','Отчёты'),
    ('Открой настройки','parent','Настройки'),
    ('Помощь с уроками','child','Помощь с уроками'),
    ('Кто ты?','child','Я Спутник'),
])
async def test_navigation_by_text_has_formatted_replies_without_slash_commands(telegram,message,role,heading):
    telegram.state.role=role
    reply,=await telegram.send(message)
    text=reply.kwargs.get('text',reply.args[0] if reply.args else '')
    assert heading.casefold() in text.casefold()
    assert not handlers.re.search(r'(?:^|\s)/[a-z_]+',text)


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
    assert 'Молоко' in reply.kwargs['text'] and 'Хлеб' not in reply.kwargs['text'] and '№2' not in reply.kwargs['text']
    buttons=[b for row in reply.kwargs['reply_markup'].inline_keyboard for b in row]
    assert any(b.text=='✓ Молоко' and b.callback_data=='ui:buy:2' for b in buttons)
    assert not any(b.callback_data=='ui:buy:1' for b in buttons)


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
    markup=reply.kwargs['reply_markup']
    assert any('Тест' in b.text for row in markup.inline_keyboard for b in row if b.callback_data=='ui:done:4:2')
    telegram.service.tasks.return_value=[]
    assert not await telegram.click('ui:done:4:2',reply_markup=markup)
    telegram.service.done.assert_awaited_once_with(4,attempt=2)
    assert 'выполнено' in telegram.toast.await_args.args[0]
    assert 'Нет активных поручений' in telegram.edit.await_args.kwargs['text']
    assert not any(b.callback_data.startswith('ui:done:') for row in telegram.edit.await_args.kwargs['reply_markup'].inline_keyboard for b in row)
    await telegram.click('ui:done:4:2',chat_id=99)
    assert telegram.service.done.await_count==1
    await telegram.click('ui:done:4:bad')
    assert telegram.service.done.await_count==1


def test_unicode_chunk_limit():
    text='🛰'*4000+'текст'
    chunks=list(handlers.split_message(text))
    assert ''.join(chunks)==text
    assert all(handlers.text_size(chunk)<=handlers.MESSAGE_LIMIT for chunk in chunks)


@pytest.mark.parametrize('role',['parent','child'])
async def test_help_commands_match_persistent_menu(telegram,role):
    telegram.state.role=role
    reply,=await telegram.send(views.HELP)
    markup=reply.kwargs['reply_markup']
    assert markup.is_persistent and not markup.one_time_keyboard
    commands=telegram.commands.await_args.args[0]
    assert telegram.commands.await_args.kwargs['scope'].chat_id==1
    assert all('/'+c.command+' —' in reply.kwargs['text'] for c in commands)
    assert ('reports' in {c.command for c in commands})==(role=='parent')
    assert ('done' in {c.command for c in commands})==(role=='child')


async def test_purchase_refreshes_existing_card_and_keeps_other_item(telegram):
    telegram.state.role='child'
    milk={'id':1,'title':'Молоко','purchased':False}
    bread={'id':2,'title':'Хлеб','purchased':False}
    telegram.service.shopping.return_value=[milk,bread]
    reply,=await telegram.send('/shopping')
    markup=reply.kwargs['reply_markup']
    telegram.service.shopping.return_value=[dict(milk,purchased=True),bread]
    assert not await telegram.click('ui:buy:1',reply_markup=markup)
    telegram.service.change_item.assert_awaited_once_with(1,'buy')
    updated=telegram.edit.await_args.kwargs
    assert updated['message_id']==7 and 'Молоко' not in updated['text'] and 'Хлеб' in updated['text']
    assert not any(b.callback_data=='ui:buy:1' for row in updated['reply_markup'].inline_keyboard for b in row)
    telegram.service.shopping.return_value=[dict(milk,purchased=True),dict(bread,purchased=True)]
    assert not await telegram.click('ui:buy:2',reply_markup=updated['reply_markup'])
    assert 'Нет покупок' in telegram.edit.await_args.kwargs['text']


def test_study_question_hides_internal_marker_only():
    assert handlers.agent_reply_text('Вопрос 1 из 3\nУпражнение № 245\n[[study:question:99:1]]')=='Вопрос 1 из 3\nУпражнение № 245'
