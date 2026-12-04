"""Invitation delivery and authorization regression tests."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import hashlib
import pytest
from app.agent.state import CLARIFICATION_REQUIRED, CONFIRMATION_REQUIRED, COMPLETED, destructive
from app.agent.tools import Registry, TOOLS, available_tools
from app.agent.receipts import render
from app.domain.services import Accounts, Services, DomainError
from app.domain.models import now, Invite
from app.security import redact_data, redact_text
from app.config import Settings
from test_stage2 import fixture, fake_row, TODAY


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
    svc=Services(AsyncMock(),SimpleNamespace(id=1,role='child',family_id=2),SimpleNamespace(id=2))
    with pytest.raises(DomainError): await Registry(None,None).execute(svc,'create_invitation',{'invite_role':'child'})


async def test_revoke_invitation_snapshot_and_role_confirmation():
    svc,flows,registry=fixture(); svc.get_invitations=AsyncMock(return_value=[{'id':'a'*16,'role':'child','expires_at':'04.12 10:00'}])
    first,validated=await flows.prepare(svc,'revoke_invitation',{'invitation_id':'a'*16})
    assert validated is None and first['flow_status']=='confirmation_required'
    registry.execute.assert_not_awaited()
