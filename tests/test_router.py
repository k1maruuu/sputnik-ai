from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from pydantic import ValidationError
from app.agent.router import Route, classify, next_agent
from app.agent.orchestrator import choose_model, can_parallel, receipt_answer
from app.integrations.llm import LLMError
from app.config import Settings

@pytest.mark.parametrize('group',['family','calendar'])
def test_small_model_only_if_verified(group):
    route=Route(groups=[group],complexity='simple',needs_tools=True)
    config=Settings(_env_file=None,router_tools_verified=False)
    assert choose_model(config,route)==config.agent_model
    config.router_tools_verified=True
    assert choose_model(config,route)==config.router_model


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
    llm.json.side_effect=LLMError('bad format',fallback=True)
    assert await classify(llm,[],'child') is None
    llm.json.side_effect=LLMError('auth')
    with pytest.raises(LLMError): await classify(llm,[],'child')


async def test_supervisor_cannot_select_unapproved_group():
    llm=SimpleNamespace(settings=Settings(_env_file=None),json=AsyncMock(return_value={'group':'tutor','instruction':'x'}))
    assert await next_agent(llm,['family','calendar'],[],[],[]) is None


def test_parallel_safety():
    assert can_parallel(['get_weather','get_calendar_events','get_homework'])
    assert not can_parallel(['get_tasks','get_weather'])  # materializes occurrence
    assert not can_parallel(['get_weather','create_task'])


def test_pending_approval_and_errors_are_not_success_claims():
    text=receipt_answer([('change_calendar_event',{'pending_approval':42}),('create_task',{'error':'Нет доступа'})])
    assert 'пока не изменено' in text and 'Не выполнено' in text
