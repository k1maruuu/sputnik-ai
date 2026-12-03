from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from pydantic import ValidationError
from app.agent.router import Route, classify, next_agent, elementary_weather
from app.agent.orchestrator import choose_model, can_parallel, receipt_answer
from app.integrations.llm import LLMError
from app.config import Settings

@pytest.mark.parametrize('group',['family','calendar'])
def test_non_weather_tools_always_medium(group):
    route=Route(groups=[group],complexity='simple',needs_tools=True)
    config=Settings(_env_file=None,router_tools_verified=False)
    assert choose_model(config,route)==config.agent_model
    config.router_tools_verified=True
    assert choose_model(config,route)==config.agent_model


@pytest.mark.parametrize('text',['Погода','Какая погода сегодня?','Какая будет погода завтра?', 'Покажи погоду завтра'])
def test_elementary_weather_only_if_verified(text):
    route=Route(groups=['calendar'],complexity='simple',needs_tools=True)
    config=Settings(_env_file=None,router_tools_verified=False)
    assert elementary_weather(text)
    assert choose_model(config,route,text)==config.agent_model
    config.router_tools_verified=True
    assert choose_model(config,route,text)==config.router_model

@pytest.mark.parametrize('text',['Погода и расписание завтра','Напомни про погоду','Какая погода завтра и что купить?', 'Покажи покупки', 'Что взять в школу?'])
def test_other_requests_never_use_small(text):
    config=Settings(_env_file=None,router_tools_verified=True,tutor_small_verified=True)
    route=Route(groups=['calendar'],complexity='simple',needs_tools=True)
    assert not elementary_weather(text)
    assert choose_model(config,route,text)==config.agent_model


def test_complex_and_tutor_controller_use_medium():
    config=Settings(_env_file=None,router_tools_verified=True)
    for route in [Route(groups=['family','calendar'],complexity='simple',needs_tools=True),Route(groups=['tutor'],complexity='simple',needs_tools=True),Route(groups=['calendar'],complexity='complex',needs_tools=True),None]:
        assert choose_model(config,route)==config.agent_model


@pytest.mark.parametrize('groups,needs_tools',[(['calendar','calendar'],True),(['unknown'],True),([],True),(['family'],False)])
def test_invalid_routes(groups,needs_tools):
    with pytest.raises(ValidationError): Route(groups=groups,complexity='simple',needs_tools=needs_tools)


async def test_router_fallback_and_auth_failure():
    llm=SimpleNamespace(settings=Settings(_env_file=None),json=AsyncMock(return_value={'groups':['invalid']}))
    assert await classify(llm,[],'child') is None
    assert llm.json.await_args.args[1]==llm.settings.agent_model
    llm.json.side_effect=LLMError('bad format',fallback=True)
    assert await classify(llm,[],'child') is None
    llm.json.side_effect=LLMError('auth')
    with pytest.raises(LLMError): await classify(llm,[],'child')


async def test_supervisor_cannot_select_unapproved_group():
    llm=SimpleNamespace(settings=Settings(_env_file=None),json=AsyncMock(return_value={'group':'tutor','instruction':'x'}))
    assert await next_agent(llm,['family','calendar'],[],[],[]) is None


def test_tool_route_cannot_claim_success_in_reply():
    with pytest.raises(ValidationError):
        Route(groups=['family'],complexity='simple',needs_tools=True,reply='Покупка добавлена.')


async def test_tutor_only_route_for_parent_explains_role_without_tools():
    llm=SimpleNamespace(settings=Settings(_env_file=None),json=AsyncMock(
        return_value={'groups':['tutor'],'complexity':'simple','needs_tools':True}))
    route=await classify(llm,[],'parent')
    assert not route.needs_tools and route.groups==[] and 'со своего аккаунта' in route.reply


async def test_action_route_discards_premature_acknowledgement():
    llm=SimpleNamespace(settings=Settings(_env_file=None),json=AsyncMock(
        return_value={'groups':['calendar'],'complexity':'simple','needs_tools':True,'goals':['set_reminder'],'reply':'Напомню в 18:00.'}))
    route=await classify(llm,[],'child')
    assert route.needs_tools and route.groups==['calendar'] and route.reply is None


def test_parallel_safety():
    assert can_parallel(['get_weather','get_calendar_events','get_homework'])
    assert not can_parallel(['get_tasks','get_weather'])  # materializes occurrence
    assert not can_parallel(['get_weather','create_task'])


def test_pending_approval_and_errors_are_not_success_claims():
    text=receipt_answer([('change_calendar_event',{'pending_approval':42}),('create_task',{'error':'Нет доступа'})])
    assert 'пока не изменено' in text and 'Нет доступа' in text and 'create_task' not in text



def test_render_children_and_shopping_no_technical_values():
    child_id='a'*32
    text=receipt_answer([('get_children',[{'id':child_id,'label':'Маша','grade':6}]),
        ('get_shopping_list',[{'id':6,'title':'Бананы','purchased':False},{'id':7,'title':'Хлеб','purchased':True}])])
    assert child_id not in text and 'Маша — 6 класс' in text
    assert 'Нужно купить:\n• Бананы' in text and 'Уже куплено:\n• Хлеб' in text
    assert 'False' not in text and 'True' not in text and '6 Бананы' not in text


@pytest.mark.parametrize('goals', [[], ['get_weather'], ['unknown_tool']])
async def test_router_rejects_missing_or_inconsistent_goals(goals):
    llm=SimpleNamespace(settings=Settings(_env_file=None),json=AsyncMock(return_value={
        'groups':['family'],'complexity':'simple','needs_tools':True,'goals':goals}))
    assert await classify(llm,[{'role':'user','content':'Назначь поручение'}],'parent') is None


def test_task_goal_scope_and_receipt():
    from app.agent.router import goal_scope
    from app.agent.clarification import clock_value
    assert goal_scope(['create_task'])=={'create_task','get_children'}
    assert clock_value('к 18:00')=='18:00'
    answer=receipt_answer([('create_task',{'task_id':42,'description':'ДЗ по математике','child':'Вася',
                           'day':'2026-12-05','clock':'18:00','recurrence':'once','reminder_minutes':15})])
    assert 'Вася' in answer and '18:00' in answer and '15 мин.' in answer and '42' not in answer
