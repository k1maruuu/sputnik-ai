from app.agent.clarification import parse_slot
from app.agent.router import Route
"""Composite scenarios with real SQLAlchemy queries, synthetic data and mocked APIs."""
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine, select, event
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value
from pydantic import ValidationError

from app.agent.orchestrator import render
from app.agent.state import Flows
from app.agent.tools import Registry, TOOLS, READ_ONLY
from app.config import Settings
from app.domain.models import Base, Family, User, ParentChildLink, Task, TaskOccurrence, ReminderRule, Notification, HomeworkSession, now
from app.domain.services import Services, DomainError
from app.domain.tutor import Tutor
from app.domain.workflows import planned_tasks, school_plan, format_plan
from app.integrations.diary import PostgresDiaryProvider
from app.scheduler import tick, valid_notification


class AsyncFacade:
    def __init__(self,db): self.db=db
    def add(self,x): self.db.add(x)
    def add_all(self,x): self.db.add_all(x)
    async def get(self,*a,**kw):
        x=self.db.get(*a,**kw)
        # SQLite does not preserve tzinfo; the production PostgreSQL columns do.
        for field in ('due_at','starts_at','expires_at','once_at'):
            value=getattr(x,field,None)
            if isinstance(value,datetime) and value.tzinfo is None:
                set_committed_value(x,field,value.replace(tzinfo=timezone.utc))
        return x
    async def scalar(self,*a,**kw): return self.db.scalar(*a,**kw)
    async def scalars(self,*a,**kw): return self.db.scalars(*a,**kw)
    async def execute(self,*a,**kw): return self.db.execute(*a,**kw)
    async def flush(self): self.db.flush()
    async def refresh(self,x): self.db.refresh(x)
    @asynccontextmanager
    async def begin_nested(self):
        with self.db.begin_nested(): yield


@pytest.fixture
def family():
    engine=create_engine('sqlite://'); Base.metadata.create_all(engine)
    with Session(engine,expire_on_commit=False) as db:
        f=Family(id=1,city='Якутск',timezone='Asia/Yakutsk'); other=Family(id=2,city='Москва',timezone='Europe/Moscow')
        p=User(id=11,family_id=1,role='parent',name='Synthetic'); p2=User(id=12,family_id=1,role='parent',name='Synthetic')
        c=User(id=13,family_id=1,role='child',name='Synthetic',grade=6); outsider=User(id=21,family_id=2,role='child',name='Synthetic')
        db.add_all([f,other,p,p2,c,outsider,ParentChildLink(parent_id=11,child_id=13),ParentChildLink(parent_id=12,child_id=13)]); db.commit()
        @event.listens_for(db,'loaded_as_persistent')
        def restore_tz(session,obj):
            for field in ('expires_at','due_at','starts_at','once_at'):
                value=getattr(obj,field,None)
                if isinstance(value,datetime) and value.tzinfo is None:
                    set_committed_value(obj,field,value.replace(tzinfo=timezone.utc))
        s=AsyncFacade(db)
        settings=Settings(_env_file=None,large_model_enabled=False)
        llm=SimpleNamespace(settings=settings,budget_mode=AsyncMock(return_value='normal'),json=AsyncMock())
        tutor=Tutor(llm,SimpleNamespace(retrieve=AsyncMock(return_value=[])))
        registry=Registry(PostgresDiaryProvider,tutor,settings)
        async def mutate(s,rid,name,args,execute): return await execute()
        flows=Flows(None,settings,registry,SimpleNamespace(mutate=mutate))
        yield db,s,Services(s,p,f),Services(s,c,f),Services(s,outsider,other),registry,flows,llm
    engine.dispose()




async def test_preparation_joins_sources_and_filters_tasks(family,monkeypatch):
    db,s,p,c,outsider,registry,flows,llm=family
    day=str(p.today+timedelta(days=1))
    await p.save_lesson(day,'Математика','08:30','09:15')
    await p.save_homework(day,'Математика','Повторить дроби')
    await p.create_event('Семейное событие',day+'T18:00')
    await p.create_task('На завтра',day,'19:00')
    await p.create_task('Готовое',day,'19:00')
    done=db.scalar(select(TaskOccurrence).join(Task).where(Task.description=='Готовое')); done.status='done'
    await p.create_task('Ежедневное',str(p.today),'18:00',recurrence='daily')
    # Synthetic historical one-off + old recurring occurrence.
    for description,recurrence in [('Просроченное','once'),('Старая серия','daily')]:
        old=p.today-timedelta(days=2)
        t=Task(family_id=p.f.id,creator_id=p.u.id,child_id=c.u.id,description=description,start_date=old,local_time='18:00',recurrence=recurrence,weekdays=[])
        db.add(t); db.flush(); db.add(TaskOccurrence(task_id=t.id,day=old,due_at=now()-timedelta(days=2),status='active'))
    db.flush()
    before=len(db.scalars(select(TaskOccurrence)).all())
    monkeypatch.setattr('app.domain.workflows.weather',AsyncMock(return_value={'min_c':-25,'max_c':-18,'clothes':'Шапка и варежки'}))
    plan=await registry.execute(c,'get_school_plan',{'day':day})
    item=plan['children'][0]
    assert item['lessons'][0]['title']=='Математика' and item['homework'][0]['task']=='Повторить дроби'
    assert {x['description'] for x in item['tasks']}=={'На завтра','Ежедневное','Просроченное','Старая серия'}
    assert next(x for x in item['tasks'] if x['description']=='Старая серия')['due'].startswith(day)
    text=format_plan(plan)
    assert all(x in text for x in ('Семейное событие','Шапка и варежки','К урокам пригодятся материалы','просрочено'))
    assert len(db.scalars(select(TaskOccurrence)).all())==before  # read only, no materialization
    with pytest.raises(DomainError): await registry.execute(c,'get_school_plan',{'day':day,'child_id':outsider.u.public_id})
    monkeypatch.setattr('app.domain.workflows.weather',AsyncMock(side_effect=DomainError('weather unavailable')))
    partial=await school_plan(c,day)
    assert partial['unavailable']==['Погода'] and partial['children'][0]['homework']
    assert 'План неполный' in render('get_school_plan',partial)
    llm.json.assert_not_awaited()


async def test_after_school_uses_end_time_and_enqueues(family):
    db,s,p,c,outsider,registry,flows,llm=family
    day=str(p.today+timedelta(days=1))
    await p.save_lesson(day,'Математика','08:30','09:15')
    await p.save_lesson(day,'Русский','12:00','12:45')
    result=await registry.execute(p,'create_task_after_school',{'day':day,'description':'Убрать комнату','offset_minutes':60,'clock':'08:00'})
    assert result['time']==day+'T13:45:00+09:00' and result['reminder_minutes']==15
    t=db.get(Task,result['task_id']); o=db.scalar(select(TaskOccurrence).where(TaskOccurrence.task_id==t.id))
    n=db.scalar(select(Notification).where(Notification.dedupe_key==f'task:{o.id}'))
    assert n.recipient_id==c.u.id and o.due_at-n.due_at==timedelta(minutes=15)
    assert t.local_time=='13:45'
    with pytest.raises(DomainError): await registry.execute(c,'create_task_after_school',{'day':day,'description':'Нельзя','offset_minutes':60})
    with pytest.raises(DomainError): await registry.execute(p,'create_task_after_school',{'day':day,'description':'Чужой','offset_minutes':60,'child_id':outsider.u.public_id})




async def test_diary_failure_blocks_dependent_write(family,monkeypatch):
    db,s,p,c,outsider,registry,flows,llm=family
    monkeypatch.setattr(Services,'diary_schedule',AsyncMock(side_effect=DomainError('Дневник недоступен')))
    with pytest.raises(DomainError,match='Дневник недоступен'):
        await registry.execute(p,'create_task_after_school',{'day':str(p.today+timedelta(days=1)),'description':'Тест','offset_minutes':60,'clock':'12:00'})
    assert not db.scalars(select(Task)).all()




async def test_morning_summary_independent_and_editable(family):
    db,s,p,c,outsider,registry,flows,llm=family
    day=str(p.today+timedelta(days=1))
    pr=await registry.execute(p,'set_morning_summary',{'day':day,'clock':'07:00'})
    cr=await registry.execute(c,'set_morning_summary',{'day':day,'clock':'08:00'})
    assert pr['id']!=cr['id'] and (await p.reminders())[0]['kind']=='morning_summary'
    with pytest.raises(DomainError): await c.cancel_reminder(pr['id'])
    await p.edit_reminder(pr['id'],'План дня',day,'09:00','daily')
    rule=db.get(ReminderRule,pr['id']); assert rule.morning_summary and rule.version==2 and rule.local_time=='09:00'
    await p.cancel_reminder(pr['id']); assert not rule.active and db.get(ReminderRule,cr['id']).active
    llm.json.assert_not_awaited()


async def test_digest_generated_at_delivery_without_llm(family,monkeypatch):
    db,s,p,c,outsider,registry,flows,llm=family
    # Simulate the scheduler having already queued a daily rule notification.
    rule=ReminderRule(user_id=c.u.id,title='Утренняя сводка',start_date=p.today,local_time='00:00',recurrence='daily',weekdays=[],morning_summary=True)
    db.add(rule); db.flush()
    note=Notification(recipient_id=c.u.id,text='stale placeholder',due_at=now()-timedelta(seconds=1),dedupe_key=f'rule:{rule.id}:{p.today}:{rule.version}',status='pending',kind='personal_reminder',subject_child_id=c.u.id)
    db.add(note); db.flush()
    await p.save_lesson(str(p.today),'Новый урок','10:00','10:45')
    monkeypatch.setattr('app.domain.workflows.weather',AsyncMock(return_value={'min_c':-10,'max_c':-5,'clothes':'Куртка'}))
    monkeypatch.setattr('app.scheduler.schedule_pending',AsyncMock())
    @asynccontextmanager
    async def begin(): yield s
    bot=SimpleNamespace(send_message=AsyncMock())
    await tick(SimpleNamespace(begin=begin),bot); await tick(SimpleNamespace(begin=begin),bot)
    assert note.status=='sent' and bot.send_message.await_count==1
    assert 'Новый урок' in bot.send_message.await_args.args[1] and 'Куртка' in note.text
    llm.json.assert_not_awaited()


async def test_explicit_reminder_override_and_short_interval(family,monkeypatch):
    db,s,p,c,outsider,registry,flows,llm=family
    instant=now().replace(second=0,microsecond=0)
    monkeypatch.setattr('app.domain.workflows.now',lambda:instant)
    end=(instant+timedelta(minutes=5)).astimezone(ZoneInfo(p.f.timezone))
    day=str(end.date())
    monkeypatch.setattr(Services,'diary_schedule',AsyncMock(return_value=[{'end_time':end.isoformat()}]))
    result=await registry.execute(p,'create_task_after_school',{'day':day,'description':'Скоро','offset_minutes':0})
    assert result['reminder_minutes']==0
    result=await registry.execute(p,'create_task_after_school',{'day':day,'description':'Явно','offset_minutes':60,'reminder':5})
    assert result['reminder_minutes']==5


async def test_unknown_topic_does_not_create_learning_session(family):
    db,s,p,c,outsider,registry,flows,llm=family
    day=str(p.today+timedelta(days=1))
    await p.save_homework(day,'Математика','Упражнение 18')
    llm.json.return_value={'topic':''}
    with pytest.raises(DomainError,match='Тема в дневнике не указана'):
        await registry.execute(c,'prepare_diary_lesson',{'day':day,'subject':'Математика'})
    assert not db.scalars(select(HomeworkSession)).all()
    registry.tutor.rag.retrieve.assert_not_awaited()


async def test_scheduler_queues_and_deduplicates_daily_summary(family,monkeypatch):
    db,s,p,c,outsider,registry,flows,llm=family
    # Seed a rule as if it was created yesterday, then use the real scheduler.
    rule=ReminderRule(user_id=c.u.id,title='Утренняя сводка',start_date=p.today-timedelta(days=1),local_time='00:00',recurrence='daily',weekdays=[],morning_summary=True)
    db.add(rule); db.flush()
    await p.save_lesson(str(p.today),'Актуальный урок','10:00','10:45')
    monkeypatch.setattr('app.domain.workflows.weather',AsyncMock(return_value={'min_c':-10,'max_c':-5,'clothes':'Куртка'}))
    @asynccontextmanager
    async def begin(): yield s
    bot=SimpleNamespace(send_message=AsyncMock())
    await tick(SimpleNamespace(begin=begin),bot); await tick(SimpleNamespace(begin=begin),bot)
    notes=db.scalars(select(Notification)).all()
    assert len(notes)==1 and notes[0].status=='sent' and bot.send_message.await_count==1
    assert 'Актуальный урок' in notes[0].text
    llm.json.assert_not_awaited()


async def test_diary_lesson_preserves_rag_source(family):
    db,s,p,c,outsider,registry,flows,llm=family
    day=str(p.today+timedelta(days=1))
    await p.save_homework(day,'Математика','Повторить дроби')
    registry.tutor.rag.retrieve.return_value=[{'title':'Синтетический учебник','page':4,'content':'Дробь обозначает часть целого.'}]
    llm.json.side_effect=[{'topic':'Обыкновенные дроби'},{'subject':'Математика','explanation':'Дробь — часть целого.', 'questions':[{'question':'Что значит половина?','criterion':'Одна из двух частей'},{'question':'Что значит четверть?','criterion':'Одна из четырех частей'}]}]
    result=await registry.execute(c,'prepare_diary_lesson',{'day':day,'subject':'Математика','count':2})
    text=render('prepare_diary_lesson',result)
    assert 'Синтетический учебник, стр. 4' in text and 'Материалы учебника не найдены' not in text
    assert registry.tutor.rag.retrieve.await_args.args[-1]=='Математика Обыкновенные дроби'


async def test_named_children_selection_and_rename(family):
    db,s,p,c,outsider,registry,flows,llm=family
    c.u.name='Маша'
    sibling=User(id=14,family_id=p.f.id,role='child',name='Петя',grade=4)
    db.add(sibling); db.flush(); db.add(ParentChildLink(parent_id=p.u.id,child_id=sibling.id)); db.flush()
    rows=await p.children()
    assert [x['label'] for x in rows]==['Маша','Петя']
    assert [x['id'] for x in rows]==[c.u.public_id,sibling.public_id]
    with pytest.raises(DomainError,match='Выберите школьника'):
        await p.rename_child('Аня')
    await p.select_child(sibling.public_id)
    await p.rename_child('Миша')
    assert sibling.name=='Миша' and c.u.name=='Маша'
    assert await p.selected_child()==sibling.public_id
    await c.rename_child('Миша')
    rows=await p.children()
    assert {x['label'] for x in rows}=={'Миша (1)','Миша (2)'}
    assert {x['id'] for x in rows}=={c.u.public_id,sibling.public_id}
    with pytest.raises(DomainError): await p.select_child(outsider.u.public_id)
    assert await p.selected_child()==sibling.public_id


async def test_join_requires_explicit_child_name_and_grade(family):
    from app.domain.services import Accounts
    db,s,p,c,outsider,registry,flows,llm=family
    accounts=Accounts(s)
    token=await accounts.invite(p.u.id,'child'); db.flush()
    with pytest.raises(DomainError): await accounts.join(15,'Саша',token)
    with pytest.raises(DomainError): await accounts.join(15,'<имя>',token,6)
    assert await accounts.join(15,'Саша',token,6)=='child'
    db.flush()
    assert db.get(User,15).name=='Саша'
    assert any(x['label']=='Саша' for x in await p.children())


async def test_parent_names_are_per_child_and_reset(family):
    db,s,p,c,outsider,registry,_,_=family
    parent2=db.get(User,12)
    p.u.name='Анна'; parent2.name='Иван'
    sibling=User(id=14,family_id=p.f.id,role='child',name='Петя',grade=4)
    db.add_all([sibling,ParentChildLink(parent_id=11,child_id=14),ParentChildLink(parent_id=12,child_id=14)]); db.flush()
    sibling_svc=Services(s,sibling,p.f)
    assert {x['label'] for x in await c.parent_profiles()}=={'Анна','Иван'}
    await registry.execute(c,'set_parent_alias',{'parent_id':p.u.public_id,'alias':'Мама'})
    await c.set_parent_alias(parent2.public_id,'Папа')
    assert {x['label'] for x in await c.parent_profiles()}=={'Мама','Папа'}
    assert {x['label'] for x in await sibling_svc.parent_profiles()}=={'Анна','Иван'}
    await p.rename_self('Аня')
    assert next(x for x in await c.parent_profiles() if x['id']==p.u.public_id)['label']=='Мама'
    assert 'Аня' in {x['label'] for x in await sibling_svc.parent_profiles()}
    await c.set_parent_alias(p.u.public_id,None)
    assert 'Аня' in {x['label'] for x in await c.parent_profiles()}
    assert p.u.name=='Аня'


async def test_parent_alias_access_and_validation(family):
    db,s,p,c,outsider,registry,_,_=family
    foreign_parent=User(id=22,family_id=outsider.f.id,role='parent',name='Чужой')
    db.add_all([foreign_parent,ParentChildLink(parent_id=22,child_id=outsider.u.id)]); db.flush()
    with pytest.raises(DomainError): await c.set_parent_alias(foreign_parent.public_id,'Мама')
    with pytest.raises(DomainError): await outsider.set_parent_alias(p.u.public_id,'Мама')
    with pytest.raises(DomainError): await p.set_parent_alias(p.u.public_id,'Мама')
    with pytest.raises(DomainError): await registry.execute(p,'get_parents',{})
    with pytest.raises(DomainError): await c.set_parent_alias(p.u.public_id,'123')
    with pytest.raises(DomainError): await c.rename_self('')
    assert not db.get(ParentChildLink,(11,13)).parent_alias
    assert await c.parents()==[11,12]


async def test_parent_attribution_and_shopping_filter(family):
    from app.domain.models import ShoppingItem, Event
    db,s,p,c,outsider,registry,_,_=family
    p.u.name='Анна'; db.get(User,12).name='Иван'; await c.set_parent_alias(p.u.public_id,'Мама')
    db.add_all([ShoppingItem(family_id=p.f.id,title='Бананы',creator_id=11),ShoppingItem(family_id=p.f.id,title='Хлеб',creator_id=12),ShoppingItem(family_id=p.f.id,title='Старое'),ShoppingItem(family_id=outsider.f.id,title='Чужое',creator_id=outsider.u.id)])
    dt=datetime.now(timezone.utc)+timedelta(days=1)
    db.add(Event(family_id=p.f.id,creator_id=11,calendar='family',title='Прогулка',starts_at=dt))
    db.flush()
    rows=await c.shopping(); assert {x['title']:x['author'] for x in rows}=={'Бананы':'Мама','Хлеб':'Иван','Старое':None}
    filtered=await registry.execute(c,'get_shopping_list',{'parent_id':p.u.public_id})
    assert [x['title'] for x in filtered]==['Бананы']
    with pytest.raises(DomainError): await c.shopping(outsider.u.public_id)
    with pytest.raises(DomainError): await p.shopping(p.u.public_id)
    events=await c.events(dt.astimezone(ZoneInfo(c.f.timezone)).date().isoformat(),calendar='family')
    assert events[0]['author']=='Мама'
    shown=render('get_parents',await c.parent_profiles())
    assert 'Мама' in shown and p.u.public_id not in shown
    assert 'False' not in render('get_shopping_list',rows)


async def test_parent_task_filter_and_ambiguity(family):
    db,s,p,c,outsider,registry,flows,_=family
    p.u.name='Анна'; db.get(User,12).name='Иван'
    await c.set_parent_alias(p.u.public_id,'Мама')
    await c.set_parent_alias(db.get(User,12).public_id,'Мама')
    rows=await c.parent_profiles()
    assert {x['label'] for x in rows}=={'Мама (1)','Мама (2)'}
    await p.create_task('Помыть посуду',p.today.isoformat(),'23:59')
    other=Services(s,db.get(User,12),p.f)
    await other.create_task('Купить хлеб',p.today.isoformat(),'23:59')
    tasks=await c.tasks(parent_id=p.u.public_id)
    assert [x['description'] for x in tasks]==['Помыть посуду']
    assert tasks[0]['author'].startswith('Мама')
    with pytest.raises(DomainError): await c.tasks(parent_id=outsider.u.public_id)
    assert p.u.public_id not in render('get_tasks',tasks)


async def test_batch_shopping_and_linked_message(family,monkeypatch):
    from app.domain.models import ShoppingItem
    db,s,p,c,outsider,registry,_,_=family
    monkeypatch.setattr(Services,'lock_shopping',AsyncMock())  # PostgreSQL advisory lock is tested separately
    await p.add_items(['Хлеб','Молоко','Яйца'])
    await outsider.add_items(['Чужое'])
    result=await registry.execute(p,'shopping_batch',{'action':'buy','scope':'all'})
    assert result['affected_count']==3 and result['remaining_count']==3
    result=await registry.execute(p,'shopping_batch',{'action':'unbuy','scope':'ids','item_ids':[(await p.shopping())[0]['id']]})
    assert result['affected_count']==1
    result=await registry.execute(p,'shopping_batch',{'action':'delete','scope':'purchased'})
    assert result['affected_count']==2 and result['remaining_count']==1
    foreign_id=(await outsider.shopping())[0]['id']
    with pytest.raises(DomainError):
        await registry.execute(p,'shopping_batch',{'action':'delete','scope':'ids','item_ids':[foreign_id]})
    assert len(await outsider.shopping())==1
    result=await registry.execute(p,'telegram_send_message',{'member_id':c.u.public_id,'message':'Купи батон после школы'})
    assert result['status']=='queued' and result['message']=='Купи батон после школы'
    row=db.get(Notification,result['notification_id'])
    assert row.recipient_id==c.u.id and row.status=='pending'
    assert (await valid_notification(s,row))[0]
    assert (await p.family_message_status(row.id))['status']=='pending'
    with pytest.raises(DomainError): await outsider.family_message_status(row.id)
    with pytest.raises(DomainError): await p.send_family_message(outsider.u.public_id,'Чужой')
    db.delete(db.get(ParentChildLink,(p.u.id,c.u.id))); db.flush()
    assert not (await valid_notification(s,row))[0]


async def test_history_is_private_and_context_keeps_member(family):
    from app.domain.models import ChatMessage
    from app.agent.history import recent
    from app.agent.context import load_context
    db,s,p,c,outsider,_,_,llm=family
    c.u.name='Тимур'
    db.add_all([ChatMessage(user_id=p.u.id,family_id=p.f.id,event_key='p1',role='user',content='Расписание Тимура'),
                ChatMessage(user_id=c.u.id,family_id=c.f.id,event_key='c1',role='user',content='Личный вопрос'),
                ChatMessage(user_id=outsider.u.id,family_id=outsider.f.id,event_key='x1',role='user',content='Другая семья')]); db.flush()
    assert [r['content'] for r in await recent(p)]==['Расписание Тимура']
    assert await recent(p,query='Личный')==[]
    context=await load_context(p,llm.settings)
    assert context['profile']['linked_members'][0]['label']=='Тимур'
    assert 'Личный' not in str(context) and 'Другая семья' not in str(context)


def test_route_and_tool_scopes():
    assert Route(groups=['family'],complexity='complex',needs_tools=True,scenario='school_plan').workflow=='independent_reads'
    assert Route(groups=['family'],complexity='complex',needs_tools=True,workflow='independent_reads',scenario='after_school').workflow=='dependent'
    with pytest.raises(ValidationError): Route(groups=['calendar'],complexity='complex',needs_tools=True,scenario='after_school')
    assert 'get_school_plan' in READ_ONLY and 'create_task_after_school' not in READ_ONLY
    assert TOOLS['create_task_after_school'].roles==('parent',)
    assert TOOLS['prepare_diary_lesson'].roles==('child',)
    assert parse_slot('offset_minutes','60',datetime.now().date())[0]==60


async def test_no_lessons_requires_saved_clarification(family):
    db,s,p,c,outsider,registry,flows,llm=family
    day=str(p.today+timedelta(days=1)); args={'day':day,'description':'Убраться','offset_minutes':60,'clock':'11:00'}
    # Even a clock invented by the controller cannot bypass the human clarification.
    pending,validated=await flows.prepare(p,'create_task_after_school',args)
    assert validated is None and 'нет времени окончания уроков' in pending['message']
    assert not db.scalars(select(Task)).all()
    result=await flows.intercept(p,'17:00','request-2')
    assert result['final_status']=='completed' and '17:00' in result['message']
    assert len(db.scalars(select(Task)).all())==1
    assert db.scalar(select(Task)).local_time=='17:00'


async def test_diary_lesson_choice_rag_and_parent_report(family):
    db,s,p,c,outsider,registry,flows,llm=family
    day=str(p.today+timedelta(days=1))
    await p.save_homework(day,'Математика','Повторить дроби')
    second=await p.save_homework(day,'Математика','Повторить проценты')
    args={'day':day,'subject':'Математика','count':2,'homework_id':second['id']}
    pending,validated=await flows.prepare(c,'prepare_diary_lesson',args)
    assert validated is None and 'Повторить дроби' in pending['message'] and 'Повторить проценты' in pending['message']
    assert not db.scalars(select(HomeworkSession)).all()
    llm.json.side_effect=[{'topic':'Проценты'},{'subject':'Математика','explanation':'Проценты — сотые доли.', 'questions':[{'question':'Что такое процент?','criterion':'Сотая доля'},{'question':'Что такое 50%?','criterion':'Половина'}]}]
    result=await flows.intercept(c,'2','study-request')
    assert result['final_status']=='completed' and 'Материалы учебника не найдены' in result['message']
    session=db.scalar(select(HomeworkSession)); assert session.topic=='Проценты'
    assert registry.tutor.rag.retrieve.await_args.args[-1]=='Математика Проценты'
    llm.json.side_effect=None; llm.json.return_value={'points':[2,2],'feedback':'Верно','recommendations':'Продолжай'}
    await registry.tutor.ready(c,session.id); await registry.tutor.submit(c,session.id,1,'Сотая доля'); await registry.tutor.submit(c,session.id,2,'Половина'); await registry.tutor.evaluate(c,session.id)
    assert {n.recipient_id for n in db.scalars(select(Notification)).all()}=={11,12}
    with pytest.raises(DomainError): await registry.execute(outsider,'prepare_diary_lesson',args)
