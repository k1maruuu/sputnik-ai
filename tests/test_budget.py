from types import SimpleNamespace
from unittest.mock import AsyncMock
import httpx
import pytest
from app.agent.budget import compact_history, quota_mode, response_limit, history_limit
from app.agent.orchestrator import choose_model
from app.agent.router import Route
from app.config import Settings
from app.domain.services import DomainError
from app.domain.tutor import Tutor, Lesson, Evaluation
from app.integrations.llm import LLM, LLMError, UsageTrace, trace_context


def settings(**kwargs):
    return Settings(_env_file=None,team_key='test-only',llm_retries=0,**kwargs)


@pytest.mark.parametrize('tokens,requests,mode',[(90000,900,'normal'),(30000,900,'economy'),(90000,300,'economy'),(10000,900,'critical'),(90000,100,'critical'),(90000,0,'exhausted'),(0,900,'exhausted')])
def test_modes_both_allocations(tokens,requests,mode):
    s=settings(quota_total_tokens=100000,quota_total_requests=1000)
    assert quota_mode(s,{'remainingTokens':tokens,'remaining':requests})==mode


def test_absolute_thresholds_and_context_limits():
    s=settings()
    assert quota_mode(s,None)=='unknown'
    assert quota_mode(s,{'remainingTokens':100000,'remaining':100})=='normal'
    assert quota_mode(s,{'remainingTokens':18000,'remaining':100})=='economy'
    assert history_limit(s,'critical')<history_limit(s,'normal')
    assert response_limit(s,'critical')<response_limit(s,'normal')
    assert compact_history([{'role':'user','content':'long text'},{'role':'assistant','content':'OK'}],2)==[]


def test_simple_tutor_controller_always_uses_medium():
    route=Route(groups=['tutor'],needs_tools=True,complexity='simple')
    for tools,tutor in [(False,True),(True,False),(False,False)]:
        s=settings(router_tools_verified=tools,tutor_small_verified=tutor)
        assert choose_model(s,route)==s.agent_model
    s=settings(router_tools_verified=True,tutor_small_verified=True)
    assert choose_model(s,route)==s.agent_model


def fake_tutor(mode='normal',**config):
    llm=SimpleNamespace(settings=settings(**config),budget_mode=AsyncMock(return_value=mode),json=AsyncMock())
    return Tutor(llm,None),llm


VALID={'explanation':'Дроби — части целого.', 'questions':[{'question':'Что такое 1/2?','criterion':'Половина'},{'question':'Что такое 1/4?','criterion':'Четверть'}]}


async def test_default_tutor_uses_medium_once():
    tutor,llm=fake_tutor()
    llm.json.return_value=VALID
    await tutor.structured([],Lesson,lambda x:len(x.questions)==2,small=True)
    assert [c.args[1] for c in llm.json.await_args_list]==[llm.settings.agent_model]


async def test_medium_then_large_on_invalid_schema_even_with_legacy_small_flag():
    tutor,llm=fake_tutor(tutor_small_verified=True)
    llm.json.side_effect=[{'bad':1},VALID]
    await tutor.structured([],Lesson,lambda x:len(x.questions)==2,small=True)
    assert [c.args[1] for c in llm.json.await_args_list]==[llm.settings.agent_model,llm.settings.tutor_model]


async def test_large_only_after_medium_failure_and_normal_quota():
    tutor,llm=fake_tutor()
    llm.json.side_effect=[{'points':[3],'feedback':'invalid'}, {'points':[2],'feedback':'ok'}]
    result=await tutor.structured([],Evaluation,lambda x:x.points==[2])
    assert result.points==[2]
    assert [c.args[1] for c in llm.json.await_args_list]==[llm.settings.agent_model,llm.settings.tutor_model]


@pytest.mark.parametrize('mode',['economy','critical','unknown'])
async def test_no_large_under_budget_pressure(mode):
    tutor,llm=fake_tutor(mode)
    llm.json.return_value={}
    with pytest.raises(DomainError): await tutor.structured([],Lesson,lambda x:True)
    assert [c.args[1] for c in llm.json.await_args_list]==[llm.settings.agent_model]


async def test_no_escalation_on_nonfallback_error():
    tutor,llm=fake_tutor(tutor_small_verified=True)
    llm.json.side_effect=LLMError('quota exhausted')
    with pytest.raises(LLMError): await tutor.structured([],Lesson,lambda x:True,small=True)
    assert llm.json.await_count==1


async def test_large_transport_guard_and_attempt_budget():
    paths=[]
    def respond(req):
        paths.append(req.url.path)
        if req.url.path.endswith('/usage'): return httpx.Response(200,json={'remainingTokens':5000,'remaining':100})
        return httpx.Response(200,json={'choices':[{'message':{'content':'ok'}}],'usage':{'total_tokens':10}})
    llm=LLM(settings(agent_max_llm_requests=3),transport=httpx.MockTransport(respond))
    trace=UsageTrace(); token=trace_context.set(trace)
    try:
        with pytest.raises(LLMError,match='политикой квоты'): await llm.chat([],model=llm.settings.tutor_model)
        assert paths==['/v1/usage']
        for _ in range(3): await llm.chat([])
        with pytest.raises(LLMError,match='лимит запросов модели'): await llm.chat([])
        assert paths.count('/v1/chat/completions')==3 and trace.modes==['critical']
    finally: trace_context.reset(token); await llm.client.aclose()


async def test_stale_normal_quota_cannot_enable_large():
    count=0
    def respond(req):
        nonlocal count
        count+=1
        if count==1: return httpx.Response(200,json={'remainingTokens':100000,'remaining':1000})
        return httpx.Response(503)
    llm=LLM(settings(),transport=httpx.MockTransport(respond))
    try:
        assert await llm.budget_mode()=='normal'
        await llm.usage(force=True)
        assert await llm.budget_mode()=='unknown'
        with pytest.raises(LLMError,match='политикой квоты'): await llm.chat([],model=llm.settings.tutor_model)
        assert count==2
    finally: await llm.client.aclose()


async def test_context_limit_stops_before_api_call():
    llm=LLM(settings(agent_max_context_chars=8000),transport=httpx.MockTransport(lambda r: pytest.fail('unexpected API call')))
    try:
        with pytest.raises(LLMError,match='Контекст'): await llm.chat([{'role':'user','content':'x'*9000}])
    finally: await llm.client.aclose()


async def test_exhausted_tutor_skips_api():
    tutor,llm=fake_tutor('exhausted')
    with pytest.raises(LLMError,match='квота'): await tutor.structured([],Lesson,lambda x:True)
    llm.json.assert_not_awaited()


async def test_per_model_usage_and_output_clamp():
    import json
    payloads=[]
    def respond(req):
        if req.url.path.endswith('/usage'): return httpx.Response(200,json={'remainingTokens':90,'remaining':10})
        payloads.append(json.loads(req.content))
        return httpx.Response(200,json={'choices':[{'message':{'content':'ok'}}],'usage':{'total_tokens':10}})
    llm=LLM(settings(),transport=httpx.MockTransport(respond))
    trace=UsageTrace(); token=trace_context.set(trace)
    try:
        await llm.chat([],model=llm.settings.router_model,max_tokens=100)
        await llm.chat([],model=llm.settings.agent_model,max_tokens=100)
        assert [x['max_tokens'] for x in payloads]==[90,80]
        assert trace.by_model[llm.settings.router_model]=={'requests':1,'tokens':10,'unknown_usage':0}
        assert trace.by_model[llm.settings.agent_model]=={'requests':1,'tokens':10,'unknown_usage':0}
    finally: trace_context.reset(token); await llm.client.aclose()


async def test_usage_split_is_kept_only_when_provider_reports_both_parts():
    def respond(request):
        if request.url.path.endswith('/usage'):
            return httpx.Response(200, json={'remainingTokens': 50000, 'remaining': 100})
        return httpx.Response(200, json={
            'choices': [{'message': {'content': 'ok'}}],
            'usage': {'total_tokens': 10, 'prompt_tokens': 7, 'completion_tokens': 3},
        })

    llm = LLM(settings(), transport=httpx.MockTransport(respond))
    trace = UsageTrace()
    token = trace_context.set(trace)
    try:
        await llm.chat([])
        assert trace.by_model[llm.settings.agent_model] == {
            'requests': 1, 'tokens': 10, 'unknown_usage': 0,
            'prompt_tokens': 7, 'completion_tokens': 3, 'split_calls': 1,
        }
    finally:
        trace_context.reset(token)
        await llm.client.aclose()


def test_tool_schemas_omit_display_titles_but_keep_title_arguments():
    from app.agent.tools import TOOLS

    tool = TOOLS['create_calendar_event']
    schema = tool.definition()['function']['parameters']
    original = tool.schema.model_json_schema()
    assert 'title' not in schema and 'title' not in schema['properties']['title']
    assert schema['required'] == original['required']
    assert schema['properties']['title']['type'] == 'string'
