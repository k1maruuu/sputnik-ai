"""Legacy saved slots remain safe; new free-form requests use the single agent."""
import pytest
from app.agent.state import CLARIFICATION_REQUIRED, CONFIRMATION_REQUIRED, COMPLETED, CANCELLED
from test_stage2 import fixture, fake_row


def clock_row(**extra):
    return fake_row(payload={'tool':'create_task','args':{'description':'ДЗ по математике','day':'2026-12-02','reminder':15},'field':'clock','choices':[],'parts':{},**extra})


async def test_obvious_time_keeps_existing_details():
    row=clock_row(); svc,flows,registry=fixture([row])
    assert (await flows.intercept(svc,'к 18:00','r1'))['final_status']=='completed'
    args=registry.execute.await_args.args[2]
    assert args['clock']=='18:00' and args['reminder']==15 and args['description']=='ДЗ по математике'


@pytest.mark.parametrize('text',['в шесть или семь','да и нет','25:00','вечерком'])
async def test_ambiguous_time_never_writes(text):
    row=clock_row(); svc,flows,registry=fixture([row])
    result=await flows.intercept(svc,text,'r1')
    assert result['final_status']=='waiting' and row.active
    registry.execute.assert_not_awaited()


@pytest.mark.parametrize('text',['а завтра холодно?', 'покажи покупки'])
async def test_legacy_topic_switch_does_not_consume_slot(text):
    row=clock_row(); svc,flows,registry=fixture([row])
    # The explicitly supported legacy command syntax is the safe escape hatch.
    result=await flows.intercept(svc,'/new '+text,'r1')
    assert result is None and not row.active
    registry.execute.assert_not_awaited()


@pytest.mark.parametrize('text',['да, хотя нет','да, добавь молоко','может быть'])
async def test_confirmation_requires_literal_consent(text):
    row=fake_row(status=CONFIRMATION_REQUIRED,payload={'tool':'cancel_task_series','args':{'task_id':2},'snapshot':'old','message':'Отменить серию «Зарядка»?'})
    svc,flows,registry=fixture([row]); result=await flows.intercept(svc,text,'r1')
    assert result['final_status']=='waiting' and 'Зарядка' in result['message']
    registry.execute.assert_not_awaited()


@pytest.mark.parametrize('command,status',[('/pause',CLARIFICATION_REQUIRED),('/cancel',CANCELLED)])
async def test_legacy_controls_keep_or_cancel_saved_row(command,status):
    row=clock_row(); svc,flows,registry=fixture([row]); result=await flows.intercept(svc,command,'r1')
    assert result['final_status']=='completed' and not row.active and row.status==status
    registry.execute.assert_not_awaited()


async def test_two_matching_objects_require_explicit_choice():
    row=fake_row(payload={'tool':'create_task','args':{'description':'ДЗ','day':'2026-12-02','clock':'18:00'},'field':'child_id','choices':[{'value':'child1','label':'Вася (1)'},{'value':'child2','label':'Вася (2)'}],'parts':{}})
    svc,flows,registry=fixture([row]); result=await flows.intercept(svc,'Вася','r1')
    assert result['final_status']=='waiting' and row.active
    registry.execute.assert_not_awaited()
