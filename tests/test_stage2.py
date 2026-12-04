"""Deterministic stage-2 unit checks; PostgreSQL transactions have separate live tests."""
from datetime import date, timedelta
from inspect import Parameter, iscoroutinefunction, signature
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import pytest
from pydantic import ValidationError
from app.agent.clarification import parse_slot,missing_slot
from app.agent.schemas import result_contract
from app.agent.tools import TOOLS, HUMAN_ONLY, READ_ONLY, Registry
from app.agent.state import Flows,CLARIFICATION_REQUIRED,CONFIRMATION_REQUIRED,COMPLETED,FAILED,CANCELLED,EXPIRED,destructive,prompt
from app.agent.prompts import SYSTEM_PROMPT
from app.domain.models import now
from app.domain.services import Services,DomainError
from app.domain import workflows
from app.domain.tutor import Tutor
from app.integrations.weather import weather
from app.config import Settings

TODAY=date(2026,12,1)


def test_tool_registry_covers_handlers_schemas_and_roles():
    registry = Registry(None, None)
    declared = {role:{definition['function']['name'] for definition in registry.definitions(role)}
                for role in ('parent','child')}
    for role, names in declared.items():
        assert names == {name for name, tool in TOOLS.items()
                         if role in tool.roles and tool.group not in ('control','dialogue') and name not in HUMAN_ONLY}
    assert READ_ONLY <= TOOLS.keys()
    for group, name in (('family','get_school_plan'),('family','create_task_after_school'),('tutor','prepare_diary_lesson'),('calendar','set_morning_summary')):
        assert TOOLS[name].group == group and any(name in names for names in declared.values())

    for name, tool in TOOLS.items():
        if tool.group == 'control':
            assert name == 'request_clarification'
            continue
        if tool.group == 'dialogue':
            from app.agent.mcp import allowed_names
            assert all(name in allowed_names(role) for role in tool.roles)
            continue
        fields = set(tool.schema.model_fields)
        if tool.method == 'weather':
            handler, injected = weather, {'city'}
        elif tool.method in ('school_plan','task_after_school','prepare_lesson'):
            handler, injected = getattr(workflows, tool.method), {'svc','tutor'}
        elif tool.method in ('books','history','context'):
            continue  # Registry supplies the actor-bound DB/RAG context.
        elif tool.group == 'tutor':
            handler, injected = getattr(Tutor, tool.method), {'self','svc'}
        else:
            handler, injected = getattr(Services, tool.method), {'self','settings'}
        assert iscoroutinefunction(handler), name
        params = signature(handler).parameters
        required = {key for key, param in params.items() if param.default is Parameter.empty} - injected
        assert required <= fields <= (params.keys() - injected), name


@pytest.mark.parametrize('name,args,field',[
    ('create_task',{'description':'Тест'},'day'),
    ('create_task',{'description':'Тест','day':'2026-12-01'},'clock'),
    ('create_task',{'description':'Тест','day':'2026-02-30','clock':'10:00'},'day'),
    ('create_calendar_event',{'title':'Тест'},'starts_at'),
    ('change_calendar_event',{'event_id':1,'action':'move'},'new_time'),
    ('set_recurring_reminder',{'title':'Тест','day':'2026-12-01','clock':'07:00','recurrence':'weekdays'},'weekdays'),
    ('mark_task_done',{},'oid'),
    ('approve_calendar_change',{'change_id':2},'accept'),
    ('get_calendar_events',{},None),
    ('create_task',{'actor_id':42},None),
])
def test_missing_slot(name,args,field): assert missing_slot(name,args)==field

@pytest.mark.parametrize('name,args',[
    ('create_task',{'description':'Тест','day':'2026-12-01','clock':'24:00'}),
    ('get_calendar_events',{'days':8}),
    ('create_calendar_event',{'title':'Тест','starts_at':'2026-12-02'}),
    ('create_task',{'description':'Тест','day':'2026-12-01','clock':'10:00','reminder':-1}),
    ('set_recurring_reminder',{'title':'Тест','day':'2026-12-01','clock':'07:00','recurrence':'weekdays','weekdays':[1,1]}),
    ('change_calendar_event',{'event_id':1,'action':'cancel','new_time':'2026-12-03T13:00'}),
    ('mark_task_done',{'oid':True}),
    ('mark_task_done',{'oid':'1'}),
    ('explain_homework_topic',{'topic':'Тест','count':6}),
])
def test_invalid_argument_schema(name,args):
    with pytest.raises(ValidationError): TOOLS[name].schema.model_validate(args)


def test_explicit_safe_defaults_and_scope():
    assert TOOLS['get_calendar_events'].schema.model_validate({}).day is None
    args=TOOLS['create_task'].schema.model_validate({'description':'Тест','day':'2026-12-01','clock':'10:00'})
    assert args.recurrence=='once' and args.reminder==0 and args.child_id is None
    assert 'request_clarification' not in [x['function']['name'] for x in Registry(None,None).definitions('parent')]


def test_date_time_accumulation_and_compound_reply():
    val,parts=parse_slot('when','завтра',TODAY)
    assert val is None and parts=={'day':'2026-12-02'}
    assert parse_slot('when','в 7:00',TODAY,parts=parts)[0]=='2026-12-02T07:00'
    assert parse_slot('day','завтра в 15:00',TODAY)==('2026-12-02',{'day':'2026-12-02','clock':'15:00'})
    assert parse_slot('when','завтра в 24:00',TODAY)[0] is None


def test_object_selection_cannot_guess_id_or_duplicate_title():
    choices=[{'value':2,'label':'Математика · #2'},{'value':15,'label':'Математика · #15'},{'value':91,'label':'Физика · #91'}]
    assert parse_slot('event_id','2',TODAY,choices)[0]==15
    assert parse_slot('event_id','первое',TODAY,choices)[0]==2
    assert parse_slot('event_id','#91',TODAY,choices)[0]==91
    assert parse_slot('event_id','физика',TODAY,choices)[0]==91
    assert parse_slot('event_id','Математика',TODAY,choices)[0] is None
    assert parse_slot('event_id','777',TODAY,choices)[0] is None


def test_contract_and_prompt_roles():
    assert result_contract({'pending_approval':1}).status=='confirmation_required'
    assert result_contract({'flow_status':'clarification_required','message':'Когда?'}).status=='clarification_required'
    assert result_contract({'error':'Нет доступа','error_status':'forbidden'}).status=='forbidden'
    assert result_contract({'error':'Неверно','error_status':'clarification_required'}).status=='validation_error'
    assert result_contract({'status':'stale'}).status=='conflict'
    assert result_contract([]).status=='success'
    assert 'школьник не создаёт поручения' in SYSTEM_PROMPT
    assert 'не подменяй работу школьника' in SYSTEM_PROMPT


def fake_row(**kw):
    return SimpleNamespace(**({'id':'a'*32,'revision':1,'active':True,'status':CLARIFICATION_REQUIRED,'payload':{'tool':'create_task','args':{'description':'Тест'},'field':'day','choices':[],'parts':{}},'expires_at':now()+timedelta(hours=1),'updated_at':now(),'event_change_id':None}|kw))


def fixture(rows=(),role='parent'):
    db=MagicMock(); db.flush=AsyncMock(); db.refresh=AsyncMock()
    svc=SimpleNamespace(s=db,u=SimpleNamespace(id=1,role=role,family_id=1),f=SimpleNamespace(id=1,timezone='Asia/Yakutsk'),today=TODAY,children=AsyncMock(return_value=[{'id':'child1','label':'Школьник 1'}]))
    registry=SimpleNamespace(execute=AsyncMock(return_value={'task_id':77,'description':'Тест'}))
    async def mutate(s,rid,name,args,execute): return await execute()
    journal=SimpleNamespace(mutate=AsyncMock(side_effect=mutate))
    flows=Flows(None,Settings(_env_file=None),registry,journal)
    flows.lock_user=AsyncMock(); flows.rows=AsyncMock(side_effect=lambda _: [r for r in rows if r.status in (CLARIFICATION_REQUIRED,CONFIRMATION_REQUIRED)])
    async def create(svc,status,payload,ttl): return fake_row(status=status,payload=payload,expires_at=now()+ttl)
    flows.create=AsyncMock(side_effect=create)
    return svc,flows,registry


async def test_mark_task_done_candidates_use_imported_or():
    svc,flows,_=fixture()
    svc.target=AsyncMock(side_effect=lambda value: value)
    svc.tasks=AsyncMock(return_value=[])
    svc.s.execute=AsyncMock(return_value=SimpleNamespace(all=lambda: []))
    assert await flows.candidates(svc,'mark_task_done','oid',{})==([],False)


async def test_prepare_missing_fields_then_multiple_children():
    svc,flows,r=fixture()
    first,args=await flows.prepare(svc,'create_task',{'description':'Тест'})
    assert args is None and first['flow_status']=='clarification_required' and 'дату' in first['message']
    r.execute.assert_not_awaited()
    svc.children.return_value=[{'id':'child1','label':'Школьник 1'},{'id':'child2','label':'Школьник 2'}]
    second,args=await flows.prepare(svc,'create_task',{'description':'Тест','day':'2026-12-01','clock':'10:00'})
    assert args is None and 'Школьник 2' in second['message']
    assert flows.create.call_args.args[2]['choices'][1]['value']=='child2'


async def test_prepare_single_child_and_dangerous_write():
    svc,flows,r=fixture()
    result,args=await flows.prepare(svc,'create_task',{'description':'Тест','day':'2026-12-01','clock':'10:00'})
    assert result is None and args['child_id']=='child1'
    flows.snapshot=AsyncMock(return_value=('version','Отменить серию?'))
    pending,args=await flows.prepare(svc,'cancel_task_series',{'task_id':1})
    assert args is None and pending['flow_status']=='confirmation_required'
    r.execute.assert_not_awaited()
    assert destructive('change_calendar_event',{'action':'cancel'}) and not destructive('change_calendar_event',{'action':'move'})


async def test_resume_slot_executes_only_saved_tool_without_llm():
    row=fake_row(); svc,flows,r=fixture([row])
    first=await flows.intercept(svc,'завтра','rid1')
    assert first['final_status']=='waiting' and row.payload['args']['day']=='2026-12-02' and row.payload['field']=='clock'
    r.execute.assert_not_awaited()
    second=await flows.intercept(svc,'17:00','rid2')
    assert second['final_status']=='completed' and row.status==COMPLETED and not row.active
    assert r.execute.await_args.args[1]=='create_task'
    assert r.execute.await_args.args[2]['clock']=='17:00' and r.execute.await_args.args[2]['child_id']=='child1'
    stale=await flows.intercept(svc,'', 'rid3',action=(row.id,1,'0'))
    assert stale['final_status']=='failed' and 'Кнопка устарела' in stale['message']
    assert r.execute.await_count==1


async def test_pause_resume_and_cancel():
    row=fake_row(); svc,flows,r=fixture([row])
    assert (await flows.intercept(svc,'Какая погода?', 'r1'))=={'route_new':True} and not row.active
    resumed=await flows.intercept(svc,'/resume','r2')
    assert resumed['final_status']=='waiting' and row.active
    await flows.intercept(svc,'/cancel','r3')
    assert row.status==CANCELLED and not row.active
    r.execute.assert_not_awaited()


async def test_confirmation_snapshot_prevents_stale_write():
    row=fake_row(status=CONFIRMATION_REQUIRED,payload={'tool':'cancel_task_series','args':{'task_id':2},'snapshot':'old','message':'Отменить?'})
    svc,flows,r=fixture([row]); flows.snapshot=AsyncMock(return_value=('new','Отменить?'))
    result=await flows.intercept(svc,'да','r1')
    assert result['final_status']=='failed' and row.status==FAILED
    r.execute.assert_not_awaited()


async def test_confirm_then_repeated_callback_does_not_execute_twice():
    row=fake_row(status=CONFIRMATION_REQUIRED,payload={'tool':'cancel_task_series','args':{'task_id':2},'snapshot':'old','message':'Отменить?'})
    svc,flows,r=fixture([row]); flows.snapshot=AsyncMock(return_value=('old','Отменить?')); r.execute.return_value={'task_id':2,'active':False}
    result=await flows.intercept(svc,'','r1',action=(row.id,1,'confirm'))
    assert result['final_status']=='completed' and row.status==COMPLETED
    result=await flows.intercept(svc,'','r2',action=(row.id,1,'confirm'))
    assert result['final_status']=='failed' and r.execute.await_count==1


async def test_expired_confirmation_rejected_even_if_row_loaded():
    row=fake_row(status=CONFIRMATION_REQUIRED,expires_at=now()-timedelta(seconds=1),payload={'tool':'cancel_task_series','args':{'task_id':2},'snapshot':'old','message':'Отменить?'})
    svc,flows,r=fixture([row]); flows.snapshot=AsyncMock(return_value=('old','Отменить?'))
    result=await flows.intercept(svc,'да','r1')
    assert result['final_status']=='failed' and row.status==EXPIRED
    r.execute.assert_not_awaited()


async def test_role_forbidden_even_for_forced_clarification():
    svc,flows,r=fixture(role='child')
    with pytest.raises(DomainError): await flows.prepare(svc,'create_task',{},forced='day')
    with pytest.raises(DomainError): await Registry(None,None).execute(svc,'request_clarification',{})
    r.execute.assert_not_awaited()

@pytest.mark.parametrize('case,expected', [('valid','approved'),('reject','rejected'),('expired','expired'),('version','stale'),('past','stale'),('foreign','stale')])
async def test_calendar_approval_checks_state_and_actor(monkeypatch,case,expected):
    from app.domain import services
    from app.domain.models import Event,EventChange,User
    c=SimpleNamespace(id=1,event_id=2,requester_id=3,action='move',new_time=now()+timedelta(days=2),status='pending',expected_version=1,expires_at=now()+timedelta(hours=1))
    e=SimpleNamespace(id=2,family_id=10,creator_id=4,child_id=None,calendar='family',version=1,cancelled=False,starts_at=now()+timedelta(days=1))
    requester=SimpleNamespace(id=3,family_id=10,role='child')
    if case=='expired': c.expires_at=now()-timedelta(seconds=1)
    if case=='version': e.version=2
    if case=='past': e.starts_at=now()-timedelta(seconds=1)
    if case=='foreign': requester.family_id=11
    db=AsyncMock(); db.get.side_effect=lambda model,*a,**k: {Event:e,EventChange:c,User:requester}[model]
    svc=Services(db,SimpleNamespace(id=4,role='parent',family_id=10),SimpleNamespace(id=10,timezone='UTC'))
    async def finish(s,row,status): row.status=status
    finished=AsyncMock(side_effect=finish); monkeypatch.setattr(services,'finish_event_change',finished)
    before=e.starts_at
    outcome=await svc.approve(1,case!='reject')
    assert outcome['status']==expected
    assert e.starts_at==(c.new_time if expected=='approved' else before)
    if expected=='approved': assert e.version==2
    again=await svc.approve(1,True)
    assert again['already_decided'] and again['status']==expected
    finished.assert_awaited_once()


async def test_calendar_approval_rejects_another_parent(monkeypatch):
    from app.domain import services
    from app.domain.models import Event,EventChange
    c=SimpleNamespace(id=1,event_id=2,status='pending')
    e=SimpleNamespace(family_id=10,creator_id=4)
    db=AsyncMock(); db.get.side_effect=lambda model,*a,**k: {Event:e,EventChange:c}[model]
    svc=Services(db,SimpleNamespace(id=5,role='parent',family_id=10),SimpleNamespace(id=10,timezone='UTC'))
    finished=AsyncMock(); monkeypatch.setattr(services,'finish_event_change',finished)
    with pytest.raises(DomainError): await svc.approve(1,True)
    finished.assert_not_awaited()


async def test_suspended_limit():
    rows=[fake_row(id=str(i)*32,active=False) for i in range(5)]
    svc,flows,r=fixture(rows)
    await flows.trim(svc)
    assert [x.status for x in rows]==[CLARIFICATION_REQUIRED]*3+[CANCELLED]*2

async def test_partial_timestamp_retains_already_known_time():
    svc,flows,r=fixture()
    result,args=await flows.prepare(svc,'set_reminder',{'title':'Будильник','when':'07:00'},forced='when')
    assert args is None and result['flow_status']=='clarification_required'
    assert flows.create.call_args.args[2]['parts']=={'clock':'07:00'}
    assert 'Укажите дату' in result['message']
