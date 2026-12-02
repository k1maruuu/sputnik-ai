"""Opt-in security acceptance tests. Use an isolated PostgreSQL+pgvector at head 0004."""
import os
import secrets
from datetime import timedelta
import pytest
from sqlalchemy import select, func, text
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from app.config import Settings
from app.domain.models import User,Family,Task,Event,Notification,Invite,ShoppingItem,now
from app.domain.services import Accounts,Services,DomainError
from app.domain.privacy import deletion_scope,erase

pytestmark=pytest.mark.skipif(not os.getenv('TEST_DATABASE_URL'),reason='requires isolated migrated PostgreSQL')

async def svc(s,uid):
    u=await s.get(User,uid); return Services(s,u,await s.get(Family,u.family_id))

async def test_isolation_invites_parent_approval_and_erasure():
    engine=create_async_engine(os.environ['TEST_DATABASE_URL']); sessions=async_sessionmaker(engine,expire_on_commit=False)
    pid=secrets.randbelow(10**12)+10**12; cid=pid+10**12; other=pid+2*10**12; stranger=pid+3*10**12
    settings=Settings(_env_file=None,demo_mode=True)
    try:
        async with sessions.begin() as s:
            a=Accounts(s,settings)
            fid=await a.register_parent(pid,'Synthetic','Якутск','UTC')
            foreign=await a.register_parent(stranger,'Synthetic other','Якутск','UTC',demo=True)
            token=await a.invite(pid,'child')
            inv=(await a.invitations(pid))[0]
            with pytest.raises(DomainError): await a.revoke(stranger,inv['id'])
            await a.revoke(pid,inv['id'])
            with pytest.raises(DomainError): await a.join(cid,'Synthetic',token,6)
            fresh=await a.invite(pid,'child'); await a.join(cid,'Synthetic',fresh,6)
            with pytest.raises(DomainError): await a.join(pid+4*10**12,'Synthetic',fresh,6)
            await a.join(other,'Synthetic parent',await a.invite(pid,'parent'))
            p=await svc(s,pid); child=await s.get(User,cid)
            t=await p.create_task('Synthetic task',p.today.isoformat(),'19:00',child.public_id)
            e=await p.create_event('Synthetic event',(now()+timedelta(days=2)).isoformat())
            await p.add_item('Synthetic shopping')
            await p.remind('Keep this reminder',(now()+timedelta(days=2)).isoformat())
            tid,eid=t['task_id'],e['id']
        async with sessions.begin() as s:
            p2=await svc(s,other); assert (await p2.tasks())[0]['task_id']==tid
            req=await p2.event_change(eid,'move',(now()+timedelta(days=3)).isoformat())
            change=req['pending_approval']
            with pytest.raises(DomainError): await p2.approve(change)
            with pytest.raises(DomainError): await (await svc(s,stranger)).event_change(eid,'cancel')
            with pytest.raises(DomainError): await (await svc(s,stranger)).cancel_task(tid)
            assert (await (await svc(s,pid)).approve(change))['status']=='approved'
            with pytest.raises(DomainError): await deletion_scope(s,pid,'family')
            with pytest.raises(DomainError): await deletion_scope(s,cid,'family')
        async with sessions.begin() as s:
            f,m,_,_=await deletion_scope(s,cid,'account'); await erase(s,cid,'account',f,m)
        async with sessions() as s:
            assert await s.get(User,cid) is None
            assert await s.get(Task,tid) is None
            assert await s.get(Event,eid) is not None
            assert await s.scalar(select(func.count()).select_from(ShoppingItem).where(ShoppingItem.family_id==fid))==1
            assert await s.scalar(select(func.count()).select_from(Notification).where(Notification.recipient_id==pid,Notification.text.like('%Keep this reminder%')))==1
        async with sessions.begin() as s:
            f,m,_,_=await deletion_scope(s,other,'account'); await erase(s,other,'account',f,m)
        async with sessions.begin() as s:
            f,m,_,_=await deletion_scope(s,pid,'family'); await erase(s,pid,'family',f,m)
        async with sessions() as s:
            assert await s.get(Family,fid) is None and await s.get(Family,foreign) is not None
        async with sessions.begin() as s:
            f,m,_,_=await deletion_scope(s,stranger,'family'); await erase(s,stranger,'family',f,m)
    finally: await engine.dispose()
