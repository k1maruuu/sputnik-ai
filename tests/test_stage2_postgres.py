"""Opt-in transaction/restart/concurrency tests. Requires isolated PostgreSQL at revision 0003."""
import asyncio
import os
import secrets
from datetime import timedelta
import pytest
from sqlalchemy import select,func
from sqlalchemy.ext.asyncio import create_async_engine,async_sessionmaker
from app.agent.state import Flows,CLARIFICATION_REQUIRED,CONFIRMATION_REQUIRED,COMPLETED,FAILED
from app.agent.operations import Journal,stable_id
from app.agent.tools import Registry
from app.config import Settings
from app.domain.models import User,Family,DialogFlow,Task,Event,EventChange,Notification,now
from app.domain.services import Accounts,Services,DomainError

pytestmark=pytest.mark.skipif(not os.getenv('TEST_DATABASE_URL'),reason='requires isolated migrated PostgreSQL')

async def seed(sessions):
    pid=secrets.randbelow(10**12)+10**12; cid=pid+10**12; second=pid+2*10**12; other=pid+3*10**12
    async with sessions.begin() as s:
        a=Accounts(s); await a.register_parent(pid,'Demo parent','Якутск','Asia/Yakutsk')
        await a.join(cid,'Demo child',await a.invite(pid,'child'),6)
        await a.join(second,'Demo sibling',await a.invite(pid,'child'),5)
        await a.join(other,'Demo other parent',await a.invite(pid,'parent'))
    return pid,cid,second,other

async def service(s,uid):
    u=await s.get(User,uid); return Services(s,u,await s.get(Family,u.family_id))



async def test_parent_approval_stale_and_duplicate_with_notifications():
    engine=create_async_engine(os.environ['TEST_DATABASE_URL']); sessions=async_sessionmaker(engine,expire_on_commit=False)
    try:
        pid,cid,_,other=await seed(sessions)
        flows=Flows(sessions,Settings(_env_file=None),Registry(None,None),Journal(sessions))
        initial=now()+timedelta(days=1); moved=now()+timedelta(days=2)
        async with sessions.begin() as s:
            svc=await service(s,pid); e=await svc.create_event('stage2 synthetic event',initial.isoformat()); eid=e['id']
        async with sessions.begin() as s:
            svc=await service(s,cid); args={'event_id':eid,'action':'move','new_time':moved.isoformat()}
            pending=await svc.event_change(**args); approval=pending['pending_approval']; await flows.waiting_parent(svc,'change_calendar_event',args,pending)
            assert (await s.get(Event,eid)).starts_at==initial
        async with sessions.begin() as s:
            with pytest.raises(DomainError): await (await service(s,other)).approve(approval,True)
        async with sessions.begin() as s:
            svc=await service(s,pid); result=await svc.approve(approval,True); assert result['status']=='approved'
        async with sessions.begin() as s:
            svc=await service(s,pid); result=await svc.approve(approval,True); assert result['already_decided']
            row=await s.scalar(select(DialogFlow).where(DialogFlow.event_change_id==approval)); assert row.status==COMPLETED
            e=await s.get(Event,eid); assert e.starts_at==moved and e.version==2
            n=await s.scalar(select(func.count(Notification.id)).where(Notification.dedupe_key==f'event-change-result:{approval}')); assert n==1
        async with sessions.begin() as s:
            svc=await service(s,cid); args={'event_id':eid,'action':'move','new_time':(moved+timedelta(days=1)).isoformat()}; result=await svc.event_change(**args); stale=result['pending_approval']; await flows.waiting_parent(svc,'change_calendar_event',args,result)
        async with sessions.begin() as s: await (await service(s,pid)).event_change(eid,'move',(moved+timedelta(hours=2)).isoformat())
        async with sessions.begin() as s:
            result=await (await service(s,pid)).approve(stale,True); assert result['status']=='stale'
            row=await s.scalar(select(DialogFlow).where(DialogFlow.event_change_id==stale)); assert row.status==FAILED
    finally: await engine.dispose()


async def test_mcp_batch_confirmation_replay_and_snapshot():
    from app.agent.mcp import ToolServer, MCPClient
    engine=create_async_engine(os.environ['TEST_DATABASE_URL']); sessions=async_sessionmaker(engine,expire_on_commit=False)
    settings=Settings(_env_file=None); journal=Journal(sessions); registry=Registry(None,None,settings)
    try:
        pid,cid,_,_=await seed(sessions)
        async with sessions.begin() as s:
            svc=await service(s,pid); user=svc.u; fid=svc.f.id
            await svc.add_items(['Хлеб','Молоко'])
        async def server(actor=user):
            rid=stable_id(actor.id,actor.family_id,secrets.token_hex(12)); await journal.start(rid,actor)
            result=ToolServer(sessions,registry,journal,settings,actor,actor.family_id,rid)
            result.goal='Очисти покупки'; return result
        first=await server()
        async with MCPClient(first) as client:
            pending=await client.call('shopping_batch',{'action':'delete','scope':'all'})
        assert pending['status']=='confirmation_required'
        fid1,rev=pending['data']['id'],pending['data']['revision']
        async with sessions.begin() as s:
            svc=await service(s,pid); assert len(await svc.shopping())==2; await svc.add_item('Яйца')
        with pytest.raises(DomainError): await (await server()).confirm(fid1,rev,True)
        second=await server(); pending=await second.execute('shopping_batch',{'action':'delete','scope':'all'})
        ident,rev=pending['data']['id'],pending['data']['revision']
        async with sessions() as s: child=await s.get(User,cid)
        with pytest.raises(DomainError): await (await server(child)).confirm(ident,rev,True)
        a,b=await server(),await server()
        results=await asyncio.gather(a.confirm(ident,rev,True),b.confirm(ident,rev,True),return_exceptions=True)
        assert sum(isinstance(x,DomainError) for x in results)==1
        async with sessions() as s: assert await (await service(s,pid)).shopping()==[]
    finally: await engine.dispose()


async def resume(sessions,uid,text,action=None):
    journal=Journal(sessions); flows=Flows(sessions,Settings(_env_file=None),Registry(None,None),journal)
    async with sessions() as s: svc=await service(s,uid); u=svc.u
    rid=stable_id(uid,u.family_id,secrets.token_hex(12)); await journal.start(rid,u)
    async with sessions.begin() as s: return await flows.intercept(await service(s,uid),text,rid,action)


async def test_resume_after_recreating_controller_and_concurrent_confirmation():
    engine=create_async_engine(os.environ['TEST_DATABASE_URL']); sessions=async_sessionmaker(engine,expire_on_commit=False)
    try:
        pid,cid,_,_=await seed(sessions)
        flows=Flows(sessions,Settings(_env_file=None),Registry(None,None),Journal(sessions))
        async with sessions.begin() as s:
            svc=await service(s,pid)
            result,_=await flows.prepare(svc,'create_task',{'description':'stage2 synthetic task'})
            flow_id=result['flow_id']; assert result['flow_status']=='clarification_required'
        assert (await resume(sessions,pid,'завтра в 17:00'))['final_status']=='waiting'
        async with sessions() as s:
            row=await s.get(DialogFlow,flow_id); assert row.payload['field']=='child_id'; assert row.payload['args']['clock']=='17:00'
            child_public=(await s.get(User,cid)).public_id
            choice=next(i for i,c in enumerate(row.payload['choices']) if c['value']==child_public)
            action=(row.id,row.revision,str(choice))
        result=await resume(sessions,pid,'',action); assert result['final_status']=='completed'
        async with sessions.begin() as s:
            row=await s.get(DialogFlow,flow_id); assert row.status==COMPLETED and not row.active
            task=await s.scalar(select(Task).where(Task.child_id==cid,Task.description=='stage2 synthetic task'))
            assert task and task.active
            svc=await service(s,pid); pending,_=await flows.prepare(svc,'cancel_task_series',{'task_id':task.id}); tid=task.id
            row=await s.get(DialogFlow,pending['flow_id']); confirm=(row.id,row.revision,'confirm')
        results=await asyncio.gather(resume(sessions,pid,'',confirm),resume(sessions,pid,'',confirm))
        assert sorted(x['final_status'] for x in results)==['completed','failed']
        async with sessions() as s: assert not (await s.get(Task,tid)).active
    finally: await engine.dispose()


async def test_mcp_draft_recovery_and_stale_host_postgres():
    from app.agent import drafts
    from app.agent.mcp import ToolServer, MCPClient
    from app.domain.models import ShoppingItem, AgentOperation
    engine=create_async_engine(os.environ['TEST_DATABASE_URL']); sessions=async_sessionmaker(engine,expire_on_commit=False)
    settings=Settings(_env_file=None); journal=Journal(sessions); registry=Registry(None,None,settings)
    try:
        pid,_,_,_=await seed(sessions)
        async with sessions() as s:
            actor=await s.get(User,pid)
        async def host(text):
            rid=stable_id(actor.id,actor.family_id,secrets.token_hex(12)); await journal.start(rid,actor)
            result=ToolServer(sessions,registry,journal,settings,actor,actor.family_id,rid)
            result.goal=result.user_text=text
            return result
        first=await host('Добавь хлеб и молоко')
        async with MCPClient(first) as client:
            assert (await client.call('add_to_shopping_list',{'title':'Хлеб'}))['status']=='success'
        ident=first.draft_id
        old,new=await host('Продолжи'),await host('Продолжи покупки')
        async with MCPClient(old) as client:
            result=await client.call('resume_request',{'draft_id':ident})
            assert result['status']=='success' and result['data']['already_committed'][0]['result']['title']=='Хлеб'
        async with MCPClient(new) as client:
            assert (await client.call('resume_request',{'draft_id':ident}))['status']=='success'
            assert (await old.execute('add_to_shopping_list',{'title':'Молоко'}))['status']=='conflict'
            assert (await client.call('add_to_shopping_list',{'title':'Хлеб'}))['status']=='success'
            assert (await client.call('add_to_shopping_list',{'title':'Молоко'}))['status']=='success'
        await drafts.finish(new,'completed')
        async with sessions() as s:
            assert sorted(await s.scalars(select(ShoppingItem.title).where(ShoppingItem.family_id==actor.family_id)))==['Молоко','Хлеб']
            assert await s.scalar(select(func.count(AgentOperation.id)).where(AgentOperation.request_id.in_([first.rid,old.rid,new.rid])))==2
            assert (await s.get(DialogFlow,ident)).status==COMPLETED
    finally: await engine.dispose()
