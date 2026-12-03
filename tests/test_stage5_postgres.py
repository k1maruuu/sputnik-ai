"""Optional acceptance on an isolated PostgreSQL migrated to head."""
import os
import secrets
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from app.config import Settings
from app.domain.models import User, Family, Notification, HomeworkSession
from app.domain.services import Accounts, Services, DomainError
from app.domain.tutor import Tutor

pytestmark=pytest.mark.skipif(not os.getenv('TEST_DATABASE_URL'),reason='requires isolated migrated PostgreSQL')


async def test_learning_progress_and_parent_report_on_postgres():
    engine=create_async_engine(os.environ['TEST_DATABASE_URL']); sessions=async_sessionmaker(engine,expire_on_commit=False)
    pid=secrets.randbelow(10**12)+10**12; cid=pid+10**12
    settings=Settings(_env_file=None,large_model_enabled=False)
    model=SimpleNamespace(settings=settings,budget_mode=AsyncMock(return_value='normal'),json=AsyncMock())
    tutor=Tutor(model,SimpleNamespace(retrieve=AsyncMock(return_value=[])))
    model.json.return_value={'subject':'Математика','explanation':'Дробь — часть целого.', 'questions':[{'question':'Что значит 1/2?','criterion':'Половина'},{'question':'Что значит 1/4?','criterion':'Четверть'}]}
    async def svc(s,uid):
        u=await s.get(User,uid); return Services(s,u,await s.get(Family,u.family_id))
    try:
        async with sessions.begin() as s:
            a=Accounts(s); await a.register_parent(pid,'Synthetic','Якутск','Asia/Yakutsk'); await a.join(cid,'Synthetic',await a.invite(pid,'child'),6)
            result=await tutor.lesson(await svc(s,cid),'Дроби','Математика',2); sid=result['session_id']
        async with sessions.begin() as s:
            child=await svc(s,cid); await tutor.ready(child,sid); await tutor.submit(child,sid,1,'Половина')
        async with sessions.begin() as s:
            child=await svc(s,cid); assert (await tutor.resume(child,sid))['number']==2
            await tutor.submit(child,sid,2,'Четверть')
        model.json.return_value={'points':[2,2],'feedback':'Ошибок нет','recommendations':'Повтори сложение дробей'}
        async with sessions.begin() as s:
            child=await svc(s,cid); assert (await tutor.evaluate(child,sid))['percent']==100
        async with sessions.begin() as s:
            child=await svc(s,cid); assert (await tutor.evaluate(child,sid))['percent']==100
            parent=await svc(s,pid)
            with pytest.raises(DomainError): await tutor.resume(parent,sid)
            row=await s.get(HomeworkSession,sid); assert row.status=='COMPLETED' and row.completed_at
            reports=await parent.reports(); assert reports['homework'][0]['answers']==['Половина','Четверть']
            notes=(await s.scalars(select(Notification).where(Notification.dedupe_key.startswith(f'homework:{sid}:{pid}:')))).all()
            assert len(notes)==1 and 'Четверть' in notes[0].text
    finally: await engine.dispose()
