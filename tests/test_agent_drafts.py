"""Real SQLAlchemy persistence on SQLite; not a PostgreSQL locking test."""
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine, event, select, func
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value
from app.agent import drafts
from app.agent.context import load_context
from app.agent.mcp import ToolServer, allowed_names
from app.agent.operations import Journal, stable_id
from app.agent.state import CLARIFICATION_REQUIRED, CONFIRMATION_REQUIRED, COMPLETED, CANCELLED, prompt
from app.agent.tools import Registry
from app.config import Settings
from app.domain.models import Base, AgentRequest, AgentOperation, DialogFlow, Family, User, ParentChildLink, ShoppingItem, Task, now
from app.domain.services import DomainError, Services


class SessionAdapter:
    def __init__(self, db): self.db = db
    def add(self, obj): self.db.add(obj)
    def add_all(self, objs): self.db.add_all(objs)
    async def get(self, *args, **kwargs): return self.db.get(*args, **kwargs)
    async def scalar(self, *args, **kwargs): return self.db.scalar(*args, **kwargs)
    async def scalars(self, *args, **kwargs): return self.db.scalars(*args, **kwargs)
    async def execute(self, *args, **kwargs): return self.db.execute(*args, **kwargs)
    async def flush(self): self.db.flush()
    async def delete(self, obj): self.db.delete(obj)


class Sessions:
    def __init__(self, engine): self.engine = engine
    @asynccontextmanager
    async def __call__(self):
        with Session(self.engine, expire_on_commit=False) as db:
            yield SessionAdapter(db)
    @asynccontextmanager
    async def begin(self):
        with Session(self.engine, expire_on_commit=False) as db, db.begin():
            yield SessionAdapter(db)


@pytest.fixture
def runtime(monkeypatch):
    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    # SQLite stores naive datetimes; PostgreSQL preserves timezone-aware timestamps.
    def restore_tz(session, obj):
        for field in ('expires_at', 'created_at', 'updated_at', 'due_at', 'starts_at', 'once_at'):
            val = getattr(obj, field, None)
            if isinstance(val, datetime) and val.tzinfo is None:
                set_committed_value(obj, field, val.replace(tzinfo=timezone.utc))
    event.listen(Session, 'loaded_as_persistent', restore_tz)
    with Session(engine) as db, db.begin():
        db.add_all([Family(id=1,city='Якутск',timezone='Asia/Yakutsk'), Family(id=2,city='Москва',timezone='Europe/Moscow'),
                    User(id=11,family_id=1,role='parent',name='Parent'), User(id=12,family_id=1,role='parent',name='Other parent'),
                    User(id=13,family_id=1,role='child',name='Петя',grade=6), User(id=14,family_id=1,role='child',name='Саша',grade=7),
                    User(id=21,family_id=2,role='parent',name='Outsider'), ParentChildLink(parent_id=11,child_id=13),
                    ParentChildLink(parent_id=11,child_id=14)])
    # This PostgreSQL-only advisory lock is exercised by opt-in service tests.
    monkeypatch.setattr(Services, 'lock_shopping', AsyncMock())
    settings = Settings(_env_file=None)
    sessions = Sessions(engine)
    journal = Journal(sessions)
    registry = Registry(None,None,settings)
    counter = 0
    async def server(text='', actor=11):
        nonlocal counter
        counter += 1
        async with sessions() as s:
            user = await s.get(User, actor)
        rid = stable_id(actor, user.family_id, counter)
        await journal.start(rid,user)
        host = ToolServer(sessions,registry,journal,settings,user,user.family_id,rid)
        host.goal = host.user_text = text
        return host
    yield SimpleNamespace(server=server,sessions=sessions,journal=journal,settings=settings)
    event.remove(Session, 'loaded_as_persistent', restore_tz)
    engine.dispose()


async def test_clarify_switch_topic_then_resume_with_corrected_child(runtime):
    r=runtime
    first=await r.server('Поручи Пете математику завтра, ой нет, Саше, и напомни ему')
    result=await first.execute('defer_request',{'question':'К какому времени Саше выполнить математику?', 'remaining':'Математика Саше завтра, напоминание 15 минут'})
    assert result['status']=='clarification_required', result
    ident=first.draft_id
    assert await drafts.finish(first,'waiting')
    # Independent shopping request must not consume the saved question.
    second=await r.server('Добавь молоко')
    assert (await second.execute('add_to_shopping_list',{'title':'Молоко'}))['status']=='success'
    assert not await drafts.finish(second,'completed')
    async with r.sessions() as s:
        row=await s.get(DialogFlow,ident)
        assert row.status==CLARIFICATION_REQUIRED and row.active
        assert prompt(row)==result['message']
        svc=await second.service(s)
        ctx=await load_context(svc,r.settings)
        assert [x['id'] for x in ctx['saved_requests']]==[ident]
        assert await s.scalar(select(func.count(Task.id)))==0
    # A fresh host, simulating a new request/process, retrieves the full original intent.
    third=await r.server('Нет, послезавтра к 18:00')
    resumed=await third.execute('resume_request',{'draft_id':ident})
    assert resumed['status']=='success', resumed
    data=resumed['data']
    assert 'Саше' in data['source'] and data['turns'][-1]['text']=='Нет, послезавтра к 18:00'
    assert data['turns'][0]['at'] and data['turns'][-1]['at'] and data['already_committed']==[]
    async with r.sessions() as s:
        child=await s.get(User,14)
        day=(await third.service(s)).today+timedelta(days=2)
    result=await third.execute('create_task',{'description':'Математика','day':str(day),'clock':'18:00','child_id':child.public_id,'reminder':15})
    assert result['status']=='success', result
    assert not await drafts.finish(third,'completed')
    async with r.sessions() as s:
        task=await s.scalar(select(Task))
        assert task.child_id==14 and task.reminder_minutes==15 and task.local_time=='18:00' and task.start_date==day
        assert (await s.get(DialogFlow,ident)).status==COMPLETED
        assert await s.scalar(select(func.count(ShoppingItem.id)))==1


async def test_crash_after_write_restarts_from_durable_receipts_without_duplicate(runtime):
    r=runtime
    first=await r.server('Добавь хлеб и молоко')
    args={'title':'Хлеб'}
    assert (await first.execute('add_to_shopping_list',args))['status']=='success'
    ident=first.draft_id
    # Simulate process loss before final response/finish: both receipt and draft survive.
    async with r.sessions() as s:
        row=await s.get(DialogFlow,ident)
        assert row.status==CLARIFICATION_REQUIRED and not row.active
        assert row.payload['request_ids']==[first.rid]
        assert await s.scalar(select(func.count(AgentOperation.id)))==1
    second=await r.server('Продолжи покупки')
    resumed=await second.execute('resume_request',{'draft_id':ident})
    assert resumed['status']=='success', resumed
    assert resumed['data']['already_committed'][0]['result']['title']=='Хлеб'
    assert (await second.execute('add_to_shopping_list',args))['status']=='success'
    assert (await second.execute('add_to_shopping_list',{'title':'Молоко'}))['status']=='success'
    await drafts.finish(second,'completed')
    async with r.sessions() as s:
        assert sorted(await s.scalars(select(ShoppingItem.title)))==['Молоко','Хлеб']
        assert await s.scalar(select(func.count(AgentOperation.id)))==2
        assert (await s.get(DialogFlow,ident)).status==COMPLETED
        assert await s.scalar(select(func.count(AgentRequest.id)))==2


async def test_old_confirmation_becomes_non_executable_draft(runtime):
    r=runtime
    seed=await r.server('Добавь хлеб и молоко')
    assert (await seed.execute('add_shopping_items',{'titles':['Хлеб','Молоко']}))['status']=='success'
    await drafts.finish(seed,'completed')
    first=await r.server('Удали все покупки')
    pending=await first.execute('shopping_batch',{'action':'delete','scope':'all'})
    assert pending['status']=='confirmation_required',pending
    ident,revision=pending['data']['id'],pending['data']['revision']
    next_host=await r.server('Нет, только хлеб')
    async with r.sessions.begin() as s:
        converted=await drafts.invalidate_pending(next_host,await next_host.service(s))
    assert converted[0]['id']==ident
    with pytest.raises(DomainError):
        await next_host.confirm(ident,revision,True)
    resumed=await next_host.execute('resume_request',{'draft_id':ident})
    assert resumed['status']=='success' and resumed['data']['turns'][-1]['text']=='Нет, только хлеб'
    async with r.sessions() as s:
        bread=await s.scalar(select(ShoppingItem.id).where(ShoppingItem.title=='Хлеб'))
    new=await next_host.execute('change_shopping_item',{'action':'delete','item_id':bread})
    assert new['status']=='confirmation_required',new
    assert new['data']['id']!=ident
    async with r.sessions() as s:
        assert await s.scalar(select(func.count(ShoppingItem.id)))==2
        row=await s.get(DialogFlow,new['data']['id'])
        assert row.status==CONFIRMATION_REQUIRED and row.payload['args']['item_id']==bread
    callback=await r.server('')
    await callback.confirm(new['data']['id'],new['data']['revision'],True)
    await drafts.finish(callback,'completed')
    async with r.sessions() as s:
        assert list(await s.scalars(select(ShoppingItem.title)))==['Молоко']


@pytest.mark.parametrize('actor',[12,13,21])
async def test_draft_is_private_even_within_same_family(runtime,actor):
    first=await runtime.server('Секретная синтетическая просьба')
    assert (await first.execute('defer_request',{'question':'Когда?', 'remaining':'Напоминание'}))['status']=='clarification_required'
    intruder=await runtime.server('Продолжи',actor)
    for name in ('resume_request','discard_request'):
        result=await intruder.execute(name,{'draft_id':first.draft_id})
        assert result['status']=='conflict',result
    async with runtime.sessions() as s:
        ctx=await load_context(await intruder.service(s),runtime.settings)
        assert ctx['saved_requests']==[] and 'Секретная' not in str(ctx)
        assert (await s.get(DialogFlow,first.draft_id)).status==CLARIFICATION_REQUIRED


async def test_expired_or_missing_receipts_fail_closed(runtime):
    r=runtime
    first=await r.server('Добавь хлеб и молоко')
    assert (await first.execute('add_to_shopping_list',{'title':'Хлеб'}))['status']=='success'
    ident=first.draft_id
    async with r.sessions.begin() as s:
        row=await s.get(DialogFlow,ident)
        row.payload={**row.payload,'request_ids':['absent']}
    other=await r.server('Продолжи')
    assert (await other.execute('resume_request',{'draft_id':ident}))['status']=='conflict'
    async with r.sessions.begin() as s:
        row=await s.get(DialogFlow,ident)
        row.expires_at=now()-timedelta(seconds=1)
    assert (await other.execute('resume_request',{'draft_id':ident}))['status']=='conflict'


async def test_discard_never_undoes_committed_actions_and_resume_after_write_rejected(runtime):
    r=runtime
    first=await r.server('Добавь хлеб, а потом напомни про покупку')
    assert (await first.execute('add_to_shopping_list',{'title':'Хлеб'}))['status']=='success'
    assert (await first.execute('defer_request',{'question':'Во сколько?', 'remaining':'Личное напоминание'}))['status']=='clarification_required'
    second=await r.server('Добавь яйца, потом продолжи')
    assert (await second.execute('add_to_shopping_list',{'title':'Яйца'}))['status']=='success'
    assert (await second.execute('resume_request',{'draft_id':first.draft_id}))['status']=='conflict'
    await drafts.finish(second,'completed')
    third=await r.server('Отмени напоминание из прошлой просьбы')
    assert (await third.execute('discard_request',{'draft_id':first.draft_id}))['status']=='success'
    async with r.sessions() as s:
        assert (await s.get(DialogFlow,first.draft_id)).status==CANCELLED
        assert await s.scalar(select(func.count(ShoppingItem.id)))==2


async def test_control_tools_only_available_via_actor_bound_mcp(runtime):
    for role in ('parent','child'):
        assert drafts.CONTROL_TOOLS <= allowed_names(role)
        assert not drafts.CONTROL_TOOLS & {x['function']['name'] for x in Registry(None,None).definitions(role)}
    host=await runtime.server('Уточни')
    host.allowed_goals={'create_task'}
    result=await host.execute('defer_request',{'question':'Когда?', 'remaining':'Поручение'})
    assert result['status']=='forbidden'
    async with runtime.sessions() as s:
        assert await s.scalar(select(func.count(DialogFlow.id)))==0


async def test_new_resume_invalidates_older_host_before_write(runtime):
    r=runtime
    first=await r.server('Добавь хлеб и молоко')
    assert (await first.execute('add_to_shopping_list',{'title':'Хлеб'}))['status']=='success'
    old=await r.server('Продолжи')
    newest=await r.server('Продолжи покупки')
    for host in (old,newest):
        assert (await host.execute('resume_request',{'draft_id':first.draft_id}))['status']=='success'
    assert (await old.execute('add_to_shopping_list',{'title':'Молоко'}))['status']=='conflict'
    assert (await old.execute('defer_request',{'question':'Когда?', 'remaining':'Молоко'}))['status']=='conflict'
    await drafts.finish(old,'completed')
    assert (await newest.execute('add_to_shopping_list',{'title':'Молоко'}))['status']=='success'
    await drafts.finish(newest,'completed')
    async with r.sessions() as s:
        assert sorted(await s.scalars(select(ShoppingItem.title)))==['Молоко','Хлеб']
        assert (await s.get(DialogFlow,first.draft_id)).status==COMPLETED


async def test_pause_resume_controls_do_not_execute_saved_request(runtime):
    r=runtime
    first=await r.server('Поручи Саше математику')
    assert (await first.execute('defer_request',{'question':'Когда?', 'remaining':'Математика Саше'}))['status']=='clarification_required'
    pause=await r.server('/pause')
    async with r.sessions.begin() as s:
        result=await pause.flows.intercept(await pause.service(s),'/pause',pause.rid)
        assert result['final_status']=='completed'
    resume=await r.server('/resume')
    async with r.sessions.begin() as s:
        result=await resume.flows.intercept(await resume.service(s),'/resume',resume.rid)
        assert result['message']=='Когда?' and result['final_status']=='waiting'
        assert await s.scalar(select(func.count(Task.id)))==0


async def test_study_answer_cannot_be_substring_or_invented(runtime):
    host=await runtime.server('Ответ: 12',actor=13)
    # Reject before the registry or grading code can write anything.
    result=await host.execute('study_answer',{'answer':'2'})
    assert result['status']=='validation_error', result
    result=await host.execute('study_answer',{'answer':'12'})
    assert result['status']=='validation_error', result
