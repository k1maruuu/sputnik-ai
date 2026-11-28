import os
import pytest
from sqlalchemy.ext.asyncio import create_async_engine,async_sessionmaker
from sqlalchemy import select
from app.domain.models import Family,User,TaskOccurrence,Notification
from app.domain.services import Accounts,Services,DomainError

@pytest.mark.skipif(not os.getenv('TEST_DATABASE_URL'),reason='requires isolated migrated PostgreSQL')
async def test_family_flow():
    engine=create_async_engine(os.environ['TEST_DATABASE_URL']); sessions=async_sessionmaker(engine,expire_on_commit=False)
    import secrets
    pid=secrets.randbelow(10**12)+10**12; cid=pid+10**12
    try:
        async with sessions.begin() as s:
            a=Accounts(s); await a.register_parent(pid,'Parent','Якутск','Asia/Yakutsk'); code=await a.invite(pid,'child'); await a.join(cid,'Child',code,6)
        async with sessions.begin() as s:
            u=await s.get(User,pid); f=await s.get(Family,u.family_id); svc=Services(s,u,f); await svc.create_task('Тест',svc.today.isoformat(),'19:00',recurrence='daily')
        async with sessions.begin() as s:
            u=await s.get(User,cid); f=await s.get(Family,u.family_id); svc=Services(s,u,f); rows=await svc.tasks(); assert len(rows)==1; oid=rows[0]['id']; await svc.done(oid); await svc.done(oid)
        async with sessions.begin() as s:
            u=await s.get(User,pid); f=await s.get(Family,u.family_id); svc=Services(s,u,f); await svc.confirm(oid,'OK'); n=(await s.scalars(select(Notification).where(Notification.recipient_id==pid))).all(); assert len(n)==1
    finally: await engine.dispose()
