"""Regression tests for state transitions with mocked, not live, semantic decisions."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from pydantic import ValidationError
from app.agent.dialogue import Followup, interpret
from app.agent.router import Route, classify
from app.agent.state import CLARIFICATION_REQUIRED, CONFIRMATION_REQUIRED, COMPLETED, CANCELLED
from app.config import Settings
from test_stage2 import fixture, fake_row, TODAY


def attach(flows, decision):
    flows.llm=SimpleNamespace(settings=Settings(_env_file=None),json=AsyncMock(return_value=decision))
    return flows.llm


def clock_row(**extra):
    return fake_row(payload={'tool':'create_task','args':{'description':'ДЗ по математике','day':'2026-12-02','reminder':15},'field':'clock','choices':[],'parts':{},**extra})


@pytest.mark.parametrize('text,value,expected',[
    ('часиков в шесть вечера','18:00','18:00'),
    ('ну дто 7 утра','07:00','07:00'),
    ('давай к полвосьмого вечера','19:30','19:30'),
])
async def test_colloquial_time_keeps_task_and_reminder(text,value,expected):
    row=clock_row(); svc,flows,registry=fixture([row]); llm=attach(flows,{'intent':'answer','value':value})
    result=await flows.intercept(svc,text,'r1')
    assert result['final_status']=='completed' and row.status==COMPLETED
    args=registry.execute.await_args.args[2]
    assert args['clock']==expected and args['day']=='2026-12-02' and args['reminder']==15
    assert args['description']=='ДЗ по математике' and args['child_id']=='child1'
    assert llm.json.await_count==1 and llm.json.await_args.args[1]==llm.settings.agent_model


async def test_obvious_time_does_not_spend_quota():
    row=clock_row(); svc,flows,registry=fixture([row]); llm=attach(flows,{})
    assert (await flows.intercept(svc,'к 18:00','r1'))['final_status']=='completed'
    llm.json.assert_not_awaited()
    assert registry.execute.await_args.args[2]['clock']=='18:00'


@pytest.mark.parametrize('text,field',[
    ('а завтра холодно?', 'description'),
    ('слушай, чо купить?', 'title'),
    ('а что у меня по урокам?', 'clock'),
    ('погодь, кто у меня в семье?', 'day'),
])
async def test_topic_switch_not_consumed_as_slot(text,field):
    row=clock_row(field=field); svc,flows,registry=fixture([row]); attach(flows,{'intent':'new'})
    assert await flows.intercept(svc,text,'r1')=={'route_new':True,'semantic_switch':True}
    assert not row.active and row.status==CLARIFICATION_REQUIRED
    registry.execute.assert_not_awaited()


@pytest.mark.parametrize('text,question',[
    ('в шесть или семь','В 18:00 или 19:00?'),
    ('ну наверное в шесть, не уверен','Уточните, в 06:00 или 18:00?'),
    ('да и нет','К какому времени всё-таки выполнить поручение?'),
    ('пока не знаю','Когда определитесь со сроком, напишите время.'),
    ('сегодня 18 или завтра 18','На сегодня или на завтра?'),
    ('в 18 и еще добавь молоко','Сначала создать поручение на 18:00, а затем добавить молоко?'),
])
async def test_ambiguity_never_writes(text,question):
    row=clock_row(); svc,flows,registry=fixture([row]); attach(flows,{'intent':'clarify','question':question})
    old=row.payload.copy()
    result=await flows.intercept(svc,text,'r1')
    assert question in result['message'] and result['final_status']=='waiting'
    assert row.active and row.payload=={**old,'followup_question':question}
    registry.execute.assert_not_awaited()


async def test_correction_then_answer_updates_only_explicit_slots():
    row=clock_row(); svc,flows,registry=fixture([row]); attach(flows,{'intent':'correct','changes':{'day':'послезавтра'},'value':'18:00'})
    result=await flows.intercept(svc,'ой не завтра, а послезавтра к шести вечера','r1')
    assert result['final_status']=='completed'
    assert registry.execute.await_args.args[2]['day']=='2026-12-03'
    assert registry.execute.await_args.args[2]['clock']=='18:00'


async def test_correction_without_time_does_not_lose_pending_task():
    row=clock_row(); svc,flows,registry=fixture([row]); attach(flows,{'intent':'correct','changes':{'day':'послезавтра'}})
    result=await flows.intercept(svc,'не завтра, послезавтра','r1')
    assert result['final_status']=='waiting' and row.payload['args']['day']=='2026-12-03'
    registry.execute.assert_not_awaited()
    assert (await flows.intercept(svc,'18:00','r2'))['final_status']=='completed'
    assert registry.execute.await_args.args[2]['day']=='2026-12-03'


@pytest.mark.parametrize('decision',[{'intent':'correct','changes':{'child_id':'someone'}}, {'intent':'correct','changes':{'action':'cancel'}}, {'intent':'answer','value':'25:00'}, {'intent':'answer'}, {'intent':'execute','tool':'create_task'}])
async def test_invalid_or_unauthorized_normalization_fails_closed(decision):
    row=clock_row(); svc,flows,registry=fixture([row]); attach(flows,decision)
    result=await flows.intercept(svc,'какое-то неоднозначное сообщение','r1')
    assert result['final_status']=='waiting' and row.active
    registry.execute.assert_not_awaited()


async def test_llm_cannot_turn_uncertain_confirmation_into_yes():
    row=fake_row(status=CONFIRMATION_REQUIRED,payload={'tool':'cancel_task_series','args':{'task_id':2},'snapshot':'old','message':'Отменить серию?'})
    svc,flows,registry=fixture([row]); attach(flows,{'intent':'answer','value':'да'})
    result=await flows.intercept(svc,'да, хотя нет','r1')
    assert result['final_status']=='waiting' and row.active
    registry.execute.assert_not_awaited()


@pytest.mark.parametrize('intent,expected',[('pause',CLARIFICATION_REQUIRED),('cancel',CANCELLED)])
async def test_natural_dialog_controls(intent,expected):
    row=clock_row(); svc,flows,registry=fixture([row]); attach(flows,{'intent':intent})
    result=await flows.intercept(svc,'пока оставим это дело' if intent=='pause' else 'забудь, я передумал','r1')
    assert result['final_status']=='completed' and row.status==expected and not row.active
    registry.execute.assert_not_awaited()


async def test_invalid_model_response_preserves_pending_state():
    from app.integrations.llm import LLMError
    row=clock_row(); svc,flows,registry=fixture([row]); llm=attach(flows,{})
    llm.json.side_effect=LLMError('timeout')
    result=await flows.intercept(svc,'вечерком','r1')
    assert result['final_status']=='waiting' and row.active
    registry.execute.assert_not_awaited()


async def test_router_ambiguity_can_ask_without_tool_scope():
    llm=SimpleNamespace(settings=Settings(_env_file=None),json=AsyncMock(return_value={'groups':[],'complexity':'simple','needs_tools':False,'question':'Напомнить вам или Васе?'}))
    route=await classify(llm,[{'role':'user','content':'напомни сделать дз Васи'}],'parent')
    assert route.question=='Напомнить вам или Васе?' and not route.needs_tools and not route.goals


@pytest.mark.parametrize('kwargs',[{'groups':['family'],'needs_tools':True,'goals':['create_task'],'question':'Кому?'}, {'groups':[],'needs_tools':False,'question':'Кому?','reply':'Готово'}])
def test_ambiguous_route_cannot_also_execute(kwargs):
    with pytest.raises(ValidationError): Route(complexity='simple',**kwargs)


async def test_semantic_classifier_does_not_receive_identity_ids():
    llm=SimpleNamespace(settings=Settings(_env_file=None),json=AsyncMock(return_value={'intent':'answer','value':'1'}))
    await interpret(llm,{'tool':'create_task','args':{'child_id':'private-public-id','description':'Тест'},'field':'child_id','choices':[{'value':'secret-choice-id','label':'Маша'}]},CLARIFICATION_REQUIRED,'Маша',TODAY)
    content=llm.json.await_args.args[0][-1]['content']
    assert 'private-public-id' not in content and 'secret-choice-id' not in content and 'Маша' in content


async def test_relative_answer_to_previous_clarification_has_context():
    row=clock_row(); svc,flows,registry=fixture([row]); llm=attach(flows,{'intent':'clarify','question':'В 18:00 или 19:00?'})
    await flows.intercept(svc,'в шесть или семь вечера','r1')
    llm.json.return_value={'intent':'answer','value':'19:00'}
    assert (await flows.intercept(svc,'второе','r2'))['final_status']=='completed'
    assert 'В 18:00 или 19:00?' in llm.json.await_args.args[0][-1]['content']
    assert registry.execute.await_args.args[2]['clock']=='19:00'


async def test_confirmation_repeats_canonical_snapshot_not_model_question():
    row=fake_row(status=CONFIRMATION_REQUIRED,payload={'tool':'cancel_task_series','args':{'task_id':2},'snapshot':'old','message':'Отменить серию «Зарядка»?'})
    svc,flows,registry=fixture([row]); attach(flows,{'intent':'clarify','question':'Отменить какую-нибудь другую серию?'})
    result=await flows.intercept(svc,'может быть','r1')
    assert 'Отменить серию «Зарядка»?' in result['message'] and 'другую серию' not in result['message']
    registry.execute.assert_not_awaited()


async def test_two_matching_objects_require_explicit_choice_even_if_model_would_guess():
    row=fake_row(payload={'tool':'create_task','args':{'description':'ДЗ','day':'2026-12-02','clock':'18:00'},'field':'child_id','choices':[{'value':'child1','label':'Вася (1)'},{'value':'child2','label':'Вася (2)'}],'parts':{}})
    svc,flows,registry=fixture([row]); llm=attach(flows,{'intent':'answer','value':'1'})
    result=await flows.intercept(svc,'Вася','r1')
    assert 'несколько вариантов' in result['message'] and row.active
    llm.json.assert_not_awaited()
    registry.execute.assert_not_awaited()
