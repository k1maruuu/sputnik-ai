"""Notification lifecycle and report boundaries; no real Telegram or student data."""
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from app.config import Settings
from app.domain.models import (Base, Family, User, ParentChildLink, Task, TaskOccurrence,
                               Notification, TaskComment, ReminderRule, now)
from app.domain.services import Services, DomainError, enqueue, cancel_pending
from app.domain.reporting import report_dates, recurring_stats
from app.scheduler import tick, purge_notifications, valid_notification


class AsyncFacade:
    def __init__(self, db): self.db=db
    def add(self,*a): return self.db.add(*a)
    def add_all(self,*a): return self.db.add_all(*a)
    async def get(self,*a,**kw):
        row=self.db.get(*a,**kw)
        # SQLite loses time-zone information; emulate PostgreSQL UTC on read.
        for field in ('starts_at','expires_at','new_time'):
            value=getattr(row,field,None)
            if isinstance(value,datetime) and value.tzinfo is None:
                from sqlalchemy.orm.attributes import set_committed_value
                set_committed_value(row,field,value.replace(tzinfo=timezone.utc))
        return row
    async def scalar(self,*a,**kw): return self.db.scalar(*a,**kw)
    async def scalars(self,*a,**kw): return self.db.scalars(*a,**kw)
    async def execute(self,*a,**kw): return self.db.execute(*a,**kw)
    async def flush(self): self.db.flush()


@pytest.fixture
def family():
    engine=create_engine('sqlite://'); Base.metadata.create_all(engine)
    with Session(engine,expire_on_commit=False) as db:
        f=Family(id=1,city='Якутск',timezone='Asia/Yakutsk'); foreign=Family(id=2,city='Якутск',timezone='Asia/Yakutsk')
        p=User(id=11,family_id=1,role='parent',name='Synthetic'); p2=User(id=12,family_id=1,role='parent',name='Synthetic')
        c=User(id=13,family_id=1,role='child',name='Synthetic'); stranger=User(id=21,family_id=2,role='parent',name='Synthetic')
        db.add_all([f,foreign,p,p2,c,stranger,ParentChildLink(parent_id=11,child_id=13),ParentChildLink(parent_id=12,child_id=13)])
        db.commit(); s=AsyncFacade(db)
        yield db,s,Services(s,p,f),Services(s,p2,f),Services(s,c,f),Services(s,stranger,foreign)
    engine.dispose()


def test_periods_and_settings():
    d=date(2026,12,2)
    assert report_dates(d)==(date(2026,11,26),d)
    assert report_dates(d,period='day')==(d,d)
    assert report_dates(d,period='month')[0]==date(2026,11,3)
    assert report_dates(d,'2026-01-01','2026-02-01','custom')==(date(2026,1,1),date(2026,2,1))
    for a,b in [('2026-12-03','2026-12-02'),('2024-01-01','2026-01-01'),('bad','2026-01-01')]:
        with pytest.raises(DomainError): report_dates(d,a,b,'custom')
    assert Settings(_env_file=None).notification_max_attempts==5
    assert Settings(_env_file=None).notification_retention_days==90


async def test_task_notifications_and_reports_are_scoped(family):
    db,s,p,p2,c,stranger=family
    for recurrence in ('once','daily'):
        t=await p.create_task(recurrence,str(p.today),'23:59',recurrence=recurrence)
        oid=db.scalar(select(TaskOccurrence.id).where(TaskOccurrence.task_id==t['task_id']))
        await c.done(oid); await c.done(oid)
        await p.confirm(oid,'Хорошо'); await p.confirm(oid,'Не заменять')
        await p2.comment_task(oid,'Отдельный комментарий',source_message_id=oid)
        await p2.comment_task(oid,'Отдельный комментарий',source_message_id=oid)
        with pytest.raises(DomainError): await stranger.comment_task(oid,'Чужой')
        with pytest.raises(DomainError): await c.comment_task(oid,'Сам себе')
    db.flush()
    notes=db.scalars(select(Notification)).all()
    assert len(notes)==8
    for kind in ('task_done','recurring_done'):
        assert {n.recipient_id for n in notes if n.kind==kind}=={11,12}
    assert {n.recipient_id for n in notes if n.kind in ('task_confirmed','task_comment')}=={13}
    assert all(n.subject_child_id==13 for n in notes)
    report=await p.reports(period='day')
    assert len(report['tasks'])==2 and len(report['notifications'])==6
    assert report['statistics']['completion_percent']==100
    assert all(t['comment']=='Хорошо' and t['completed_at'] and t['confirmed_at'] for t in report['tasks'])
    assert all(t['comments'][0]['author']=='Другой родитель' for t in report['tasks'])
    assert all(t['comments'][0]['text']=='Отдельный комментарий' for t in report['tasks'])
    assert not (await p.reports(start='2000-01-01',end='2000-01-02'))['tasks']
    with pytest.raises(DomainError): await stranger.reports(c.u.public_id)
    with pytest.raises(DomainError): await c.reports()


async def test_cancel_retry_and_retention(family):
    db,s,p,p2,c,stranger=family
    await enqueue(s,p.u.id,'synthetic',key='test:1',kind='task_done',child_id=c.u.id)
    await enqueue(s,p.u.id,'duplicate',key='test:1')
    n=db.scalar(select(Notification)); assert n.text=='synthetic'
    n.status='failed'; n.attempts=5; n.terminal_at=now(); db.flush()
    with pytest.raises(DomainError): await p2.retry_notification(n.id)
    await p.retry_notification(n.id)
    assert n.status=='pending' and n.retry_base==n.attempts==5
    with pytest.raises(DomainError): await p.retry_notification(n.id)
    await cancel_pending(s,'test:1'); db.flush()
    assert n.status=='cancelled' and n.terminal_at
    with pytest.raises(DomainError): await p.retry_notification(n.id)
    await enqueue(s,p.u.id,'future',key='test:2')
    await enqueue(s,p.u.id,'old',key='test:3')
    old=db.scalar(select(Notification).where(Notification.dedupe_key=='test:3'))
    old.status='sent'; old.terminal_at=now()-timedelta(days=91)
    db.flush()
    @asynccontextmanager
    async def begin(): yield s
    await purge_notifications(SimpleNamespace(begin=begin),90)
    db.flush()
    assert set(db.scalars(select(Notification.dedupe_key)))=={'test:1','test:2'}


async def test_delivery_attempt_limit_and_success(monkeypatch):
    n=Notification(id=1,recipient_id=11,text='synthetic',due_at=now()-timedelta(seconds=1),
                   status='pending',attempts=0,retry_base=0)
    s=SimpleNamespace(scalar=AsyncMock(side_effect=lambda *_:n if n.status=='pending' and n.due_at<=now() else None),get=AsyncMock(return_value=n))
    @asynccontextmanager
    async def begin(): yield s
    sessions=SimpleNamespace(begin=begin)
    bot=SimpleNamespace(send_message=AsyncMock(side_effect=[RuntimeError(),RuntimeError(),None]))
    monkeypatch.setattr('app.scheduler.schedule_pending',AsyncMock())
    valid=AsyncMock(return_value=(True,None)); monkeypatch.setattr('app.scheduler.valid_notification',valid)
    await tick(sessions,bot,max_attempts=2)
    assert n.status=='pending' and n.attempts==1 and n.last_attempt_at
    n.due_at=now()-timedelta(seconds=1)
    await tick(sessions,bot,max_attempts=2)
    assert n.status=='failed' and n.attempts==2 and n.terminal_at and not n.sent_at
    n.retry_base=n.attempts; n.status='pending'; n.due_at=now()-timedelta(seconds=1)
    await tick(sessions,bot,max_attempts=2); await tick(sessions,bot,max_attempts=2)
    assert n.status=='sent' and n.sent_at and n.attempts==3 and bot.send_message.await_count==3
    n.status='pending'; n.sent_at=None; n.due_at=now()-timedelta(seconds=1); valid.return_value=(False,None)
    await tick(sessions,bot,max_attempts=2)
    assert n.status=='cancelled' and bot.send_message.await_count==3


def test_recurring_statistics():
    instant=datetime(2026,12,2,10,tzinfo=timezone.utc)
    task=SimpleNamespace(recurrence='daily')
    rows=[(SimpleNamespace(status=status,due_at=instant+timedelta(hours=hours)),task)
          for status,hours in [('done',-1),('confirmed',-2),('active',-3),('missed',-24),('skipped',-2),('active',2),('cancelled',-3)]]
    assert recurring_stats(rows,instant)==dict(completed=2,overdue=1,missed=1,skipped=1,active=1,completion_percent=50.0)


async def test_shopping_and_calendar_notifications(family,monkeypatch):
    from app.domain.models import Event, EventChange
    db,s,p,p2,c,stranger=family
    # SQLite cannot acquire the PostgreSQL advisory lock; production tests cover it.
    monkeypatch.setattr(Services,'lock_shopping',AsyncMock())
    item=await p.add_item('Synthetic milk')
    await c.change_item(item['id'],'buy'); await c.change_item(item['id'],'buy')
    notes=db.scalars(select(Notification).where(Notification.kind=='shopping_done')).all()
    assert {n.recipient_id for n in notes}=={p.u.id,p2.u.id} and len(notes)==2
    event=await p.create_event('Synthetic event',(now()+timedelta(days=2)).isoformat(),'school')
    # SQLite loses tzinfo when loading from storage; keep the aware objects for this test.
    e=db.get(Event,event['id']); e.starts_at=e.starts_at.replace(tzinfo=timezone.utc)
    changed=await c.event_change(e.id,'move',(now()+timedelta(days=3)).isoformat())
    change=db.get(EventChange,changed['pending_approval'])
    change.expires_at=change.expires_at.replace(tzinfo=timezone.utc)
    change.new_time=change.new_time.replace(tzinfo=timezone.utc)
    request=db.scalar(select(Notification).where(Notification.kind=='calendar_request'))
    assert request.recipient_id==p.u.id and request.subject_child_id==c.u.id
    with pytest.raises(DomainError): await p2.approve(change.id)
    assert (await p.approve(change.id))['status']=='approved'
    db.flush(); assert request.status=='cancelled'
    result=db.scalar(select(Notification).where(Notification.kind=='calendar_result'))
    assert result.recipient_id==c.u.id and result.subject_child_id==c.u.id
    assert 'подтвержден' in result.text


async def test_stage9_saved_child_and_explicit_override(family):
    db,s,p,p2,c,stranger=family
    other=User(id=14,family_id=1,role='child',name='Synthetic',grade=5)
    db.add_all([other,ParentChildLink(parent_id=p.u.id,child_id=other.id)]); db.flush()
    with pytest.raises(DomainError): await p.target()
    await p.select_child(other.public_id)
    db.commit(); db.expire_all()
    assert await p.target()==other.id
    assert await p.target(c.u.public_id)==c.u.id
    assert await p2.target()==c.u.id
    with pytest.raises(DomainError): await stranger.select_child(other.public_id)
    with pytest.raises(DomainError): await c.select_child(other.public_id)
    await p.select_child(None)
    with pytest.raises(DomainError): await p.target()


async def test_stage9_rework_history_version_and_notifications(family):
    db,s,p,p2,c,stranger=family
    task=await p.create_task('Synthetic',str(p.today),'23:59',recurrence='daily')
    oid=db.scalar(select(TaskOccurrence.id).where(TaskOccurrence.task_id==task['task_id']))
    await c.done(oid,attempt=0)
    with pytest.raises(DomainError): await stranger.reject_task(oid,0,'Чужое поручение')
    with pytest.raises(DomainError): await p.reject_task(oid,0,'   ')
    assert (await p.review_tasks())[0]['attempt']==0
    assert (await p.reject_task(oid,0,'Доделай'))['status']=='active'
    db.flush()
    assert db.get(TaskOccurrence,oid).attempt==1
    assert db.scalar(select(TaskComment.text)).endswith('Доделай')
    with pytest.raises(DomainError): await p2.reject_task(oid,0,'Старая кнопка')
    with pytest.raises(DomainError): await c.done(oid,attempt=0)
    with pytest.raises(DomainError): await p.confirm(oid,attempt=0)
    await c.done(oid,attempt=1); await c.done(oid,attempt=1)
    with pytest.raises(DomainError): await p.confirm(oid,attempt=0)
    await p.confirm(oid,attempt=1)
    db.flush()
    notes=db.scalars(select(Notification)).all()
    assert len([n for n in notes if n.dedupe_key.startswith(f'done:{oid}:')])==4
    assert len([n for n in notes if n.status=='cancelled'])==2
    assert len([n for n in notes if n.dedupe_key.startswith('rework:')])==1
    report=await p.reports(period='day')
    assert report['tasks'][0]['attempt']==1 and report['tasks'][0]['comments']
