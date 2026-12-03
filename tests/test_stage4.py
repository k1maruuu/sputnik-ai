"""Deterministic checks for required functions; no external APIs or real child data."""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from app.agent.clarification import missing_slot, parse_slot
from app.agent.state import Flows
from app.agent.tools import Registry, TOOLS
from app.config import Settings
from app.domain.models import DiaryEntry, Event, ReminderRule, now
from app.domain.services import Services, DomainError, materialize, recover_task
from app.integrations.diary import PostgresDiaryProvider
from app.integrations.weather import recommendations, weather
from app.scheduler import valid_notification


def service(role='parent'):
    db=MagicMock(); db.get=AsyncMock(); db.execute=AsyncMock(return_value=MagicMock()); db.flush=AsyncMock(); db.scalars=AsyncMock(return_value=MagicMock())
    u=SimpleNamespace(id=1,role=role,family_id=1,public_id='child')
    f=SimpleNamespace(id=1,is_demo=False,timezone='Asia/Yakutsk',city='Якутск')
    return Services(db,u,f)


@pytest.mark.parametrize('name,args',[
    ('save_diary_lesson',{'day':'2026-12-03','subject':'Математика','clock':'08:30','end_clock':'25:00'}),
    ('save_diary_homework',{'day':'2026-12-03','subject':'Математика','content':'x','child_id':'x'*33}),
    ('create_calendar_event',{'title':'Кружок','starts_at':'2026-12-03T08:30','reminder_minutes':-1}),
    ('set_event_reminder',{'event_id':1,'reminder_minutes':10081}),
    ('add_shopping_items',{'titles':[]}),
    ('add_shopping_items',{'titles':['a']*21}),
    ('add_shopping_items',{'titles':['a'],'allow_duplicates':True}),
    ('edit_reminder',{'rule_id':1,'title':'Будильник','day':'2026-12-03','clock':'07:00','recurrence':'weekdays'}),
])
def test_new_tool_validation(name,args):
    with pytest.raises(ValidationError): TOOLS[name].schema.model_validate(args)


def test_new_slots_and_defaults():
    assert missing_slot('save_diary_lesson',{'day':'2026-12-03','subject':'Математика','clock':'08:30'})=='end_clock'
    assert parse_slot('end_clock','9:15',date(2026,12,2))[0]=='09:15'
    assert parse_slot('titles','Молоко, хлеб',date(2026,12,2))[0]==['Молоко','хлеб']
    assert TOOLS['create_calendar_event'].schema.model_validate({'title':'Тест','starts_at':'2026-12-03T09:00'}).reminder_minutes==30
    assert Settings(_env_file=None).task_recovery_days==14
    with pytest.raises(ValidationError): Settings(_env_file=None,task_recovery_days=91)


async def test_diary_write_only_parent_and_linked_child():
    child=service('child')
    with pytest.raises(DomainError): await child.save_homework('2026-12-03','Математика','Упражнение 1')
    with pytest.raises(DomainError): await Registry(PostgresDiaryProvider,None).execute(child,'delete_diary_entry',{'entry_id':1})
    parent=service(); parent.s.get.return_value=DiaryEntry(id=9,child_id=33,day=date(2026,12,3),kind='homework',subject='Тест',content='Упражнение')
    parent.linked_child=AsyncMock(side_effect=DomainError('Нет доступа'))
    with pytest.raises(DomainError): await parent.delete_diary(9)
    parent.s.delete.assert_not_called()


async def test_diary_validates_lesson_interval():
    svc=service(); svc.target=AsyncMock(return_value=2)
    with pytest.raises(DomainError): await svc.save_lesson('2026-12-03','Математика','10:00','09:00')
    svc.s.add.assert_not_called()


async def test_diary_provider_formats_sources_timezone_and_filters():
    svc=service(); provider=PostgresDiaryProvider(svc.s,2,svc.f.timezone,False,6)
    lesson=DiaryEntry(id=1,child_id=2,day=date(2026,12,3),kind='lesson',subject='Математика',clock='08:30',end_clock='09:15')
    svc.s.scalars.return_value.all.return_value=[lesson]
    result=await provider.schedule(lesson.day)
    assert result[0]['time']=='2026-12-03T08:30:00+09:00'
    assert result[0]['end_time']=='2026-12-03T09:15:00+09:00' and result[0]['grade']==6
    q=svc.s.scalars.await_args.args[0].compile(dialect=postgresql.dialect())
    assert 'diary_entries.child_id' in str(q) and 2 in q.params.values()
    provider.entries=AsyncMock(return_value=[DiaryEntry(id=2,subject='Математика',content='Упражнение 1'),DiaryEntry(id=3,subject='Русский язык',content='Текст')])
    rows=await provider.homework(lesson.day,'математика')
    assert len(rows)==1 and rows[0]['source']=='Электронный дневник'


async def test_registry_merges_calendar_and_diary_once():
    svc=service('child'); svc.events=AsyncMock(return_value=[{'id':1,'title':'Кружок','time':'2026-12-03T15:00:00+09:00','calendar':'family'}])
    provider=SimpleNamespace(schedule=AsyncMock(return_value=[{'diary_id':9,'title':'Урок','time':'2026-12-03T08:30:00+09:00','calendar':'school'}]))
    svc.diary_provider=AsyncMock(return_value=provider)
    r=Registry(PostgresDiaryProvider,None)
    rows=await r.execute(svc,'get_calendar_events',{'day':'2026-12-03'})
    assert [x['title'] for x in rows]==['Урок','Кружок']
    provider.schedule.assert_awaited_once()
    svc.events.return_value=[{'title':'Кружок','time':'2026-12-03T15:00:00+09:00','calendar':'family'}]
    assert len(await r.execute(svc,'get_calendar_events',{'day':'2026-12-03','calendar':'family'}))==1
    provider.schedule.assert_awaited_once()


async def test_regular_recovery_uses_local_day_and_bounded_window(monkeypatch):
    svc=service(); today=svc.today
    task=SimpleNamespace(id=10,active=True,recurrence='daily',start_date=today-timedelta(days=20),reminder_minutes=30,local_time='12:00',weekdays=[])
    svc.s.scalars.return_value.all.return_value=[today]
    add=AsyncMock(); monkeypatch.setattr('app.domain.services.materialize',add)
    await recover_task(svc.s,task,svc.f,today,3)
    assert [c.args[3] for c in add.await_args_list]==[today-timedelta(days=i) for i in (3,2,1)]+[today+timedelta(days=1)]
    stmt=svc.s.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    assert 'missed' in stmt.params.values()
    add.reset_mock(); task.recurrence='once'
    await recover_task(svc.s,task,svc.f,today,3)
    add.assert_awaited_once_with(svc.s,task,svc.f,task.start_date)


async def test_materialize_past_regular_is_missed_not_active():
    svc=service(); yesterday=svc.today-timedelta(days=1)
    task=SimpleNamespace(id=1,active=True,recurrence='daily',start_date=yesterday,local_time='09:00',weekdays=[],reminder_minutes=30,child_id=2,description='Тест')
    svc.s.execute.return_value.scalar_one_or_none.return_value=9
    await materialize(svc.s,task,svc.f,yesterday)
    stmt=svc.s.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    assert stmt.params['status']=='missed' and svc.s.execute.await_count==1
    task.recurrence='once'; svc.s.execute.reset_mock()
    await materialize(svc.s,task,svc.f,yesterday)
    assert svc.s.execute.await_args.args[0].compile(dialect=postgresql.dialect()).params['status']=='active'


async def test_duplicate_shopping_requires_human_confirmation():
    svc=service(); svc.shopping=AsyncMock(return_value=[{'id':1,'title':'МОЛОКО','purchased':False},{'id':2,'title':'Хлеб','purchased':True}])
    assert [x['id'] for x in await svc.shopping_duplicates([' молоко ','хлеб'])]==[1]
    with pytest.raises(DomainError): await svc.add_items(['молоко','сыр'])
    svc.s.add_all.assert_not_called()
    flows=Flows(None,Settings(_env_file=None),Registry(None,None),None)
    flows.lock_user=AsyncMock(); flows.create=AsyncMock(side_effect=lambda svc,status,payload,ttl:SimpleNamespace(status=status,payload=payload,id='a'*32))
    result,args=await flows.prepare(svc,'add_shopping_items',{'titles':['молоко','сыр']})
    assert args is None and result['flow_status']=='confirmation_required' and 'МОЛОКО' in result['message']
    svc.s.add_all.assert_not_called()


async def test_stale_rule_and_event_notifications_rejected():
    svc=service(); due=now()+timedelta(minutes=10)
    event=Event(id=5,family_id=1,creator_id=1,calendar='family',title='Тест',starts_at=due,cancelled=False,version=2,reminder_minutes=30)
    svc.s.get.return_value=event
    n=SimpleNamespace(dedupe_key=f'event:5:{int(due.timestamp())}:1:1',recipient_id=1,subject_child_id=None)
    assert (await valid_notification(svc.s,n))[0] is False
    n.dedupe_key=f'event:5:{int(due.timestamp())}:1:2'; event.cancelled=True
    assert (await valid_notification(svc.s,n))[0] is False
    rule=ReminderRule(id=9,user_id=1,active=True,version=2,recurrence='once',once_at=due)
    svc.s.get.return_value=rule
    n.dedupe_key=f'rule:9:{svc.today}:1'
    assert (await valid_notification(svc.s,n))[0] is False
    n.dedupe_key=f'rule:9:{svc.today}:2'
    assert (await valid_notification(svc.s,n))==(True,rule)
    rule.active=False
    assert (await valid_notification(svc.s,n))[0] is False


async def test_reminder_ownership():
    svc=service(); svc.s.get.return_value=ReminderRule(id=1,user_id=99,active=True)
    with pytest.raises(DomainError): await svc.cancel_reminder(1)
    with pytest.raises(DomainError): await svc.edit_reminder(1,'Тест',str(svc.today),'09:00')


def test_weather_extreme_cold_wind_and_precipitation():
    assert 'Очень сильный мороз' in recommendations(-25,-36,80,40)
    assert 'сильного ветра' in recommendations(-25,-36,80,40)
    assert 'непромокаемая' in recommendations(-25,-36,80,40)
    assert 'зонт' in recommendations(18,16,80,0)


async def test_weather_api_success_and_failure(monkeypatch):
    def respond(request):
        if request.url.host.startswith('geocoding'):
            return httpx.Response(200,json={'results':[{'name':'Якутск','latitude':62.0,'longitude':129.0}]})
        assert 'wind_speed_10m_max' in request.url.params['daily']
        return httpx.Response(200,json={'daily':{'temperature_2m_min':[-25],'temperature_2m_max':[-18],
            'apparent_temperature_min':[-35],'apparent_temperature_max':[-25],'wind_speed_10m_max':[40],'precipitation_probability_max':[70]}})
    client=httpx.AsyncClient
    monkeypatch.setattr('app.integrations.weather.httpx.AsyncClient',lambda **kw:client(transport=httpx.MockTransport(respond),**kw))
    result=await weather('Якутск','2026-12-03')
    assert result['wind_kmh']==40 and result['feels_min_c']==-35 and 'latitude' not in result
    monkeypatch.setattr('app.integrations.weather.httpx.AsyncClient',lambda **kw:client(transport=httpx.MockTransport(lambda r:httpx.Response(503)),**kw))
    with pytest.raises(DomainError,match='Погодная станция пока не отвечает'): await weather('Якутск','2026-12-03')


async def test_delivery_retry_then_no_duplicate_on_next_tick(monkeypatch):
    from contextlib import asynccontextmanager
    from app.domain.models import Notification
    from app.scheduler import tick
    svc=service(); s=svc.s
    n=Notification(id=1,recipient_id=1,text='Synthetic reminder',due_at=now()-timedelta(seconds=1),attempts=0,retry_base=0,status='pending',dedupe_key='rule:9:2026-12-02:1')
    r=ReminderRule(id=9,user_id=1,active=True,version=1,recurrence='once',once_at=n.due_at)
    @asynccontextmanager
    async def begin(): yield s
    sessions=SimpleNamespace(begin=begin)
    s.scalar=AsyncMock(side_effect=lambda *_:n if n.status=='pending' and n.due_at<=now() else None)
    s.get.return_value=n
    bot=SimpleNamespace(send_message=AsyncMock(side_effect=[RuntimeError('synthetic timeout'),None]))
    monkeypatch.setattr('app.scheduler.schedule_pending',AsyncMock())
    monkeypatch.setattr('app.scheduler.valid_notification',AsyncMock(return_value=(True,r)))
    await tick(sessions,bot)
    assert n.attempts==1 and n.sent_at is None and r.active and n.due_at>now()
    n.due_at=now()-timedelta(seconds=1)
    await tick(sessions,bot); await tick(sessions,bot)
    assert n.sent_at is not None and not r.active and bot.send_message.await_count==2
