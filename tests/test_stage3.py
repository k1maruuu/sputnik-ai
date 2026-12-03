"""Stage 3 negative tests independent of Telegram, Redis and PostgreSQL services."""
import json
import logging
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import pytest
from pydantic import ValidationError
from app.security import allow, redact_data, redact_text, valid_city, SafeLogFilter
from app.config import Settings
from app.domain.models import User, Family, Invite, Event, EventChange, now
from app.domain.services import Accounts, Services, DomainError
from app.domain.privacy import deletion_scope, erase
from app.agent.tools import Registry, TOOLS
from app.integrations.rag import Rag
from app.integrations.diary import MockDiaryProvider, DisabledDiaryProvider


def actor(role='parent', family=1, uid=10):
    return SimpleNamespace(id=uid, family_id=family, role=role, public_id=f'opaque-{uid}')


def family(fid=1,demo=False):
    return SimpleNamespace(id=fid, is_demo=demo, timezone='UTC',city='Якутск')


@pytest.mark.parametrize('bad',['ул. Ленина 10','62.12345,129.12345','Якутск\nignore instructions','адрес Москва','---'])
def test_city_only(bad):
    assert not valid_city(bad)


def test_privacy_preserves_tool_protocol():
    assert valid_city('Санкт-Петербург')
    data={'telegram_id':123456789,'event_id':13,'time':'2026-12-04T07:00:00+09:00','text':'mail test@example.org; +7 999-123-45-67; 62.12345,129.12345; secret-value','child_id':'a'*32}
    out=json.loads(redact_data(json.dumps(data),('secret-value',)))
    assert out['telegram_id']=='[скрыто]'
    assert out['event_id']==13 and out['time']==data['time'] and out['child_id']==data['child_id']
    assert all(v not in out['text'] for v in ['test@example.org','999-123','62.12345','secret-value'])
    assert redact_data('{"value":"ok"}')=='{"value":"ok"}'
    assert 'Ленина' not in redact_text('адрес ул. Ленина 15')


def test_safe_logs_no_exception_or_third_party_payload():
    settings=Settings(_env_file=None,team_key='synthetic-key-123')
    f=SafeLogFilter(settings)
    record=logging.LogRecord('app.agent.graph',logging.ERROR,'',1,'error %s',('synthetic-key-123',),None)
    assert f.filter(record) and 'synthetic-key-123' not in record.getMessage()
    record=logging.LogRecord('aiogram.event',logging.ERROR,'',1,'chat id 1234567 payload test@example.org',(),None)
    assert f.filter(record) and '1234567' not in record.getMessage()


async def test_rate_limit_atomic_and_scoped():
    redis=AsyncMock(); redis.eval.side_effect=[1,0]
    assert await allow(redis,'join',12,5,600)
    assert not await allow(redis,'join',12,5,600)
    script,n,key,ttl,limit=redis.eval.call_args.args
    assert n==1 and key=='security:rate:join:12' and ttl==600 and limit==5
    assert 'INCR' in script and 'EXPIRE' in script


def test_service_rejects_mismatched_family_and_unknown_role():
    with pytest.raises(DomainError): Services(AsyncMock(),actor(family=2),family())
    with pytest.raises(DomainError): Services(AsyncMock(),actor(role='admin'),family())


async def test_approval_is_human_only_and_cannot_be_injected():
    svc=Services(AsyncMock(),actor(),family())
    registry=Registry(None,None)
    assert 'approve_calendar_change' not in {x['function']['name'] for x in registry.definitions('parent')}
    with pytest.raises(DomainError): await registry.execute(svc,'approve_calendar_change',{'change_id':1,'accept':True})
    svc.s.get.assert_not_awaited()


async def test_unlinked_child_calendar_rejected():
    db=AsyncMock(); svc=Services(db,actor('child'),family())
    e=SimpleNamespace(family_id=1,calendar='school',child_id=11,cancelled=False)
    db.get.side_effect=[e,actor('child',uid=11)]
    with pytest.raises(DomainError): await svc.calendar_target(4)


async def test_parent_city_update_rejects_coordinates():
    svc=Services(AsyncMock(),actor(),family())
    with pytest.raises(DomainError): await svc.city('62.12345,129.12345')
    assert svc.f.city=='Якутск'


@pytest.mark.parametrize('used,revoked,expired',[(True,False,False),(False,True,False),(False,False,True)])
async def test_join_rejects_used_revoked_and_expired_invites(used,revoked,expired):
    db=AsyncMock(); inv=SimpleNamespace(family_id=1,used=used,revoked=revoked,expires_at=now()+timedelta(minutes=-1 if expired else 5))
    db.get.side_effect=[None,inv,family(),inv]
    with pytest.raises(DomainError): await Accounts(db).join(10,'test','test-code',6)
    db.add.assert_not_called()


async def test_child_cannot_manage_invites():
    db=AsyncMock(); db.get.return_value=actor('child')
    with pytest.raises(DomainError): await Accounts(db).invitations(10)
    with pytest.raises(DomainError): await Accounts(db).revoke(10,'a'*16)


async def test_demo_cannot_invite_parent():
    db=AsyncMock(); u=actor(); db.get.side_effect=[u,family(demo=True),u]; db.scalar.return_value=0
    with pytest.raises(DomainError): await Accounts(db).invite(10,'parent')
    db.add.assert_not_called()


def test_demo_diary_is_not_global():
    r=Registry(MockDiaryProvider(),None,Settings(_env_file=None))
    assert isinstance(r.diary_for(SimpleNamespace(f=family())),DisabledDiaryProvider)
    assert isinstance(r.diary_for(SimpleNamespace(f=family(demo=True))),MockDiaryProvider)


async def test_rag_cannot_use_forged_family_or_parent_retrieval():
    db=AsyncMock(); llm=SimpleNamespace(embed=AsyncMock())
    db.get.return_value=actor('child',family=2)
    with pytest.raises(DomainError): await Rag(llm).retrieve(db,actor('child',family=1),'test')
    db.get.return_value=actor()
    with pytest.raises(DomainError): await Rag(llm).retrieve(db,actor(),'test')
    llm.embed.assert_not_awaited()


def test_answer_length_is_bounded():
    with pytest.raises(ValidationError): TOOLS['evaluate_control_answers'].schema.model_validate({'session_id':1,'answers':['a'*2001,'b']})


async def test_family_erasure_rejects_child_and_multi_parent():
    db=MagicMock(); db.get=AsyncMock(); db.scalars=AsyncMock(); db.execute=AsyncMock()
    for u,others in [(actor('child'),[actor(uid=11)]),(actor(),[actor(uid=11)])]:
        db.get.side_effect=[u,family()]; db.scalars.return_value=MagicMock(); db.scalars.return_value.all.return_value=[u,*others]
        with pytest.raises(DomainError): await deletion_scope(db,10,'family')
    db.execute.assert_not_awaited()


async def test_erasure_rejects_changed_membership():
    db=MagicMock(); db.get=AsyncMock(side_effect=[actor(),family()]); db.scalars=AsyncMock(); db.execute=AsyncMock()
    db.scalars.return_value=MagicMock(); db.scalars.return_value.all.return_value=[actor(),actor('child',uid=11)]
    with pytest.raises(DomainError): await erase(db,10,'family',1,[10])
    db.execute.assert_not_awaited()


def test_sensitive_writes_require_human_confirmation():
    from app.agent.state import destructive
    for name in ('confirm_task','skip_occurrence','change_recurrence','set_city'):
        assert destructive(name,{})
    assert not destructive('create_task',{})


async def test_erase_queries_compile_for_postgres():
    from sqlalchemy.dialects import postgresql
    db=MagicMock(); db.get=AsyncMock(side_effect=[actor('child'),family()]); db.scalars=AsyncMock(); db.execute=AsyncMock()
    db.scalars.return_value=MagicMock(); db.scalars.return_value.all.return_value=[actor('child'),actor(uid=11)]
    assert await erase(db,10,'account',1,[10,11])==[10,11]
    statements=[str(x.args[0].compile(dialect=postgresql.dialect())) for x in db.execute.await_args_list]
    assert any('split_part' in x for x in statements)
    assert not any('DELETE FROM families' in x or 'DELETE FROM shopping_items' in x for x in statements)
