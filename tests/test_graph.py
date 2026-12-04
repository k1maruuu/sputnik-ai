"""Agent loop regression tests: scripted completions and stubbed transport; live SDK checks are separate."""
import json
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import pytest
from app.agent.graph import Agent
from app.agent.mcp import ToolServer, MCPClient, definitions, _definitions
from app.agent.tools import PARALLEL_READS, READ_ONLY
from app.security import redact_data, model_secrets
from app.config import Settings
from app.domain.services import DomainError
from app.integrations.llm import LLMError, Message


def call(name, args, ident='call1'):
    return Message.model_validate({'tool_calls':[{'id':ident,'type':'function','function':{'name':name,'arguments':json.dumps(args)}}]})


@pytest.fixture
def runtime(monkeypatch):
    settings=Settings(_env_file=None)
    user=SimpleNamespace(id=1,role='parent',family_id=2)
    svc=SimpleNamespace(u=user,cancel_pending_action=AsyncMock())
    sessions=MagicMock()
    llm=SimpleNamespace(settings=settings,cached_budget_mode=MagicMock(return_value='normal'),chat=AsyncMock(),json=AsyncMock(side_effect=AssertionError('The main loop must not use a verifier')))
    agent=Agent(llm,None,sessions)
    agent.journal=SimpleNamespace(receipts=AsyncMock(return_value=[]))
    server=ToolServer(sessions,None,agent.journal,settings,user,2,'rid')
    server.service=AsyncMock(return_value=svc)
    server.execute=AsyncMock()
    # Unit-test the actual agent and MCP wrapper without requiring the SDK.
    # A separate integration test below uses real FastMCP, never this substitute.
    @asynccontextmanager
    async def transport(host):
        async def invoke(name, args):
            value = await host.execute(name, args)
            return SimpleNamespace(isError=False, structuredContent=redact_data(value, model_secrets(host.settings)))
        yield SimpleNamespace(call_tool_mcp=invoke)
    monkeypatch.setattr('app.agent.mcp.open_client', transport)
    context={'profile':{'actor':{'role':'parent'},'linked_members':[{'label':'Тимур','id':'child1'}]},'pending_confirmations':[], 'history':[{'role':'user','content':'Расписание Тимура'}]}
    monkeypatch.setattr('app.agent.graph.load_context',AsyncMock(return_value=context))
    return agent,server,llm,context


async def test_mcp_discovery_and_roundtrip(runtime):
    _,server,_,_=runtime
    async with MCPClient(server) as client:
        tools=await client.tools()
        assert {t['function']['name'] for t in tools}=={t['name'] for t in definitions('parent')}
        assert {'telegram_send_message','shopping_batch','telegram_get_history','get_calendar_events'} <= {t['function']['name'] for t in tools}
        assert 'create_task' not in {t['name'] for t in definitions('child')}
        server.execute.return_value={'status':'success','data':[]}
        assert await client.call('get_shopping_list',{})=={'status':'success','data':[]}
        server.execute.assert_awaited_once_with('get_shopping_list',{})


async def test_context_and_one_model(runtime):
    a,s,l,_=runtime
    l.chat.side_effect=[call('get_calendar_events',{}),Message(content='Проверено')]
    s.execute.return_value={'status':'success','data':[]}
    answer,status=await a._loop(s,'А на завтра?',None)
    assert answer=='Проверено' and status=='completed'
    assert 'Тимур' in l.chat.await_args_list[0].args[0][1]['content']
    assert l.chat.await_args.args[0][-1]['role']=='tool'
    assert all(c.kwargs['model']==l.settings.agent_model for c in l.chat.await_args_list+l.json.await_args_list)
    assert len(l.chat.await_args.kwargs['tools'])==len(definitions('parent'))
    assert l.chat.await_count==2
    l.json.assert_not_awaited()


async def test_message_queued_uses_authoritative_receipt(runtime):
    a,s,l,_=runtime
    # Script the intended tool choice; semantic selection itself requires a live-model test.
    l.chat.side_effect=[call('telegram_send_message',{'member_id':'child1','message':'Купи батон после школы'}),Message(content='Доставлено и прочитано!')]
    s.execute.return_value={'status':'queued','data':{'status':'queued','recipient':'Тимур','notification_id':1,'message':'Купи батон после школы'}}
    answer,status=await a._loop(s,'Напиши Тимуру чтобы он купил батон после школы',None)
    s.execute.assert_awaited_once_with('telegram_send_message',{'member_id':'child1','message':'Купи батон после школы'})
    assert status=='completed' and 'прочитано' not in answer and 'очеред' in answer.lower()
    assert l.chat.await_count==2
    l.json.assert_not_awaited()


async def test_bulk_delete_stops_for_confirmation(runtime):
    a,s,l,_=runtime
    l.chat.return_value=call('shopping_batch',{'scope':'all','action':'delete'})
    s.execute.return_value={'status':'confirmation_required','message':'Удалить 11 позиций?','data':{'id':'abc','revision':1}}
    answer,status=await a._loop(s,'Очисти список покупок',None)
    assert status=='waiting' and '11' in answer
    assert l.chat.await_count==1 and s.execute.await_count==1


async def test_pending_question_does_not_capture_new_topic(runtime,monkeypatch):
    a,s,l,context=runtime
    context['pending_confirmations']=[{'goal':'Удалить покупки'}]
    invalidate=AsyncMock(return_value=[{'id':'draft','source':'Удалить покупки'}])
    monkeypatch.setattr('app.agent.graph.drafts.invalidate_pending',invalidate)
    l.chat.return_value=Message(content='Я Спутник')
    answer,status=await a._loop(s,'Кто ты?',None)
    assert answer=='Я Спутник' and l.chat.await_count==1
    l.json.assert_not_awaited()
    invalidate.assert_awaited_once()
    (await s.service(None)).cancel_pending_action.assert_not_awaited()
    assert 'saved_requests' in l.chat.await_args.args[0][1]['content']
    s.execute.assert_not_awaited()


async def test_natural_read_answer_without_grounding_call(runtime):
    a,s,l,_=runtime
    l.chat.side_effect=[call('get_shopping_list',{}),Message(content='Хлеб куплен.')]
    s.execute.return_value={'status':'success','data':[{'id':1,'title':'Хлеб','purchased':True}]}
    answer,status=await a._loop(s,'Я всё купил?',None)
    assert answer=='Хлеб куплен.' and status=='completed'
    assert l.chat.await_count==2
    l.json.assert_not_awaited()
    assert 'Хлеб' in l.chat.await_args.args[0][-1]['content']


async def test_multiple_invites_use_distinct_committed_tickets(runtime):
    a,s,l,_=runtime
    tickets=['a'*32,'b'*32]
    l.chat.side_effect=[call('create_invitation',{'invite_role':'child'}),call('create_invitation',{'invite_role':'parent'},'call2'),Message(content='Готово')]
    receipts=[{'delivery_ticket':t,'role':role} for t,role in zip(tickets,['child','parent'])]
    s.execute.side_effect=[{'status':'success','data':r} for r in receipts]
    a.journal.receipts.return_value=[('create_invitation',r) for r in receipts]
    answer,status=await a._loop(s,'Пригласи ребёнка и родителя',None)
    assert status=='completed'
    assert all(f'[[invite:{t}]]' in answer for t in tickets)
    assert all(t not in str(l.chat.await_args_list) for t in tickets)


@pytest.mark.parametrize('text,response', [('Привет','Привет!'), ('Напомни мне завтра','Во сколько напомнить?')])
async def test_conversation_or_clarification_one_call(runtime,text,response):
    a,s,l,_=runtime
    l.chat.return_value=Message(content=response)
    assert await a._loop(s,text,None)==(response,'completed')
    assert l.chat.await_count==1
    l.json.assert_not_awaited()
    s.execute.assert_not_awaited()


@pytest.mark.parametrize('count',[1,3,5])
async def test_independent_mutations_two_calls(runtime,count):
    a,s,l,_=runtime
    products=['Молоко','Бананы','Хлеб','Яблоки','Яйца'][:count]
    combined=Message(tool_calls=[call('add_to_shopping_list',{'title':title},str(i)).tool_calls[0]
                                 for i,title in enumerate(products)])
    l.chat.side_effect=[combined,Message(content='Что-нибудь ещё добавить?')]
    s.execute.side_effect=[{'status':'success','data':{'title':title}} for title in products]
    answer,status=await a._loop(s,'Добавь '+', '.join(products),None)
    assert status=='completed' and 'Что-нибудь ещё добавить?' not in answer and 'Подтверждено сервером' not in answer
    assert all(title in answer for title in products)
    assert s.execute.await_count==count and l.chat.await_count==2
    l.json.assert_not_awaited()
    assert len([m for m in l.chat.await_args.args[0] if m['role']=='tool'])==count


async def test_failed_write_cannot_be_reported_as_success(runtime):
    a,s,l,_=runtime
    l.chat.side_effect=[call('add_to_shopping_list',{'title':'Хлеб'}),Message(content='Хлеб добавлен!')]
    s.execute.return_value={'status':'forbidden','message':'Нет доступа.'}
    answer,status=await a._loop(s,'Добавь хлеб',None)
    assert status=='partial' and 'Нет доступа' in answer and 'Хлеб добавлен' not in answer
    assert l.chat.await_count==2
    l.json.assert_not_awaited()


async def test_partial_batch_keeps_receipt_and_reports_all_errors(runtime):
    a,s,l,_=runtime
    calls=[call('add_to_shopping_list',{'title':title},str(i)).tool_calls[0] for i,title in enumerate(['Хлеб','Молоко','Яйца'])]
    l.chat.side_effect=[Message(tool_calls=calls),Message(content='Всё добавлено!')]
    s.execute.side_effect=[{'status':'success','data':{'title':'Хлеб'}},
                           {'status':'error','message':'Молоко: ошибка.'}]
    answer,status=await a._loop(s,'Добавь хлеб, молоко и яйца',None)
    assert status=='partial' and all(part in answer for part in ('Хлеб','Молоко: ошибка','Следующее действие не выполнено'))
    assert 'Всё добавлено' not in answer and l.chat.await_count==2
    assert s.execute.await_count==2
    l.json.assert_not_awaited()


async def test_confirmation_stops_other_calls_in_same_round(runtime):
    a,s,l,_=runtime
    l.chat.return_value=Message(tool_calls=[call('shopping_batch',{'scope':'all','action':'delete'},'first').tool_calls[0],
                                            call('add_to_shopping_list',{'title':'Молоко'},'second').tool_calls[0]])
    s.execute.return_value={'status':'confirmation_required','message':'Удалить всё?','data':{'id':'abc','revision':1}}
    assert await a._loop(s,'Удали всё и добавь молоко',None)==('Удалить всё?','waiting')
    assert l.chat.await_count==1 and s.execute.await_count==1
    l.json.assert_not_awaited()


async def test_parent_approval_is_not_completed(runtime):
    a,s,l,_=runtime
    l.chat.return_value=call('change_calendar_event',{'event_id':1,'action':'move','new_time':'2030-01-02T18:00'})
    s.execute.return_value={'status':'confirmation_required','data':{'pending_approval':42}}
    answer,status=await a._loop(s,'Перенеси событие',None)
    assert status=='waiting' and 'пока не изменено' in answer and l.chat.await_count==1
    l.json.assert_not_awaited()


async def test_bad_arguments_and_unknown_tool_never_execute(runtime):
    a,s,l,_=runtime
    l.chat.side_effect=[call('unknown_tool',{}),Message(content='Готово')]
    answer,status=await a._loop(s,'Запрос',None)
    assert status=='partial' and 'Недоступный инструмент' in answer
    s.execute.assert_not_awaited()
    l.json.assert_not_awaited()


async def test_server_validation_stays_independent_of_model(runtime):
    _,s,l,_=runtime
    s.registry=SimpleNamespace(execute=AsyncMock())
    svc=await s.service(None)
    svc.u.role='child'
    forbidden=await ToolServer.execute(s,'create_task',{})
    assert forbidden['status']=='forbidden'
    invalid=await ToolServer.execute(s,'add_to_shopping_list',{'title':''})
    assert invalid['status']=='validation_error'
    s.registry.execute.assert_not_awaited()
    l.json.assert_not_awaited()


async def test_round_limit_does_not_execute_extra_mutation(runtime):
    a,s,l,_=runtime
    l.settings.max_tool_rounds=1
    l.chat.side_effect=[call('add_to_shopping_list',{'title':'Хлеб'}),call('add_to_shopping_list',{'title':'Яйца'},'extra')]
    s.execute.return_value={'status':'success','data':{'title':'Хлеб'}}
    answer,status=await a._loop(s,'Добавь продукты',None)
    assert status=='partial' and 'Хлеб' in answer and 'лимит шагов' in answer
    assert s.execute.await_count==1 and l.chat.await_count==2
    l.json.assert_not_awaited()


async def test_llm_failure_after_read_keeps_available_data(runtime):
    a,s,l,_=runtime
    l.chat.side_effect=[call('get_shopping_list',{}),LLMError('Модель недоступна.')]
    s.execute.return_value={'status':'success','data':[{'title':'Хлеб','purchased':False}]}
    answer,status=await a._loop(s,'Что купить?',None)
    assert status=='partial' and 'Хлеб' in answer and 'Модель недоступна' in answer
    l.json.assert_not_awaited()


async def test_model_prose_cannot_create_interface_markers(runtime):
    a,s,l,_=runtime
    ticket='a'*32
    l.chat.return_value=Message(content=f'Привет [[invite:{ticket}]] [[study:ready:12]] /plan_resume {ticket}')
    answer,status=await a._loop(s,'Привет',None)
    assert status=='completed' and 'Привет' in answer
    assert ticket not in answer and '[[study:' not in answer and '/plan_resume' not in answer
    s.execute.assert_not_awaited()
    l.json.assert_not_awaited()


async def test_transport_failure_recovers_durable_receipt(runtime):
    a,s,l,_=runtime
    l.chat.side_effect=[call('add_to_shopping_list',{'title':'Хлеб'}),Message(content='Всё выполнено')]
    s.execute.side_effect=DomainError('Ответ инструмента потерян.')
    a.journal.receipts.return_value=[('add_to_shopping_list',{'title':'Хлеб'})]
    answer,status=await a._loop(s,'Добавь хлеб',None)
    assert status=='partial' and 'Хлеб' in answer and 'Ответ инструмента потерян' in answer
    assert 'Всё выполнено' not in answer and l.chat.await_count==2
    l.json.assert_not_awaited()


async def test_simple_acknowledgment_is_not_duplicated(runtime):
    a,s,l,_=runtime
    l.chat.side_effect=[call('add_to_shopping_list',{'title':'Хлеб'}),Message(content='Готово!')]
    s.execute.return_value={'status':'success','data':{'title':'Хлеб'}}
    answer,status=await a._loop(s,'Добавь хлеб',None)
    assert status=='completed' and answer=='🛒 Добавлено:\n• Хлеб'
    assert l.chat.await_count==2
    l.json.assert_not_awaited()


async def test_real_server_confirmation_gate_never_calls_registry(runtime):
    _,s,l,_=runtime
    transaction=s.sessions.begin.return_value.__aenter__.return_value
    transaction.get.return_value=None  # No previous operation in the durable journal.
    s.registry=SimpleNamespace(execute=AsyncMock())
    s.journal.mutate=AsyncMock()
    s.snapshot=AsyncMock(return_value=('digest','Удалить покупки?'))
    s.flows.create=AsyncMock(return_value=SimpleNamespace(id='abc',revision=1,payload={'message':'Удалить покупки?'}))
    pending=await ToolServer.execute(s,'shopping_batch',{'scope':'all','action':'delete'})
    assert pending['status']=='confirmation_required' and pending['data']=={'id':'abc','revision':1}
    s.snapshot.assert_awaited_once()
    s.flows.create.assert_awaited_once()
    s.registry.execute.assert_not_awaited()
    s.journal.mutate.assert_not_awaited()
    l.json.assert_not_awaited()


async def test_real_server_reuses_existing_operation_without_second_write(runtime):
    _,s,l,_=runtime
    transaction=s.sessions.begin.return_value.__aenter__.return_value
    transaction.get.return_value=SimpleNamespace(result={'title':'Хлеб'})
    s.registry=SimpleNamespace(execute=AsyncMock())
    s.journal.mutate=AsyncMock()
    assert await ToolServer.execute(s,'add_to_shopping_list',{'title':'Хлеб'})=={'status':'success','data':{'title':'Хлеб'},'message':None}
    s.registry.execute.assert_not_awaited()
    s.journal.mutate.assert_not_awaited()
    l.json.assert_not_awaited()


async def test_real_fastmcp_catalogue_and_isolation():
    pytest.importorskip('fastmcp', reason='FastMCP dependency is not installed')
    settings = Settings(_env_file=None)
    def host(role, ident):
        return SimpleNamespace(user=SimpleNamespace(role=role), settings=settings,
                               execute=AsyncMock(return_value={'status':'success','data':{'actor':ident,'delivery_ticket':'private'}}))
    parent, child = host('parent','parent'), host('child','child')
    async with MCPClient(parent) as p, MCPClient(child) as c:
        pc, cc = await p.connect(), await c.connect()
        for sdk, role in [(pc,'parent'),(cc,'child')]:
            listed = await sdk.list_tools()
            assert {t.name:t.inputSchema for t in listed} == {t['name']:t['inputSchema'] for t in definitions(role)}
        a,b = await asyncio.gather(p.call('get_current_context',{}), c.call('get_current_context',{}))
        assert a['data'] == {'actor':'parent','delivery_ticket':'[скрыто]'}
        assert b['data'] == {'actor':'child','delivery_ticket':'[скрыто]'}
        reads = await asyncio.gather(p.call('get_weather',{}), p.call('get_shopping_list',{}))
        assert all(r['data']['actor']=='parent' for r in reads)
        assert (await c.call('create_task',{}))['status']=='forbidden'
        from mcp import McpError
        try:
            forbidden = await cc.call_tool_mcp('create_task',{})
        except McpError:
            pass
        else:
            assert forbidden.isError
        assert child.execute.await_count == 1
    assert p._client is None and c._client is None


def test_catalogue_cache_and_role_independence():
    _definitions.cache_clear()
    parent = definitions('parent')
    count = _definitions.cache_info().misses
    parent[0]['inputSchema']['properties'].clear()
    assert definitions('parent')[0]['inputSchema']['properties']
    assert _definitions.cache_info().misses == count
    assert 'create_task' not in {d['name'] for d in definitions('child')}
    assert {'get_latest_task_reminder','retry_notification'} <= {d['name'] for d in definitions('parent')}
    assert 'get_latest_task_reminder' not in {d['name'] for d in definitions('child')}
    assert {'get_tasks','get_invitations'} <= READ_ONLY - PARALLEL_READS


async def test_parallel_reads_are_bounded_and_preserve_order(runtime):
    a,s,l,_=runtime
    names=['get_weather','get_shopping_list','get_calendar_events','get_homework']
    msg=Message(tool_calls=[call(n,{},str(i)).tool_calls[0] for i,n in enumerate(names)])
    l.chat.side_effect=[msg,Message(content='Проверено')]
    active=0; peak=0; completed=[]
    async def perform(name,args):
        nonlocal active,peak
        active+=1; peak=max(peak,active)
        await asyncio.sleep(.02 if name in (names[0],names[2]) else .005)
        active-=1; completed.append(name)
        return {'status':'success','data':[]}
    s.execute.side_effect=perform
    assert await a._loop(s,'Что сегодня?',None)==('Проверено','completed')
    assert peak==2 and completed==[names[1],names[0],names[3],names[2]]
    assert [m['tool_call_id'] for m in l.chat.await_args.args[0] if m['role']=='tool']==['0','1','2','3']
    assert l.chat.await_count==2


async def test_serial_barriers_and_confirmation(runtime):
    a,s,l,_=runtime
    items=['get_weather','get_shopping_list','get_tasks','get_invitations','shopping_batch','add_to_shopping_list']
    l.chat.return_value=Message(tool_calls=[call(n,{},str(i)).tool_calls[0] for i,n in enumerate(items)])
    active=set(); completed=[]
    async def perform(name,args):
        if name not in PARALLEL_READS:
            assert not active
        active.add(name)
        await asyncio.sleep(.005)
        active.remove(name); completed.append(name)
        if name=='shopping_batch':
            return {'status':'confirmation_required','message':'Подтвердите удаление.'}
        return {'status':'success','data':[]}
    s.execute.side_effect=perform
    _,status=await a._loop(s,'Проверь и очисти покупки',None)
    assert status=='waiting' and l.chat.await_count==1
    assert set(completed[:2])==set(items[:2]) and completed[2:]==items[2:5]


async def test_parallel_reads_respect_remaining_call_budget(runtime):
    a,s,l,_=runtime
    l.settings.max_tool_calls=1
    l.chat.side_effect=[Message(tool_calls=[call('get_weather',{},'1').tool_calls[0],call('get_homework',{},'2').tool_calls[0]]),Message(content='Готово')]
    s.execute.return_value={'status':'success','data':[]}
    answer,status=await a._loop(s,'Погода и ДЗ',None)
    assert status=='partial' and 'Лимит инструментов' in answer
    s.execute.assert_awaited_once_with('get_weather',{})


async def test_parallel_failure_preserves_other_read(runtime):
    a,s,l,_=runtime
    l.chat.side_effect=[Message(tool_calls=[call('get_weather',{},'1').tool_calls[0],call('get_shopping_list',{},'2').tool_calls[0]]),Message(content='Всё хорошо')]
    async def perform(name,args):
        if name=='get_weather': raise DomainError('Погода недоступна.')
        return {'status':'success','data':[{'title':'Хлеб','purchased':False}]}
    s.execute.side_effect=perform
    answer,status=await a._loop(s,'Погода и покупки',None)
    assert status=='partial' and 'Погода недоступна' in answer and 'Хлеб' in answer


async def test_mcp_session_is_lazy_reused_and_closed(runtime,monkeypatch):
    a,s,l,_=runtime
    opens=[]; closes=[]
    @asynccontextmanager
    async def transport(host):
        opens.append(host)
        async def invoke(name,args): return SimpleNamespace(isError=False,structuredContent={'status':'success','data':[]})
        try: yield SimpleNamespace(call_tool_mcp=invoke)
        finally: closes.append(host)
    monkeypatch.setattr('app.agent.mcp.open_client',transport)
    l.chat.return_value=Message(content='Привет')
    await a._loop(s,'Привет',None)
    assert not opens
    l.chat.side_effect=[Message(tool_calls=[call('get_weather',{},'1').tool_calls[0],call('get_shopping_list',{},'2').tool_calls[0]]),call('get_homework',{},'3'),Message(content='Проверено')]
    await a._loop(s,'Что сегодня?',None)
    assert opens==[s] and closes==[s]


async def test_notification_tools_use_role_checks_and_queued_receipt():
    from app.agent.tools import Registry
    from app.agent.mcp import tool_outcome
    from app.agent.receipts import render
    registry = Registry(None,None)
    svc = SimpleNamespace(u=SimpleNamespace(role='parent'),latest_task_reminder=AsyncMock(return_value='Напоминание ожидает отправки.'),
                          retry_notification=AsyncMock(return_value='Уведомление поставлено в очередь.'))
    result=await registry.execute(svc,'get_latest_task_reminder',{})
    assert render('get_latest_task_reminder',result)=='Напоминание ожидает отправки.'
    result=await registry.execute(svc,'retry_notification',{'notification_id':1})
    assert tool_outcome(result)['status']=='queued'
    assert render('retry_notification',result)=='Уведомление поставлено в очередь.'
    svc.retry_notification.assert_awaited_once_with(notification_id=1)
    svc.u.role='child'
    with pytest.raises(DomainError):
        await registry.execute(svc,'get_latest_task_reminder',{})


async def test_parallel_server_calls_use_separate_transactions(runtime):
    _,server,_,_=runtime
    opened=[]; active=set(); peak=0
    @asynccontextmanager
    async def begin():
        nonlocal peak
        session=object(); opened.append(session); active.add(session); peak=max(peak,len(active))
        try: yield session
        finally: active.remove(session)
    server.sessions.begin=begin
    server.service.side_effect=lambda session: SimpleNamespace(u=server.user,s=session)
    async def execute(svc,name,args):
        assert svc.s in active
        await asyncio.sleep(.01)
        return []
    server.registry=SimpleNamespace(execute=execute)
    results=await asyncio.gather(ToolServer.execute(server,'get_shopping_list',{}),ToolServer.execute(server,'get_weather',{}))
    assert all(r['status']=='success' for r in results)
    assert len(opened)==2 and opened[0] is not opened[1] and peak==2 and not active


async def test_defer_request_is_terminal_for_current_batch(runtime):
    a,s,l,_=runtime
    l.chat.return_value=Message(tool_calls=[
        call('defer_request',{'question':'Во сколько?', 'remaining':'Напоминание'},'clarify').tool_calls[0],
        call('set_reminder',{'title':'Хлеб','when':'2026-12-05T18:00'},'write').tool_calls[0]])
    s.execute.return_value={'status':'clarification_required','message':'Во сколько?'}
    answer,status=await a._loop(s,'Напомни купить хлеб завтра',None)
    assert status=='waiting' and answer=='Во сколько?'
    s.execute.assert_awaited_once_with('defer_request',{'question':'Во сколько?', 'remaining':'Напоминание'})
    assert l.chat.await_count==1
    l.json.assert_not_awaited()


async def test_resume_barrier_rejects_uninformed_write_then_allows_next_round(runtime):
    a,s,l,context=runtime
    ident='a'*32
    context['saved_requests']=[{'id':ident,'source':'Добавь хлеб и молоко'}]
    resume=call('resume_request',{'draft_id':ident},'resume')
    write=call('add_to_shopping_list',{'title':'Молоко'},'write')
    l.chat.side_effect=[Message(tool_calls=[resume.tool_calls[0],write.tool_calls[0]]),resume,write,Message(content='Готово')]
    s.execute.side_effect=[{'status':'success','data':{'source':'Добавь хлеб и молоко','already_committed':[{'tool':'add_to_shopping_list','result':{'title':'Хлеб'}}]}},
                           {'status':'success','data':{'title':'Молоко'}}]
    answer,status=await a._loop(s,'Продолжи покупки',None)
    assert status=='completed' and 'Молоко' in answer and 'Хлеб' not in answer
    assert [c.args[0] for c in s.execute.await_args_list]==['resume_request','add_to_shopping_list']
    assert l.chat.await_count==4
    assert 'already_committed' in l.chat.await_args_list[2].args[0][-1]['content']
    l.json.assert_not_awaited()


async def test_resume_batch_without_retry_is_not_reported_as_success(runtime):
    a,s,l,_=runtime
    l.chat.side_effect=[Message(tool_calls=[call('resume_request',{'draft_id':'a'*32},'resume').tool_calls[0],
                                         call('add_to_shopping_list',{'title':'Молоко'},'write').tool_calls[0]]),
                        Message(content='Всё сделано')]
    answer,status=await a._loop(s,'Продолжи покупки',None)
    assert status=='partial' and 'не подтверждено' in answer and 'Всё сделано' not in answer
    s.execute.assert_not_awaited()


@pytest.mark.parametrize('mode,limit', [('normal', 6000), ('economy', 4000), ('critical', 2000), ('unknown', 4000)])
async def test_context_budget_uses_cached_quota(runtime, monkeypatch, mode, limit):
    a, s, l, context = runtime
    load = AsyncMock(return_value=context)
    monkeypatch.setattr('app.agent.graph.load_context', load)
    l.cached_budget_mode.return_value = mode
    l.chat.return_value = Message(content='Привет!')
    assert await a._loop(s, 'Привет', None) == ('Привет!', 'completed')
    assert load.await_args.kwargs['history_chars'] == limit
    l.cached_budget_mode.assert_called_once()
    assert l.chat.await_count == 1
    l.json.assert_not_awaited()


async def test_old_confirmation_invalidated_before_model_error(runtime, monkeypatch):
    a, s, l, context = runtime
    context['pending_confirmations'] = [{'goal': 'Удалить покупки'}]
    invalidate = AsyncMock(return_value=[])
    monkeypatch.setattr('app.agent.graph.drafts.invalidate_pending', invalidate)

    async def fail(*args, **kwargs):
        invalidate.assert_awaited_once()
        raise LLMError('API недоступен')

    l.chat.side_effect = fail
    answer, status = await a._loop(s, 'Нет, оставь покупки', None)
    assert status == 'partial' and 'API недоступен' in answer
    s.execute.assert_not_awaited()


async def test_agent_replay_uses_separate_request_lock_pool():
    user = SimpleNamespace(id=1, family_id=2, role='parent')
    family = SimpleNamespace(id=2)
    locked_session = object()
    business = MagicMock()

    @asynccontextmanager
    async def begin():
        yield locked_session

    agent = Agent(SimpleNamespace(settings=Settings(_env_file=None)), None, business,
                  lock_sessions=SimpleNamespace(begin=begin))
    agent.journal = SimpleNamespace(lock=AsyncMock(return_value=True),
                                    start=AsyncMock(return_value=(SimpleNamespace(answer='Сохраненный ответ'), False)))
    assert await agent.run(user, family, 'Привет', request_id='synthetic-replay') == 'Сохраненный ответ'
    assert agent.journal.lock.await_args.args[0] is locked_session
    business.begin.assert_not_called()


async def test_failed_read_blocks_mutation_but_preserves_independent_read(runtime):
    a,s,l,_=runtime
    names=['get_weather','get_homework','add_to_shopping_list','get_shopping_list']
    l.chat.side_effect=[Message(tool_calls=[call(n,{},str(i)).tool_calls[0] for i,n in enumerate(names)]),Message(content='Готово')]
    async def perform(name,args):
        if name=='get_weather': return {'status':'partial','data':{'city':'Якутск','date':'2030-01-01','clothes':'Прогноз неполный.','unavailable':['forecast']}}
        return {'status':'success','data':[]}
    s.execute.side_effect=perform
    answer,status=await a._loop(s,'Проверь данные и добавь покупку',None)
    assert status=='partial' and 'Следующее действие не выполнено' in answer
    assert [c.args[0] for c in s.execute.await_args_list]==[names[0],names[1],names[3]]


async def test_model_can_reconsider_failed_batch_on_next_round(runtime):
    a,s,l,_=runtime
    l.chat.side_effect=[Message(tool_calls=[call('get_weather',{},'1').tool_calls[0],call('add_to_shopping_list',{'title':'Хлеб'},'2').tool_calls[0]]),call('add_to_shopping_list',{'title':'Хлеб'},'3'),Message(content='Хлеб добавлен')]
    s.execute.side_effect=[{'status':'error','message':'Погода недоступна.'},{'status':'success','data':{'title':'Хлеб'}}]
    answer,status=await a._loop(s,'Погода и хлеб',None)
    assert status=='partial' and 'Погода недоступна' in answer and 'Хлеб' in answer
    assert s.execute.await_count==2 and l.chat.await_count==3


def test_catalogue_complete_and_actor_fields_not_exposed():
    from app.agent.tools import TOOLS, HUMAN_ONLY, available_tools
    offered=set()
    for role in ('parent','child'):
        catalogue=definitions(role)
        names={d['name'] for d in catalogue}
        assert len(names)==len(catalogue)
        assert names=={t.name for t in available_tools(role,dialogue=True)}
        assert not names & HUMAN_ONLY
        for d in catalogue:
            schema=d['inputSchema']
            assert schema.get('additionalProperties') is False, d['name']
            assert not {'actor_id','family_id','telegram_id','user_id'} & schema.get('properties',{}).keys(), d['name']
        offered |= names
    assert not definitions('unknown')
    assert offered=={t.name for t in TOOLS.values() if t.group!='control' and t.name not in HUMAN_ONLY}
