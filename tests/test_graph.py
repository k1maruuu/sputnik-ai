"""LangGraph tests use mocked transport/database; actual LangGraph must be installed."""
import pytest
pytest.importorskip('langgraph')
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from app.agent.graph import Agent
from app.agent.tools import TOOLS
from app.config import Settings
from app.integrations.llm import Message, LLMError


def call(name,args,id='call1'):
    return Message(content=None,tool_calls=[{'id':id,'function':{'name':name,'arguments':json.dumps(args)}}])


def setup(role='parent',verified=True):
    settings=Settings(_env_file=None,router_tools_verified=verified)
    user=SimpleNamespace(id=1,family_id=2,role=role,grade=6)
    family=SimpleNamespace(id=2,timezone='Asia/Yakutsk',city='Якутск')
    llm=SimpleNamespace(settings=settings,json=AsyncMock(),chat=AsyncMock(),budget_mode=AsyncMock(return_value="normal"))
    sessions=MagicMock(); db=MagicMock(); db.get=AsyncMock(side_effect=lambda m,i: user if i==1 else family)
    sessions.begin.return_value.__aenter__.return_value=db
    registry=SimpleNamespace(execute=AsyncMock())
    agent=Agent(llm,registry,sessions)
    receipts=[]
    async def mutate(s,rid,name,args,execute):
        result=await execute(); receipts.append((name,result)); return result
    agent.journal=SimpleNamespace(receipts=AsyncMock(side_effect=lambda rid:receipts.copy()),mutate=AsyncMock(side_effect=mutate),find=AsyncMock(return_value=None))
    async def preflight(svc,name,args,forced=None,query='',small_tutor=False,source=''):
        return None,TOOLS[name].schema.model_validate(args).model_dump(mode='json')
    agent.flows=SimpleNamespace(prepare=AsyncMock(side_effect=preflight),waiting_parent=AsyncMock())
    details={'agents':[],'tool_calls':0}
    return agent,user,family,llm,registry,details


@pytest.mark.parametrize('text',['Привет','прив','Добрый вечер!'])
async def test_no_tools_answer(text):
    a,u,f,l,r,d=setup('child')
    l.json.return_value={'groups':[],'complexity':'simple','needs_tools':False}
    l.chat.return_value=Message(content='Привет!')
    answer,status=await a._run_graph(u,f,text,[],'rid',[],d)
    assert answer=='Привет!' and status=='completed'
    l.json.assert_not_awaited(); l.chat.assert_not_awaited()


async def test_missing_tool_does_not_claim_success():
    a,u,f,l,r,d=setup()
    l.json.return_value={'groups':['family'],'complexity':'simple','needs_tools':True,'goals':['add_to_shopping_list']}
    l.chat.return_value=Message(content='Всё сохранено')
    answer,status=await a._run_graph(u,f,'Добавь яблоки в покупки',[],'rid',[],d)
    assert status=='failed' and 'Не понял, чем помочь' in answer
    r.execute.assert_not_awaited()


async def test_conversation_needs_only_one_model_call():
    a,u,f,l,r,d=setup('child')
    l.json.return_value={'groups':[],'complexity':'simple','needs_tools':False,
                         'reply':'Здорово! Какой урок тебе больше всего нравится?'}
    answer,status=await a._run_graph(u,f,'Я завтра иду в школу',[],'rid',[],d)
    assert status=='completed' and answer==l.json.return_value['reply']
    assert 'reply' not in d['route']
    l.json.assert_awaited_once()
    l.chat.assert_not_awaited()
    r.execute.assert_not_awaited()


async def test_conversation_route_without_reply_still_has_no_tools():
    a,u,f,l,r,d=setup()
    l.json.return_value={'groups':[],'complexity':'simple','needs_tools':False}
    l.chat.return_value=Message(content='Да, слушаю.')
    answer,status=await a._run_graph(u,f,'Ты тут?',[],'rid',[],d)
    assert status=='completed' and answer=='Да, слушаю.'
    assert l.chat.await_args.kwargs['tools']==[]
    r.execute.assert_not_awaited()


async def test_invalid_route_does_not_open_tools():
    a,u,f,l,r,d=setup()
    l.json.return_value={'groups':['family'],'complexity':'simple','needs_tools':False}
    answer,status=await a._run_graph(u,f,'Я люблю готовить',[],'rid',[],d)
    assert status=='failed' and 'Можете сказать чуть иначе?' in answer
    l.chat.assert_not_awaited()
    r.execute.assert_not_awaited()


async def test_medium_calendar_full_loop_even_when_small_verified():
    a,u,f,l,r,d=setup()
    l.json.return_value={'groups':['calendar'],'complexity':'simple','needs_tools':True,'goals':['get_calendar_events']}
    l.chat.side_effect=[call('get_calendar_events',{'day':'2026-12-01'}),Message(content='Событий нет')]
    r.execute.return_value=[]
    answer,status=await a._run_graph(u,f,'Календарь на завтра',[],'rid',[],d)
    assert answer=='Событий нет' and status=='completed'
    assert all(c.kwargs['model']==l.settings.agent_model for c in l.chat.call_args_list)
    assert l.chat.call_args.args[0][-1]['role']=='tool'


async def test_weather_only_small_and_restricted_tools():
    a,u,f,l,r,d=setup()
    l.chat.return_value=call('get_weather',{'day':'2026-12-01'})
    r.execute.return_value={'city':'Якутск','date':'2026-12-01','min_c':-20,'max_c':-15,'clothes':'Шапка','source':'Open-Meteo'}
    answer,status=await a._run_graph(u,f,'Какая погода завтра?',[],'rid',[],d)
    assert status=='completed' and 'Шапка' in answer
    l.json.assert_not_awaited()
    assert l.chat.await_count==1 and l.chat.await_args.kwargs['model']==l.settings.router_model
    assert {t['function']['name'] for t in l.chat.await_args.kwargs['tools']}=={'get_weather'}
    assert r.execute.await_count==1
    from datetime import datetime,timedelta
    from zoneinfo import ZoneInfo
    assert r.execute.await_args.args[2]['day']==str(datetime.now(ZoneInfo(f.timezone)).date()+timedelta(days=1))


async def test_small_falls_back_before_any_mutation():
    a,u,f,l,r,d=setup()
    l.chat.side_effect=[call('create_calendar_event',{'bad':'value'}),call('get_weather',{})]
    r.execute.return_value={'city':'Якутск','date':'2026-12-01','min_c':-20,'max_c':-15,'clothes':'Шапка','source':'Open-Meteo'}
    answer,status=await a._run_graph(u,f,'Погода',[],'rid',[],d)
    assert status=='completed' and r.execute.await_count==1
    assert [c.kwargs['model'] for c in l.chat.call_args_list]==[l.settings.router_model,l.settings.agent_model]


async def test_unknown_tool_keeps_user_message_actionable():
    a,u,f,l,r,d=setup()
    l.json.return_value={'groups':['family'],'complexity':'simple','needs_tools':True,'goals':['get_shopping_list']}
    l.chat.return_value=call('unknown_tool',{})
    with pytest.raises(LLMError,match='откройте «Помощь»'):
        await a._run_graph(u,f,'Покажи список покупок',[],'rid',[],d)
    r.execute.assert_not_awaited()


async def test_parent_tool_explains_who_can_help_child():
    a,u,f,l,r,d=setup('child')
    l.json.return_value={'groups':['family'],'complexity':'simple','needs_tools':True,'goals':['get_tasks']}
    l.chat.return_value=call('get_reports',{})
    with pytest.raises(LLMError,match='обратиться к родителю'):
        await a._run_graph(u,f,'Покажи родительский отчёт',[],'rid',[],d)
    r.execute.assert_not_awaited()


@pytest.mark.parametrize('reply,expected',[
    ('Возьмите бананы. Их ещё не купили.','Возьмите бананы. Их ещё не купили.'),
    ('','Нужно купить:\n• Бананы'),
])
async def test_shopping_uses_model_answer_and_keeps_factual_fallback(reply,expected):
    a,u,f,l,r,d=setup()
    l.json.return_value={'groups':['family'],'complexity':'simple','needs_tools':True,'goals':['get_shopping_list']}
    l.chat.side_effect=[call('get_shopping_list',{}),Message(content=reply)]
    r.execute.return_value=[{'id':6,'title':'Бананы','purchased':False}]
    answer,status=await a._run_graph(u,f,'Что купить?',[],'rid',[],d)
    assert status=='completed' and answer==expected
    assert all(c.kwargs['model']==l.settings.agent_model for c in l.chat.call_args_list)


async def test_supervisor_passes_results_between_specialists():
    a,u,f,l,r,d=setup()
    l.json.side_effect=[{'groups':['calendar','family'],'complexity':'complex','needs_tools':True,'goals':['get_diary_schedule', 'create_task'],'workflow':'dependent'},
        {'group':'calendar','instruction':'получи расписание','complexity':'simple'},
        {'group':'family','instruction':'создай поручение после уроков','complexity':'simple'},
        {'group':'finish','instruction':'Готово'}]
    l.chat.side_effect=[call('get_diary_schedule',{'day':'2026-12-01'}),Message(content='Урок заканчивается в 12:00'),
        call('create_task',{'description':'Тест','day':'2026-12-01','clock':'13:00'},'call2'),Message(content='Готово')]
    r.execute.side_effect=[[{'title':'урок','time':'12:00'}],{'task_id':42,'description':'Тест'}]
    answer,status=await a._run_graph(u,f,'Создай поручение после уроков',[],'rid',[],d)
    assert status=='completed' and 'Поручение создано' in answer and '«Тест»' in answer
    assert d['agents']==['calendar','family'] and len(d['handoffs'])==2
    assert '12:00' in l.json.call_args_list[2].args[0][-1]['content']


async def test_partial_failure_does_not_claim_success():
    from app.domain.services import DomainError
    a,u,f,l,r,d=setup()
    l.json.return_value={'groups':['family'],'complexity':'complex','needs_tools':True,'goals':['create_task']}
    l.chat.side_effect=[call('create_task',{'description':'А','day':'2026-12-01','clock':'13:00'}),
        call('create_task',{'description':'Б','day':'2026-12-01','clock':'14:00'},'call2'),Message(content='Все создано')]
    r.execute.side_effect=[{'task_id':42,'description':'А'},DomainError('Нет доступа')]
    answer,status=await a._run_graph(u,f,'Два поручения',[],'rid',[],d)
    assert status=='partial' and 'Поручение создано' in answer and 'Нет доступа' in answer and 'Все создано' not in answer


@pytest.mark.parametrize('workflow',['independent_reads','dependent'])
async def test_cross_domain_reads_use_one_loop_without_write_tools(workflow):
    import asyncio
    a,u,f,l,r,d=setup()
    l.json.return_value={'groups':['calendar','family'],'complexity':'complex','needs_tools':True,'goals':['get_calendar_events', 'get_shopping_list'],'workflow':workflow,
        'steps':[{'request':'События','goals':['get_calendar_events']},{'request':'покупки','goals':['get_shopping_list']}]}
    first=Message(tool_calls=[*call('get_calendar_events',{'day':'2026-12-01'}).tool_calls,*call('get_shopping_list',{},'call2').tool_calls])
    l.chat.side_effect=[first,Message(content='Сводка')]
    entered=0; both=asyncio.Event()
    async def execute(*args):
        nonlocal entered
        entered+=1
        if entered==2: both.set()
        await asyncio.wait_for(both.wait(),1)
        return []
    r.execute.side_effect=execute
    answer,status=await a._run_graph(u,f,'События и покупки',[],'rid',[],d)
    assert answer=='Сводка' and status=='completed'
    assert r.execute.await_count==2
    l.json.assert_awaited_once()
    defs=l.chat.call_args_list[0].kwargs['tools']
    assert 'create_task' not in [t['function']['name'] for t in defs]


async def test_read_tools_can_cover_a_part_of_the_question_missed_by_the_router():
    a,u,f,l,r,d=setup()
    l.json.return_value={'groups':['family'],'complexity':'simple','needs_tools':True,'goals':['get_children']}
    l.chat.side_effect=[
        call('get_family_members',{}),
        call('get_calendar_events',{'day':'2026-12-01'},'calendar'),
        Message(content='Анна, у вас роль родителя. В Спутнике с вами Саша, а на завтра записана прогулка.'),
    ]
    r.execute.side_effect=[{'you':{'label':'Анна','role':'parent'},
                            'members':[{'label':'Саша','role':'child','grade':6}]},
                           [{'title':'прогулка','time':'2026-12-01T12:00'}]]
    answer,status=await a._run_graph(u,f,'Кто в моей семье, кто я и какие планы на завтра?',[],'rid',[],d)
    assert status=='completed' and all(x in answer for x in ('Анна','родителя','Саша','прогулка'))
    assert 'Саша' in l.chat.await_args.args[0][-3]['content']
    defs={tool['function']['name'] for tool in l.chat.await_args.kwargs['tools']}
    assert {'get_family_members','get_calendar_events'}<=defs
    assert 'create_task' not in defs


async def test_mixed_read_write_requires_a_new_tool_round():
    a,u,f,l,r,d=setup()
    l.json.return_value={'groups':['family'],'complexity':'complex','needs_tools':True,'goals':['create_task']}
    read=call('get_children',{})
    write=call('create_task',{'description':'Тест','day':'2026-12-01','clock':'13:00'},'write1')
    first=Message(tool_calls=[*read.tool_calls,*write.tool_calls])
    corrected=call('create_task',{'description':'Тест','day':'2026-12-01','clock':'13:00','child_id':'demo'},'write2')
    l.chat.side_effect=[first,corrected,Message(content='Готово')]
    r.execute.side_effect=[[{'id':'demo','label':'Школьник 1'}],{'task_id':42,'description':'Тест'}]
    answer,status=await a._run_graph(u,f,'Назначь поручение',[],'rid',[],d)
    assert status=='completed' and 'Поручение создано' in answer and r.execute.await_count==2
    assert 'deferred' in l.chat.call_args_list[1].args[0][-1]['content']


async def test_tutor_receipt_skips_redundant_final_model():
    a,u,f,l,r,d=setup('child')
    l.json.return_value={'groups':['tutor'],'complexity':'simple','needs_tools':True,'goals':['explain_homework_topic']}
    l.chat.return_value=call('explain_homework_topic',{'topic':'Дроби'})
    r.execute.return_value={'session_id':42,'explanation':'Части целого','questions':['Что такое 1/2?','Что такое 1/4?']}
    answer,status=await a._run_graph(u,f,'Объясни дроби',[],'rid',[],d)
    assert status=='completed' and 'Части целого' in answer and '42' in answer
    assert l.chat.await_count==1


async def test_exhausted_does_not_route_or_invoke_tools():
    a,u,f,l,r,d=setup()
    l.budget_mode.return_value='exhausted'
    answer,status=await a._run_graph(u,f,'Создай поручение',[],'rid',[],d)
    assert status=='failed' and '«Поручения»' in answer
    l.json.assert_not_awaited(); l.chat.assert_not_awaited(); r.execute.assert_not_awaited()


async def test_graph_stops_on_missing_slot_without_escalation_or_write():
    a,u,f,l,r,d=setup()
    l.json.return_value={'groups':['family'],'complexity':'simple','needs_tools':True,'goals':['create_task']}
    l.chat.return_value=call('create_task',{'description':'Тест'})
    a.flows.prepare.side_effect=None
    a.flows.prepare.return_value=({'flow_status':'clarification_required','flow_id':'f','message':'На какую дату?'},None)
    answer,status=await a._run_graph(u,f,'Назначь поручение',[],'rid',[],d)
    assert status=='waiting' and 'На какую дату?' in answer and 'Поручение создано' not in answer
    assert l.chat.await_count==1 and r.execute.await_count==0
    assert a.flows.prepare.await_args.args[1:3]==('create_task',{'description':'Тест'})


async def test_graph_explicit_clarification_uses_target_and_stops_other_writes():
    a,u,f,l,r,d=setup()
    l.json.return_value={'groups':['family'],'complexity':'simple','needs_tools':True,'goals':['mark_task_done', 'add_to_shopping_list']}
    first=call('request_clarification',{'target':'mark_task_done','arguments':{},'field':'oid','query':'посуду'})
    u.role='child'
    l.chat.return_value=Message(tool_calls=[*first.tool_calls,*call('add_to_shopping_list',{'title':'Хлеб'},'c2').tool_calls])
    a.flows.prepare.side_effect=None
    a.flows.prepare.return_value=({'flow_status':'clarification_required','flow_id':'f','message':'Выберите поручение'},None)
    answer,status=await a._run_graph(u,f,'Отметь посуду и добавь хлеб',[],'rid',[],d)
    assert status=='waiting' and 'Выберите поручение' in answer
    assert a.flows.prepare.await_args.args[1:]==('mark_task_done',{},'oid','посуду')
    r.execute.assert_not_awaited()


async def test_graph_parent_approval_is_waiting_not_success():
    a,u,f,l,r,d=setup('child')
    l.json.return_value={'groups':['calendar'],'complexity':'simple','needs_tools':True,'goals':['change_calendar_event']}
    l.chat.return_value=call('change_calendar_event',{'event_id':12,'action':'move','new_time':'2030-01-02T18:00'})
    r.execute.return_value={'pending_approval':7}
    answer,status=await a._run_graph(u,f,'Перенеси событие',[],'rid',[],d)
    assert status=='waiting' and 'пока не изменено' in answer
    a.flows.waiting_parent.assert_awaited_once()
    assert l.chat.await_count==1


async def test_stage7_route_restricts_dependent_write_and_uses_receipt():
    a,u,f,l,r,d=setup()
    l.json.return_value={'groups':['family'],'complexity':'complex','needs_tools':True,'scenario':'after_school'}
    l.chat.return_value=call('create_task_after_school',{'day':'2026-12-03','description':'Убраться','offset_minutes':60})
    r.execute.return_value={'task_id':42,'time':'2026-12-03T13:45:00+09:00','reminder_minutes':15}
    answer,status=await a._run_graph(u,f,'Поручи уборку через час после уроков завтра',[],'rid',[],d)
    assert status=='completed' and '13:45' in answer and '15' in answer
    assert l.chat.await_count==1 and r.execute.await_count==1
    names={x['function']['name'] for x in l.chat.await_args.kwargs['tools']}
    assert names=={'create_task_after_school','get_children','request_clarification'}


async def test_school_plan_data_is_available_to_the_model_for_synthesis():
    agent, user, family, llm, registry, trace = setup('child')
    llm.json.return_value = {'groups': ['family'], 'complexity': 'complex', 'needs_tools': True, 'scenario': 'school_plan'}
    llm.chat.side_effect = [call('get_school_plan', {'day': '2026-12-03'}),
                            Message(content='На 3 декабря в расписании пока пусто.')]
    registry.execute.return_value = {
        'day': '2026-12-03', 'children': [], 'family_events': [], 'weather': None, 'unavailable': [],
    }
    answer, status = await agent._run_graph(user, family, 'План на день', [], 'rid', [], trace)
    assert status == 'completed' and answer == 'На 3 декабря в расписании пока пусто.'
    assert llm.chat.await_count == 2 and '2026-12-03' in llm.chat.await_args.args[0][-1]['content']


async def test_stage7_partial_plan_blocks_following_write():
    a,u,f,l,r,d=setup()
    l.json.return_value={'groups':['family'],'complexity':'complex','needs_tools':True,'goals':['get_school_plan', 'create_task']}
    l.chat.side_effect=[call('get_school_plan',{'day':'2026-12-03'}),call('create_task',{'description':'Тест','day':'2026-12-03','clock':'10:00'},'call2'),Message(content='Всё выполнено')]
    r.execute.return_value={'day':'2026-12-03','children':[],'family_events':[],'weather':None,'unavailable':['Погода']}
    answer,status=await a._run_graph(u,f,'Составь план и поручение по результату',[],'rid',[],d)
    assert status=='partial' and 'План неполный' in answer and 'Всё выполнено' not in answer
    assert r.execute.await_count==1


async def test_task_goal_hides_auxiliary_children_and_keeps_reminder_when_clarifying():
    a,u,f,l,r,d=setup()
    l.json.return_value={'groups':['family'],'complexity':'complex','needs_tools':True,
                         'goals':['create_task'],'remind_assignee':True}
    l.chat.side_effect=[call('get_children',{}), call('request_clarification',{
        'target':'create_task','arguments':{'description':'Сделать ДЗ по математике','day':'2026-12-05','child_id':'vasya'},
        'field':'clock'},'c2')]
    r.execute.return_value=[{'id':'vasya','label':'Вася'}]
    async def preflight(svc,name,args,forced=None,query='',small_tutor=False,source=''):
        if name=='create_task':
            assert args['reminder']==15 and forced=='clock'
            return {'flow_status':'clarification_required','message':'К какому времени выполнить поручение?'},None
        return None,args
    a.flows.prepare.side_effect=preflight
    answer,status=await a._run_graph(u,f,'Надо Васе сделать ДЗ по математике к завтрашнему дню, напомни ему',[],'rid',[],d)
    assert status=='waiting' and 'К какому времени' in answer and 'Школьники:' not in answer
    names={x['function']['name'] for x in l.chat.call_args_list[0].kwargs['tools']}
    assert names=={'get_children','create_task','request_clarification'}
    assert r.execute.await_count==1


async def test_goal_blocks_unrelated_school_plan():
    a,u,f,l,r,d=setup()
    l.json.return_value={'groups':['family'],'complexity':'complex','needs_tools':True,'goals':['create_task']}
    l.chat.return_value=call('get_school_plan',{'day':'2026-12-05'})
    with pytest.raises(LLMError):
        await a._run_graph(u,f,'Назначь поручение',[],'rid',[],d)
    r.execute.assert_not_awaited()


async def test_uncertain_intent_asks_one_question_before_opening_tools():
    a,u,f,l,r,d=setup()
    l.json.return_value={'groups':[],'complexity':'simple','needs_tools':False,'question':'Напомнить вам или школьнику?'}
    answer,status=await a._run_graph(u,f,'напомни сделать дз Васи',[],'rid',[],d)
    assert answer=='Напомнить вам или школьнику?' and status=='waiting'
    l.chat.assert_not_awaited()
    r.execute.assert_not_awaited()


async def test_router_retries_invalid_json_with_eight_recent_turns():
    a,u,f,l,r,d=setup()
    l.json.side_effect=[{}, {'groups':[],'complexity':'simple','needs_tools':False,'reply':'Да, ты говорил про шахматы.'}]
    history=[message for i in range(8) for message in (
        {'role':'user','content':'Люблю шахматы' if i==0 else f'Реплика {i}'},
        {'role':'assistant','content':'Понял.'},
    )]
    answer,status=await a._run_graph(u,f,'Что я люблю?',history,'rid',[],d)
    assert status=='completed' and 'шахматы' in answer
    assert l.json.await_count==2
    assert all(call.args[0][1:-1]==history for call in l.json.await_args_list)
    r.execute.assert_not_awaited()


async def test_invitation_goal_routes_and_returns_delivery_ticket_not_bearer_code():
    a,u,f,l,r,d=setup()
    l.json.return_value={'groups':['family'],'complexity':'simple','needs_tools':True,'goals':['create_invitation']}
    l.chat.side_effect=[call('create_invitation',{'invite_role':'child'}),Message(content='Приглашение готово')]
    r.execute.return_value={'delivery_ticket':'a'*32,'role':'child'}
    answer,status=await a._run_graph(u,f,'давай добавим ребенка',[],'rid',[],d)
    assert status=='completed' and '[[invite:'+'a'*32+']]' in answer
    assert r.execute.await_count==1 and r.execute.await_args.args[2]=={'invite_role':'child'}
    assert {x['function']['name'] for x in l.chat.call_args_list[0].kwargs['tools']}=={'create_invitation','request_clarification'}


@pytest.mark.parametrize('second_status,expected',[('completed','completed'),('waiting','waiting'),('failed','partial')])
async def test_graph_runs_verbatim_second_request_after_durable_first_receipt(second_status,expected):
    a,u,f,l,r,d=setup()
    a.journal.lock=AsyncMock(return_value=True)
    a.journal.start=AsyncMock(return_value=(SimpleNamespace(answer=None),True))
    a.journal.finish=AsyncMock()
    a.flows.intercept=AsyncMock(return_value={'message':'Поручение создано','final_status':'completed','next_request':'добавь молоко'})
    a._run_graph=AsyncMock(return_value=('Результат второй просьбы',second_status))
    answer=await a.run(u,f,'к 18:00, добавь молоко',[],request_id='mixed')
    assert answer=='Поручение создано\n\nРезультат второй просьбы'
    assert a._run_graph.await_args.args[2:4]==('добавь молоко',[])
    assert a.journal.finish.await_args.args[2]==expected
