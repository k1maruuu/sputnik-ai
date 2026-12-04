"""Transfer policy tests; PostgreSQL integration is tested separately."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import pytest
from app.agent.tools import available_tools, TOOLS
from app.agent.state import destructive
from app.agent.router import goal_scope
from app.agent.clarification import missing_slot
from app.domain import services
from app.domain.services import Services, DomainError
from app.domain.models import Task, User, Event, DiaryEntry


def test_transfer_is_parent_only_and_requires_confirmation():
    for tool,field in [('reassign_task','task_id'),('reassign_calendar_event','event_id'),('reassign_diary_entry','entry_id')]:
        assert tool not in {x.name for x in available_tools('child')}
        assert tool in {x.name for x in available_tools('parent')}
        assert destructive(tool,{field:1,'child_id':'public'})
        assert missing_slot(tool,{field:1})=='child_id'
        assert 'get_children' in goal_scope([tool])


def fixture(recurrence='once',status='active',attempt=0):
    db=MagicMock(); db.flush=AsyncMock(); db.scalar=AsyncMock(return_value=None)
    u=SimpleNamespace(id=1,family_id=10,role='parent'); f=SimpleNamespace(id=10,timezone='UTC')
    svc=Services(db,u,f); day=svc.today+timedelta(days=1)
    t=Task(id=42,creator_id=1,family_id=10,child_id=2,description='Математика',start_date=day,
        recurrence=recurrence,weekdays=[],local_time='18:00',reminder_minutes=15,active=True)
    o=SimpleNamespace(id=99,day=day,status=status,attempt=attempt,due_at=datetime.combine(day,datetime.min.time(),timezone.utc)+timedelta(hours=18))
    source=SimpleNamespace(id=2,name='Вася'); dest=SimpleNamespace(id=3,name='Маша')
    db.get=AsyncMock(side_effect=lambda model,key,**kw: t if model is Task else source if key==2 else dest)
    db.scalars=AsyncMock(return_value=SimpleNamespace(all=lambda:[o]))
    svc.target=AsyncMock(return_value=3); svc.linked_child=AsyncMock(return_value=2)
    async def flush():
        if db.add.called: db.add.call_args.args[0].id=43
    db.flush.side_effect=flush
    return svc,t,o,db


async def test_once_reassign_clones_and_cancels_old_reminder(monkeypatch):
    svc,t,o,db=fixture()
    cancel=AsyncMock(); materialize=AsyncMock(); recover=AsyncMock(); notify=AsyncMock()
    monkeypatch.setattr(services,'cancel_pending',cancel); monkeypatch.setattr(services,'materialize',materialize)
    monkeypatch.setattr(services,'recover_task',recover); monkeypatch.setattr(services,'enqueue',notify)
    result=await svc.reassign_task(42,'masha')
    new=db.add.call_args.args[0]
    assert t.child_id==2 and t.active is False and o.status=='cancelled'
    assert new.child_id==3 and new.description==t.description and new.reminder_minutes==15
    assert new.start_date==t.start_date and new.local_time==t.local_time and result['task_id']==43
    cancel.assert_awaited_once_with(db,'task:99'); assert notify.await_count==2
    materialize.assert_awaited_once(); recover.assert_awaited_once()


@pytest.mark.parametrize('status,attempt',[('done',0),('confirmed',0),('skipped',0),('active',1)])
async def test_never_transfer_finished_or_rework_once(status,attempt):
    svc,t,o,db=fixture(status=status,attempt=attempt)
    with pytest.raises(DomainError): await svc.reassign_task(42,'masha')
    assert t.active and o.status==status; db.add.assert_not_called()


async def test_recurring_transfer_keeps_original_completed_history(monkeypatch):
    svc,t,o,db=fixture('daily'); t.start_date=svc.today-timedelta(days=2)
    history=SimpleNamespace(id=98,day=svc.today-timedelta(days=1),status='confirmed',attempt=0,due_at=o.due_at-timedelta(days=2))
    today=SimpleNamespace(id=97,day=svc.today,status='confirmed',attempt=0,due_at=o.due_at-timedelta(days=1))
    db.scalars.return_value=SimpleNamespace(all=lambda:[history,today,o])
    for name in ('cancel_pending','materialize','recover_task','enqueue'): monkeypatch.setattr(services,name,AsyncMock())
    result=await svc.reassign_task(42,'masha')
    new=db.add.call_args.args[0]
    assert history.status==today.status=='confirmed' and t.child_id==2
    assert o.status=='cancelled' and new.child_id==3 and new.recurrence=='daily'
    assert result['effective_from']==str(svc.today+timedelta(days=1))


@pytest.mark.parametrize('scenario',['foreign','same','child','unlinked'])
async def test_unauthorized_transfer_no_mutation(scenario):
    svc,t,o,db=fixture()
    if scenario=='foreign': t.family_id=999
    elif scenario=='same': svc.target.return_value=2
    elif scenario=='child': svc.u.role='child'
    else: svc.linked_child.side_effect=DomainError('Нет доступа.','forbidden')
    with pytest.raises(DomainError): await svc.reassign_task(42,'masha')
    assert t.active and o.status=='active'; db.add.assert_not_called()


async def test_future_diary_transfer_does_not_rewrite_past():
    svc,t,o,db=fixture(); entry=SimpleNamespace(id=7,child_id=2,kind='homework',day=svc.today+timedelta(days=1),subject='Математика',clock=None,end_clock=None,content='Дроби')
    svc.diary_target=AsyncMock(return_value=entry)
    result=await svc.reassign_diary(7,'masha'); assert entry.child_id==3 and result['to_child']=='Маша'
    entry.child_id=2; entry.day=svc.today
    with pytest.raises(DomainError): await svc.reassign_diary(7,'masha')
    assert entry.child_id==2


async def test_event_transfer_requires_creator_and_no_pending_approval(monkeypatch):
    svc,t,o,db=fixture(); e=SimpleNamespace(id=8,calendar='school',child_id=2,creator_id=1,starts_at=o.due_at,version=2,title='Кружок',reminder_minutes=30)
    svc.calendar_target=AsyncMock(return_value=e)
    monkeypatch.setattr(services,'cancel_pending',AsyncMock()); monkeypatch.setattr(services,'enqueue',AsyncMock())
    await svc.reassign_event(8,'masha'); assert e.child_id==3 and e.version==3
    services.cancel_pending.assert_awaited_once_with(db,'event:8:',prefix=True)
    e.child_id=2; e.creator_id=4
    with pytest.raises(DomainError): await svc.reassign_event(8,'masha')
    e.creator_id=1; db.scalar.return_value=5
    with pytest.raises(DomainError): await svc.reassign_event(8,'masha')
    assert e.child_id==2 and e.version==3
