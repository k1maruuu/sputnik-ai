"""Opt-in transaction tests; use only the disposable migrated test database."""
import os
import secrets
from datetime import timedelta
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from app.agent.plans import Plans, context_data, DONE
from app.agent.operations import Journal, stable_id
from app.config import Settings
from app.domain.models import User, Family, Task, TaskOccurrence, Notification, Event, DiaryEntry
from app.domain.services import Accounts, Services, DomainError

pytestmark=pytest.mark.skipif(not os.getenv('TEST_DATABASE_URL'),reason='requires isolated migrated PostgreSQL')


async def test_durable_plan_and_transfer_transaction():
    engine=create_async_engine(os.environ['TEST_DATABASE_URL']); sessions=async_sessionmaker(engine,expire_on_commit=False)
    pid=secrets.randbelow(10**12)+10**12; cid=pid+10**12; other=pid+2*10**12
    settings=Settings(_env_file=None); journal=Journal(sessions)
    try:
        async with sessions.begin() as s:
            a=Accounts(s); await a.register_parent(pid,'Parent','Якутск','Asia/Yakutsk')
            await a.join(cid,'Вася',await a.invite(pid,'child'),6)
            await a.join(other,'Маша',await a.invite(pid,'child'),6)
            u=await s.get(User,pid); f=await s.get(Family,u.family_id)
            child=await s.get(User,cid); target=await s.get(User,other)
            svc=Services(s,u,f); day=str(svc.today+timedelta(days=1))
            old=await svc.create_task('ДЗ',day,'18:00',child.public_id,reminder=15)
            event=await svc.create_event('Кружок',day+'T15:00','school',child.public_id,30)
            entry=await svc.save_homework(day,'Математика','Дроби',child.public_id)
        async with sessions.begin() as s:
            svc=Services(s,await s.get(User,pid),f)
            moved=await svc.reassign_task(old['task_id'],target.public_id)
            await svc.reassign_event(event['id'],target.public_id)
            await svc.reassign_diary(entry['id'],target.public_id)
        async with sessions.begin() as s:
            original=await s.get(Task,old['task_id']); new=await s.get(Task,moved['task_id'])
            assert original.child_id==cid and not original.active and new.child_id==other and new.active
            old_occ=await s.scalar(select(TaskOccurrence).where(TaskOccurrence.task_id==original.id))
            new_occ=await s.scalar(select(TaskOccurrence).where(TaskOccurrence.task_id==new.id))
            assert old_occ.status=='cancelled' and new_occ.status=='active'
            old_note=await s.scalar(select(Notification).where(Notification.dedupe_key==f'task:{old_occ.id}'))
            new_note=await s.scalar(select(Notification).where(Notification.dedupe_key==f'task:{new_occ.id}'))
            assert old_note.status=='cancelled' and new_note.recipient_id==other and new_note.status=='pending'
            assert (await s.get(Event,event['id'])).child_id==other and (await s.get(DiaryEntry,entry['id'])).child_id==other
            with pytest.raises(DomainError): await Services(s,await s.get(User,cid),f).reassign_task(new.id,child.public_id)
        plans=Plans(sessions,journal,settings); rid=stable_id('integration',pid)
        row=await plans.create(u,f,rid,[{'request':'добавь молоко','goals':['add_to_shopping_list']},
            {'request':'покажи покупки','goals':['get_shopping_list'],'depends_on':[1]}])
        calls=[]
        async def execute(text,step_rid,goals,dependencies):
            calls.append(text)
            async with sessions.begin() as s:
                svc=Services(s,await s.get(User,pid),f)
                if goals==['add_to_shopping_list']:
                    result=await journal.mutate(s,step_rid,goals[0],{'title':'молоко'},lambda:svc.add_item('молоко'))
                else:
                    assert dependencies and dependencies[0]['step']==1
                    result=await svc.shopping()
            return 'Готово','completed',context_data([(goals[0],result)],goals,settings)
        async with sessions.begin() as lock:
            _,status=await plans.advance(u,f,row.id,lock,execute)
            assert status=='completed'
        # New controller instance, no in-memory state. Reopening does not call either step.
        async with sessions.begin() as lock:
            _,status=await Plans(sessions,Journal(sessions),settings).advance(u,f,row.id,lock,execute)
        assert status=='completed' and len(calls)==2
        assert (await plans.get(u,f,row.id)).status==DONE
        with pytest.raises(DomainError): await plans.get(child,f,row.id)
    finally: await engine.dispose()
