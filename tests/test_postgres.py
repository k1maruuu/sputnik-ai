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

@pytest.mark.skipif(not os.getenv('TEST_DATABASE_URL'),reason='requires isolated migrated PostgreSQL')
async def test_agent_journal_atomic_replay_and_recovery():
    import secrets
    from datetime import timedelta
    from unittest.mock import AsyncMock
    from types import SimpleNamespace
    from sqlalchemy import func
    from app.agent.operations import Journal, stable_id
    from app.domain.models import AgentRequest, Event, now
    engine=create_async_engine(os.environ['TEST_DATABASE_URL']); sessions=async_sessionmaker(engine,expire_on_commit=False)
    pid=secrets.randbelow(10**12)+10**12
    j=Journal(sessions)
    try:
        async with sessions.begin() as s: await Accounts(s).register_parent(pid,'Demo','Якутск','Asia/Yakutsk')
        async with sessions() as s: u=await s.get(User,pid); f=await s.get(Family,u.family_id)
        rid=stable_id(pid,f.id,'test-telegram-1'); await j.start(rid,u)
        args={'title':'Synthetic event','starts_at':(now()+timedelta(days=2)).isoformat()}
        async with sessions.begin() as lock:
            assert await j.lock(lock,rid)
            async with sessions.begin() as other: assert not await j.lock(other,rid)
            async with sessions.begin() as s:
                svc=Services(s,await s.get(User,pid),await s.get(Family,f.id))
                result=await j.mutate(s,rid,'create_calendar_event',args,lambda:svc.create_event(**args))
            async with sessions.begin() as s:
                never=AsyncMock(side_effect=AssertionError('duplicate write'))
                assert await j.mutate(s,rid,'create_calendar_event',args,never)==result
                never.assert_not_awaited()
        async with sessions() as s:
            assert await s.scalar(select(func.count()).select_from(Event).where(Event.family_id==f.id))==1
        # Simulate crash before final model answer: a fresh process sees the committed receipt.
        async with sessions() as s: assert (await s.get(AgentRequest,rid)).answer is None
        assert await j.receipts(rid)==[('create_calendar_event',result)]
        pytest.importorskip('langgraph')
        from app.agent.graph import Agent
        from app.config import Settings
        llm=SimpleNamespace(settings=Settings(_env_file=None),chat=AsyncMock(),json=AsyncMock())
        agent=Agent(llm,None,sessions)
        answer=await agent.run(u,f,'Synthetic text',[],request_id='test-telegram-1')
        assert 'прерван' in answer and 'Synthetic event' in answer
        llm.chat.assert_not_awaited(); llm.json.assert_not_awaited()
        assert await agent.run(u,f,'Synthetic text',[],request_id='test-telegram-1')==answer
        # A domain failure rolls back both the write and its receipt.
        rid2=stable_id(pid,f.id,'test-telegram-2'); await j.start(rid2,u)
        with pytest.raises(DomainError):
            async with sessions.begin() as s:
                svc=Services(s,await s.get(User,pid),await s.get(Family,f.id))
                async def fail():
                    await svc.create_event(**args); raise DomainError('synthetic error')
                await j.mutate(s,rid2,'create_calendar_event',args,fail)
        assert await j.receipts(rid2)==[]
        async with sessions() as s: assert await s.scalar(select(func.count()).select_from(Event).where(Event.family_id==f.id))==1
    finally: await engine.dispose()
