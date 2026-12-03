"""Offline queue/state tests: simulated persistent store, real queue controller."""
from copy import deepcopy
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo
import pytest
from pydantic import ValidationError
from app.agent.plans import Plans, valid_steps, recovery_status, dependency_context, step_id, OPEN, DONE, CANCELLED, context_data
from app.agent.router import Route, PlanStep
from app.domain.models import DialogFlow, AgentRequest, now
from app.config import Settings


def route(steps):
    return Route(groups=['family'],complexity='complex',needs_tools=True,
                 goals=list(dict.fromkeys(g for s in steps for g in s['goals'])),steps=steps)


def test_verbatim_partition_and_order():
    steps=[PlanStep(request='Добавь молоко',goals=['add_to_shopping_list']),
           PlanStep(request='отметь его купленным',goals=['change_shopping_item'],depends_on=[1])]
    assert valid_steps('Добавь молоко, потом отметь его купленным',steps)
    assert not valid_steps('Добавь молоко, если надо, потом отметь его купленным',steps)
    assert not valid_steps('Не добавляй молоко, потом отметь его купленным',steps)
    assert not valid_steps('Добавь молоко, потом не отметь его купленным',steps)
    assert not valid_steps('Добавь молоко, потом отметь его купленным',steps[::-1])


@pytest.mark.parametrize('bad',[1,2,3])
def test_dependency_must_point_to_earlier_step(bad):
    with pytest.raises(ValidationError):
        route([{'request':'добавь молоко','goals':['add_to_shopping_list'],'depends_on':[bad]},
               {'request':'купи его','goals':['change_shopping_item']}])


def test_dependency_context_is_verified_and_bounded():
    steps=[{'status':'completed','context':[{'tool':'add_to_shopping_list','result':{'id':42}}]},
           {'status':'ready','depends_on':[1]}]
    assert dependency_context(steps,steps[1])[0]['verified_results'][0]['result']['id']==42
    steps[0]['status']='skipped'; assert dependency_context(steps,steps[1]) is None
    steps[0]['status']='completed'; steps[0]['context']=[]; assert dependency_context(steps,steps[1]) is None


def test_context_redacts_invite_ticket_and_limits_size():
    settings=Settings(_env_file=None)
    assert context_data([('create_invitation',{'delivery_ticket':'private-ticket','role':'child'})],['create_invitation'],settings)[0]['result']['delivery_ticket']=='[скрыто]'
    assert context_data([('get_tasks',[{'description':'x'*5000}])],['get_tasks'],settings)==[]
    assert context_data([('get_tasks',{'error':'no'})],['get_tasks'],settings)==[]


class Store:
    def __init__(self): self.requests={}; self.flows={}; self.receipts={}; self.active=None; self.row=None
    @asynccontextmanager
    async def begin(self): yield self
    async def get(self,model,id,**kwargs):
        return self.requests.get(id) if model is AgentRequest else self.flows.get(id)
    async def scalar(self,q): return self.active
    async def lock(self,*args): return True
    async def start(self,rid,user):
        old=self.requests.get(rid)
        if old: return old,False
        row=SimpleNamespace(user_id=user.id,family_id=user.family_id,status='running',answer=None,trace={})
        self.requests[rid]=row; return row,True
    async def finish(self,rid,response,status,trace):
        row=self.requests[rid]; row.answer=response; row.status=status; row.trace=deepcopy(trace)


class StoredPlans(Plans):
    def __init__(self,store):
        journal=SimpleNamespace(lock=store.lock,start=store.start,finish=store.finish,
                                receipts=AsyncMock(side_effect=lambda rid:store.receipts.get(rid,[])))
        super().__init__(store,journal,Settings(_env_file=None)); self.store=store
    async def get(self,user,family,pid): return deepcopy(self.store.row)
    async def save(self,user,family,pid,payload,status=OPEN):
        self.store.row.payload=deepcopy(payload); self.store.row.status=status
        return deepcopy(self.store.row)


def fixture(steps=None):
    store=Store(); p=StoredPlans(store)
    user=SimpleNamespace(id=1,family_id=2,role='parent'); family=SimpleNamespace(id=2,timezone='UTC')
    steps=steps or [dict(request='добавь молоко',goals=['add_to_shopping_list']),
                    dict(request='поставь будильник',goals=['set_reminder']),
                    dict(request='покажи покупки',goals=['get_shopping_list'])]
    store.row=SimpleNamespace(id='a'*32,status=OPEN,payload={'day':datetime.now(ZoneInfo('UTC')).date().isoformat(),
        'timezone':'UTC','steps':[{**s,'status':'ready','attempt':0} for s in steps]})
    return store,p,user,family


async def test_three_steps_wait_restart_and_continue_without_replaying():
    store,p,user,family=fixture(); pid=store.row.id
    calls=[]
    async def execute(text,rid,goals,dependencies):
        calls.append(text)
        # Second step creates a durable clarification flow.
        if len(calls)==2:
            store.flows['flow']=SimpleNamespace(id='flow',user_id=1,family_id=2,status='CLARIFICATION_REQUIRED',
                expires_at=now()+timedelta(hours=1),event_change_id=None,payload={})
            store.receipts[rid]=[(goals[0],{'flow_id':'flow','flow_status':'clarification_required'})]
            return 'Во сколько?', 'waiting',[]
        return 'Готово','completed',[{'tool':goals[0],'result':{'id':12}}]
    msg,status=await p.advance(user,family,pid,None,execute)
    assert status=='waiting' and [s['status'] for s in store.row.payload['steps']]==['completed','waiting','ready']
    assert calls==['добавь молоко','поставь будильник']
    # Simulate application restart; no state carried in the controller.
    p=StoredPlans(store); store.flows['flow'].status='COMPLETED'
    msg,status=await p.advance(user,family,pid,None,execute)
    assert status=='completed' and store.row.status==DONE
    assert calls==['добавь молоко','поставь будильник','покажи покупки']


async def test_crash_after_committed_step_reconciles_cursor():
    store,p,user,family=fixture(); pid=store.row.id
    rid=step_id(pid,0,0); step=store.row.payload['steps'][0]; step.update(status='running',rid=rid)
    await store.start(rid,user); await store.finish(rid,'Готово','completed',{'plan_context':[{'tool':'add_to_shopping_list','result':{'id':42}}]})
    execute=AsyncMock(return_value=('Готово','completed',[]))
    _,status=await p.advance(user,family,pid,None,execute)
    assert status=='completed' and execute.await_count==2
    assert execute.await_args_list[0].args[0]=='поставь будильник'


async def test_uncertain_write_not_replayed_and_dependent_not_run():
    store,p,user,family=fixture([dict(request='добавь молоко',goals=['add_to_shopping_list']),
        dict(request='отметь его купленным',goals=['change_shopping_item'],depends_on=[1])]); pid=store.row.id
    rid=step_id(pid,0,0); store.row.payload['steps'][0].update(status='running',rid=rid)
    await store.start(rid,user); execute=AsyncMock(return_value=('Готово','completed',[]))
    _,status=await p.advance(user,family,pid,None,execute)
    assert status=='waiting' and store.row.payload['steps'][0]['status']=='blocked'
    execute.assert_not_awaited()
    _,status=await p.advance(user,family,pid,None,execute,command='/plan_skip',control_rid='skip-1')
    assert status=='waiting' and store.row.payload['steps'][1]['status']=='blocked'
    execute.assert_not_awaited()
    # Telegram redelivery must not skip the next step too.
    await p.advance(user,family,pid,None,execute,command='/plan_skip',control_rid='skip-1')
    assert store.row.payload['steps'][1]['status']=='blocked'


async def test_dependency_passes_only_persisted_tool_result():
    store,p,user,family=fixture([dict(request='добавь молоко',goals=['add_to_shopping_list']),
        dict(request='отметь его купленным',goals=['change_shopping_item'],depends_on=[1])]); pid=store.row.id
    execute=AsyncMock(side_effect=[('Готово','completed',[{'tool':'add_to_shopping_list','result':{'id':55}}]),('Куплено','completed',[])])
    _,status=await p.advance(user,family,pid,None,execute)
    assert status=='completed'
    assert execute.await_args_list[1].args[3]==[{'step':1,'verified_results':[{'tool':'add_to_shopping_list','result':{'id':55}}]}]


async def test_plan_cancel_does_not_execute_remaining_steps():
    store,p,user,family=fixture(); execute=AsyncMock()
    _,status=await p.advance(user,family,store.row.id,None,execute,command='/plan_cancel')
    assert status=='completed' and store.row.status==CANCELLED
    execute.assert_not_awaited()


async def test_day_rollover_requires_explicit_confirmation():
    store,p,user,family=fixture(); store.row.payload['day']='2000-01-01'
    execute=AsyncMock(return_value=('Готово','completed',[]))
    msg,status=await p.advance(user,family,store.row.id,None,execute)
    assert status=='waiting' and 'Дата' in msg; execute.assert_not_awaited()
    _,status=await p.advance(user,family,store.row.id,None,execute,answer='today')
    assert status=='completed' and execute.await_count==3
