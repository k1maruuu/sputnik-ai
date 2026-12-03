"""Run against an isolated PostgreSQL migrated to head (never production)."""
import os
import secrets
from datetime import timedelta

import pytest
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from app.agent.tools import Registry
from app.domain.models import User, Family, Task, TaskOccurrence, Notification, Event, ReminderRule, DiaryEntry, now
from app.domain.services import Accounts, Services, DomainError, recover_task
from app.integrations.diary import PostgresDiaryProvider
from app.scheduler import valid_notification

pytestmark=pytest.mark.skipif(not os.getenv('TEST_DATABASE_URL'),reason='requires isolated migrated PostgreSQL')


async def test_required_functions_and_isolation():
    engine=create_async_engine(os.environ['TEST_DATABASE_URL'])
    sessions=async_sessionmaker(engine,expire_on_commit=False)
    pid=secrets.randbelow(10**12)+10**12; cid=pid+10**12; other=pid+2*10**12
    registry=Registry(PostgresDiaryProvider,None)
    async def svc(s,uid):
        u=await s.get(User,uid); return Services(s,u,await s.get(Family,u.family_id))
    try:
        async with sessions.begin() as s:
            a=Accounts(s); await a.register_parent(pid,'Synthetic parent','Якутск','Asia/Yakutsk')
            await a.join(cid,'Synthetic child',await a.invite(pid,'child'),6)
            await a.register_parent(other,'Synthetic unrelated parent','Якутск','Asia/Yakutsk')
        async with sessions.begin() as s:
            p=await svc(s,pid); day=str(p.today+timedelta(days=1))
            lesson=await p.save_lesson(day,'Математика','08:30','09:15')
            hw=await p.save_homework(day,'Математика','Упражнение 1')
            await p.save_homework(day,'Математика','Упражнение 2',entry_id=hw['id'])
            ev=await p.create_event('Кружок',day+'T15:00','school',reminder_minutes=45)
            alarm=await p.remind('Будильник',(now()+timedelta(days=1)).isoformat())
            await p.edit_reminder(alarm['id'],'Новый будильник',day,'23:00','once')
            old_task=Task(family_id=p.f.id,creator_id=pid,child_id=cid,description='Регулярное',start_date=p.today-timedelta(days=5),recurrence='daily',weekdays=[],local_time='23:59',reminder_minutes=0)
            once=Task(family_id=p.f.id,creator_id=pid,child_id=cid,description='Разовое',start_date=p.today-timedelta(days=3),recurrence='once',weekdays=[],local_time='10:00',reminder_minutes=0)
            s.add_all([old_task,once]); await s.flush(); tid=old_task.id
            await recover_task(s,old_task,p.f,p.today,3); await recover_task(s,old_task,p.f,p.today,3)
            await recover_task(s,once,p.f,p.today,3)
            shop=await p.add_items(['Молоко','Хлеб']); milk=shop['items'][0]['id']
            with pytest.raises(DomainError): await p.add_item(' молоко ')
        async with sessions.begin() as s:
            child=await svc(s,cid); p=await svc(s,pid); stranger=await svc(s,other)
            schedule=await registry.execute(child,'get_calendar_events',{'day':day})
            assert [x['title'] for x in schedule]==['Математика','Кружок']
            homework=await registry.execute(child,'get_homework',{'day':day,'subject':'математика'})
            assert homework[0]['task']=='Упражнение 2'
            with pytest.raises(DomainError): await stranger.delete_diary(lesson['id'])
            with pytest.raises(DomainError): await child.delete_diary(lesson['id'])
            await child.change_item(milk,'buy'); await child.change_item(milk,'buy')
            assert await s.scalar(select(func.count()).select_from(Notification).where(Notification.dedupe_key==f'shop:{milk}:{pid}'))==1
            active=await child.tasks(); assert {x['description'] for x in active}=={'Регулярное','Разовое'}
            occurrences=(await s.scalars(select(TaskOccurrence).where(TaskOccurrence.task_id==tid))).all()
            assert all(x.status=='missed' for x in occurrences if x.day<child.today)
            oid=next(x['id'] for x in active if x['description']=='Разовое')
            await child.done(oid); await child.done(oid); await p.confirm(oid,'Хорошо')
            assert await s.scalar(select(func.count()).select_from(Notification).where(Notification.dedupe_key==f'done:{oid}:{pid}'))==1
            await p.change_recurrence(tid,'weekdays',[0,2,4]); await p.cancel_task(tid)
            # Parent's event modification needs approval when requested by the child.
            changed=await child.event_change(ev['id'],'move',day+'T16:00')
            assert changed['pending_approval']; assert len(await p.pending_event_changes())==1
            assert (await p.approve(changed['pending_approval']))['status']=='approved'
            assert not await p.pending_event_changes()
            event=await s.get(Event,ev['id']); assert event.reminder_minutes==45
            await p.event_reminder(event.id,20); await p.event_change(event.id,'cancel')
            stale=Notification(recipient_id=cid,text='stale',due_at=now(),dedupe_key=f'event:{event.id}:{int(event.starts_at.timestamp())}:{cid}:{event.version-1}')
            assert not (await valid_notification(s,stale))[0]
            alarm_rows=(await s.scalars(select(Notification).where(Notification.dedupe_key.startswith(f'rule:{alarm["id"]}:')))).all()
            assert len(alarm_rows)==2
            assert {n.status for n in alarm_rows}=={'pending','cancelled'}
            assert next(n for n in alarm_rows if n.status=='pending').text=='⏰ Новый будильник'
            await p.cancel_reminder(alarm['id']); assert not await p.reminders()
            await p.delete_diary(lesson['id']); assert not await s.get(DiaryEntry,lesson['id'])
    finally:
        await engine.dispose()
