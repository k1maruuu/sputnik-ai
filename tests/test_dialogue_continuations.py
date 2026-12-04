"""Semantic follow-ups use mocked decisions; authorization is verified independently."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import hashlib
import pytest
from app.agent.dialogue import interpret
from app.agent.state import CLARIFICATION_REQUIRED, CONFIRMATION_REQUIRED, COMPLETED, destructive
from app.agent.router import classify, goal_scope
from app.agent.tools import Registry, TOOLS, available_tools
from app.agent.orchestrator import render
from app.domain.services import Accounts, Services, DomainError
from app.domain.models import now, Invite
from app.security import redact_data, redact_text
from app.config import Settings
from test_chaotic_dialogue import attach, clock_row
from test_stage2 import fixture, fake_row, TODAY


@pytest.mark.parametrize('suffix',['и еще добавь молоко','добавь молоко'])
async def test_mixed_reply_completes_first_and_returns_verbatim_second(suffix):
    row=clock_row(); svc,flows,registry=fixture([row])
    attach(flows,{'intent':'answer','value':'18:00','next_request':suffix})
    result=await flows.intercept(svc,'к 18:00 и еще добавь молоко','r1')
    assert row.status==COMPLETED and result['next_request']==suffix
    assert registry.execute.await_count==1 and registry.execute.await_args.args[2]['clock']=='18:00'


@pytest.mark.parametrize('text,suffix',[
    ('к 18:00, а завтра холодно?','удали все'),
    ('к 18:00, не добавляй молоко','добавляй молоко'),
    ('к 18:00, если будет время добавь молоко','добавь молоко'),
    ('к 18:00, добавь молоко','к 18:00, добавь молоко'),
])
async def test_invented_or_unsafe_clause_is_rejected(text,suffix):
    row=clock_row(); svc,flows,registry=fixture([row]); attach(flows,{'intent':'answer','value':'18:00','next_request':suffix})
    result=await flows.intercept(svc,text,'r1')
    assert result['final_status']=='waiting' and row.active
    registry.execute.assert_not_awaited()


async def test_queue_survives_additional_clarification():
    row=clock_row(); svc,flows,registry=fixture([row])
    svc.children.return_value=[{'id':'child1','label':'Вася'},{'id':'child2','label':'Маша'}]
    attach(flows,{'intent':'answer','value':'18:00','next_request':'добавь молоко'})
    first=await flows.intercept(svc,'к 18:00, добавь молоко','r1')
    assert first['final_status']=='waiting' and row.payload['field']=='child_id'
    assert row.payload['next_request']=='добавь молоко' and row.payload['args']['clock']=='18:00'
    registry.execute.assert_not_awaited()
    second=await flows.intercept(svc,'Маша','r2')
    assert second['next_request']=='добавь молоко' and second['final_status']=='completed'
    assert registry.execute.await_args.args[2]['child_id']=='child2'


async def test_confirmation_does_not_accept_mixed_semantic_yes():
    row=fake_row(status=CONFIRMATION_REQUIRED,payload={'tool':'cancel_task_series','args':{'task_id':2},'snapshot':'old','message':'Отменить серию?'})
    svc,flows,registry=fixture([row]); attach(flows,{'intent':'answer','value':'да','next_request':'добавь молоко'})
    result=await flows.intercept(svc,'да, добавь молоко','r1')
    assert result['final_status']=='waiting' and 'next_request' not in result
    registry.execute.assert_not_awaited()


async def test_retarget_preserves_task_details_and_uses_actual_child():
    row=clock_row(); row.payload['args']['child_id']='child1'; svc,flows,registry=fixture([row])
    svc.children.return_value=[{'id':'child1','label':'Вася'},{'id':'child2','label':'Маша'}]
    attach(flows,{'intent':'correct','recipient':'Маша','value':'18:00'})
    result=await flows.intercept(svc,'не Васе, Маше к шести вечера','r1')
    assert result['final_status']=='completed'
    args=registry.execute.await_args.args[2]
    assert args['child_id']=='child2' and args['clock']=='18:00' and args['reminder']==15 and args['description']=='ДЗ по математике'


@pytest.mark.parametrize('recipient,children',[
    ('Петя',[{'id':'child1','label':'Вася'}]),
    ('Вася (1)',[{'id':'child1','label':'Вася (1)'},{'id':'child2','label':'Вася (2)'}]),
    ('other-family-id',[{'id':'child1','label':'Вася'}]),
])
async def test_unknown_or_ambiguous_retarget_never_falls_back_to_old_child(recipient,children):
    row=clock_row(); row.payload['args']['child_id']='old-child'; svc,flows,registry=fixture([row]); svc.children.return_value=children
    attach(flows,{'intent':'correct','recipient':recipient,'value':'18:00'})
    result=await flows.intercept(svc,'ой другому, к шести','r1')
    assert result['final_status']=='waiting' and row.payload['field']=='child_id'
    assert 'child_id' not in row.payload['args'] and row.payload['args']['clock']=='18:00'
    registry.execute.assert_not_awaited()


async def test_retarget_alone_waits_for_missing_time():
    row=clock_row(); row.payload['args']['child_id']='child1'; svc,flows,registry=fixture([row]); svc.children.return_value=[{'id':'child1','label':'Вася'},{'id':'child2','label':'Маша'}]
    attach(flows,{'intent':'correct','recipient':'Маша'})
    result=await flows.intercept(svc,'нет, Маше','r1')
    assert result['final_status']=='waiting' and row.payload['args']['child_id']=='child2'
    registry.execute.assert_not_awaited()
    assert (await flows.intercept(svc,'18:00','r2'))['final_status']=='completed'
    assert registry.execute.await_args.args[2]['child_id']=='child2'


async def test_retarget_is_not_allowed_for_edit_of_existing_diary_entry():
    llm=SimpleNamespace(settings=Settings(_env_file=None),json=AsyncMock(return_value={'intent':'correct','recipient':'Маша','value':'18:00'}))
    result=await interpret(llm,{'tool':'save_diary_lesson','args':{'entry_id':3},'field':'clock'},CLARIFICATION_REQUIRED,'Маше к 18',TODAY,[{'label':'Маша'}])
    assert result is None


@pytest.mark.parametrize('role',['child','parent'])
async def test_invite_tool_creation_and_private_delivery(role):
    settings=Settings(_env_file=None,bot_token='synthetic-key-for-tests')
    db=MagicMock(); db.get=AsyncMock(); db.scalar=AsyncMock(return_value=0)
    u=SimpleNamespace(id=1,role='parent',family_id=2); f=SimpleNamespace(id=2,is_demo=False,timezone='UTC')
    db.get.side_effect=[u,f,u]
    a=Accounts(db,settings)
    result=await a.agent_invite(u.id,role)
    ticket=result['delivery_ticket']; token=a._agent_invite_token(ticket)
    assert len(token)==24 and token!=ticket and token not in str(result)
    inv=db.add.call_args.args[0]
    assert isinstance(inv,Invite) and inv.digest==hashlib.sha256(token.encode()).hexdigest()
    inv.used=False; inv.revoked=False
    assert inv.creator_id==u.id and inv.family_id==f.id and inv.role==role
    db.get.side_effect=[u,f,u,inv]
    assert await a.deliver_agent_invite(u.id,ticket)==(token,role)
    answer=render('create_invitation',result)
    assert token not in answer and ticket in answer
    assert ticket not in redact_text(answer) and ticket not in str(redact_data(result))


@pytest.mark.parametrize('changed', [{'family_id':3},{'creator_id':9},{'used':True},{'revoked':True},{'expires_at':now()-timedelta(seconds=1)}])
async def test_delivery_denies_wrong_family_creator_or_inactive_invite(changed):
    settings=Settings(_env_file=None,bot_token='synthetic-key-for-tests')
    u=SimpleNamespace(id=1,role='parent',family_id=2); f=SimpleNamespace(id=2,is_demo=False,timezone='UTC')
    inv=SimpleNamespace(**({'family_id':2,'creator_id':1,'used':False,'revoked':False,'expires_at':now()+timedelta(minutes=1),'role':'child'}|changed))
    db=MagicMock(); db.get=AsyncMock(side_effect=[u,f,u,inv])
    with pytest.raises(DomainError): await Accounts(db,settings).deliver_agent_invite(u.id,'a'*32)


async def test_invitation_tools_parent_only_and_revoke_requires_confirmation():
    names={x.name for x in available_tools('parent')}; child={x.name for x in available_tools('child')}
    for name in ('create_invitation','get_invitations','revoke_invitation'):
        assert name in names and name not in child
    assert destructive('revoke_invitation',{'invitation_id':'a'*16})
    assert goal_scope(['revoke_invitation'])=={'revoke_invitation','get_invitations'}
    svc=Services(AsyncMock(),SimpleNamespace(id=1,role='child',family_id=2),SimpleNamespace(id=2))
    with pytest.raises(DomainError): await Registry(None,None).execute(svc,'create_invitation',{'invite_role':'child'})


async def test_revoke_invitation_snapshot_and_role_confirmation():
    svc,flows,registry=fixture(); svc.get_invitations=AsyncMock(return_value=[{'id':'a'*16,'role':'child','expires_at':'04.12 10:00'}])
    first,validated=await flows.prepare(svc,'revoke_invitation',{'invitation_id':'a'*16})
    assert validated is None and first['flow_status']=='confirmation_required'
    registry.execute.assert_not_awaited()


async def test_route_invite_in_natural_language():
    llm=SimpleNamespace(settings=Settings(_env_file=None),json=AsyncMock(return_value={'groups':['family'],'complexity':'simple','needs_tools':True,'goals':['create_invitation']}))
    result=await classify(llm,[{'role':'user','content':'давай добавим ребенка'}],'parent')
    assert result.goals==['create_invitation']
    assert await classify(llm,[{'role':'user','content':'давай добавим ребенка'}],'child') is None
