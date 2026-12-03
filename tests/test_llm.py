import json
from unittest.mock import AsyncMock
import httpx
import pytest
from app.config import Settings
from app.integrations.llm import LLM, LLMError, UsageTrace, trace_context
from scripts.check_api import round_trip


def settings(**kwargs):
    return Settings(_env_file=None,team_key='test-only',llm_retries=0,**kwargs)


def completion(message, tokens=10):
    return {'choices':[{'message':message}], 'usage':{'total_tokens':tokens}}


async def test_quota_exhausted_does_not_call_model():
    paths=[]
    def respond(request):
        paths.append(request.url.path)
        return httpx.Response(200,json={'remainingTokens':1000,'remaining':0})
    llm=LLM(settings(),transport=httpx.MockTransport(respond))
    try:
        with pytest.raises(LLMError,match='квота'): await llm.chat([])
        assert paths==['/v1/usage']
    finally: await llm.client.aclose()


@pytest.mark.parametrize('status,fallback',[(401,False),(403,False),(429,False),(500,True),(502,True),(503,True)])
async def test_status_translation(status,fallback):
    def respond(req):
        if req.url.path.endswith('/usage'): return httpx.Response(200,json={'remainingTokens':1000,'remaining':20})
        return httpx.Response(status,json={'error':'secret response must not leak'})
    llm=LLM(settings(),transport=httpx.MockTransport(respond))
    try:
        with pytest.raises(LLMError) as err: await llm.chat([])
        assert err.value.fallback==fallback
        assert 'secret' not in str(err.value)
    finally: await llm.client.aclose()


async def test_retry_and_actual_usage(monkeypatch):
    calls=[]
    def respond(req):
        if req.url.path.endswith('/usage'): return httpx.Response(200,json={'remainingTokens':1000,'remaining':20})
        calls.append(req)
        if len(calls)==1: return httpx.Response(503)
        return httpx.Response(200,json=completion({'content':'ok'}))
    monkeypatch.setattr('app.integrations.llm.asyncio.sleep',AsyncMock())
    llm=LLM(Settings(_env_file=None,team_key='test-only',llm_retries=2),transport=httpx.MockTransport(respond))
    trace=UsageTrace(); token=trace_context.set(trace)
    try:
        assert (await llm.chat([])).content=='ok'
        assert len(calls)==2 and trace.requests==2 and trace.tokens==10
        assert trace.unknown_usage==1
        assert llm.quota=={'remainingTokens':990,'remaining':18}
    finally: trace_context.reset(token); await llm.client.aclose()


async def test_full_tool_roundtrip_and_quota_cache():
    requests=[]; quota_calls=[]
    def respond(req):
        if req.url.path.endswith('/usage'):
            quota_calls.append(req); return httpx.Response(200,json={'remainingTokens':1000,'remaining':20})
        data=json.loads(req.content); requests.append(data)
        if len(requests)==1:
            return httpx.Response(200,json=completion({'content':None,'tool_calls':[{'id':'call-1','type':'function','function':{'name':'get_demo_value','arguments':'{}'}}]}))
        assert data['messages'][-1]=={'role':'tool','tool_call_id':'call-1','content':'{"value":"SPUTNIK_4827"}'}
        return httpx.Response(200,json=completion({'content':'SPUTNIK_4827'}))
    llm=LLM(settings(),transport=httpx.MockTransport(respond))
    try:
        await round_trip(llm,llm.settings.router_model)
        assert len(requests)==2 and len(quota_calls)==1
        assert all(r['model']==llm.settings.router_model for r in requests)
    finally: await llm.client.aclose()


@pytest.mark.parametrize('content',['not json','[]','null'])
async def test_invalid_structured_response(content):
    def respond(req):
        if req.url.path.endswith('/usage'): return httpx.Response(200,json={'remainingTokens':1000,'remaining':20})
        return httpx.Response(200,json=completion({'content':content}))
    llm=LLM(settings(),transport=httpx.MockTransport(respond))
    try:
        with pytest.raises(LLMError,match='JSON'): await llm.json([])
    finally: await llm.client.aclose()


async def test_missing_usage_is_degraded_not_fabricated():
    def respond(req):
        if req.url.path.endswith('/usage'): return httpx.Response(503)
        return httpx.Response(200,json={'choices':[{'message':{'content':'ok'}}]})
    llm=LLM(settings(),transport=httpx.MockTransport(respond))
    trace=UsageTrace(); token=trace_context.set(trace)
    try:
        assert (await llm.chat([])).content=='ok'
        assert llm.quota is None and trace.unknown_usage==1 and trace.tokens==0
    finally: trace_context.reset(token); await llm.client.aclose()


async def test_real_domain_schema_probe_no_database():
    from scripts.check_api import domain_probe
    requests=[]
    def respond(req):
        if req.url.path.endswith('/usage'): return httpx.Response(200,json={'remainingTokens':1000,'remaining':20})
        payload=json.loads(req.content); requests.append(payload)
        assert any(t['function']['name']=='get_calendar_events' for t in payload['tools'])
        if len(requests)==1:
            return httpx.Response(200,json=completion({'tool_calls':[{'id':'one','function':{'name':'get_calendar_events','arguments':'{"day":"2030-01-02","calendar":"family"}'}}]}))
        assert payload['messages'][-1]['tool_call_id']=='one'
        return httpx.Response(200,json=completion({'content':'DEMO_MARKER'}))
    llm=LLM(settings(),transport=httpx.MockTransport(respond))
    try:
        await domain_probe(llm,llm.settings.router_model,'get_calendar_events','test',{'day':'2030-01-02','calendar':'family'},{'probe_marker':'DEMO_MARKER'})
        assert len(requests)==2
    finally: await llm.client.aclose()


async def test_stage9_ogg_to_gigaasr_and_speech_with_mock_transport(monkeypatch):
    import asyncio, io, shutil, wave
    from app.domain.services import DomainError
    if not shutil.which('ffmpeg'): pytest.skip('ffmpeg not installed')
    # Synthetic silence is just an audio container fixture, not real recognition.
    proc=await asyncio.create_subprocess_exec('ffmpeg','-nostdin','-loglevel','error','-f','lavfi','-i','anullsrc=r=48000:cl=mono','-t','0.2','-c:a','libopus','-f','ogg','pipe:1',stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
    ogg,_=await proc.communicate(); assert proc.returncode==0 and ogg.startswith(b'OggS')
    llm=LLM(settings()); out=io.BytesIO()
    with wave.open(out,'wb') as audio:
        audio.setnchannels(1); audio.setsampwidth(2); audio.setframerate(16000); audio.writeframes(b'\x00'*320)
    request=AsyncMock(side_effect=[{'text':'  Тест  '},{'text':'   '},out.getvalue(),b'bad'])
    monkeypatch.setattr(llm,'_request',request)
    try:
        assert await llm.transcribe(ogg)=='Тест'
        call=request.await_args
        assert call.args==('POST','audio/transcriptions')
        assert call.kwargs['data']['model']==llm.settings.stt_model
        with wave.open(io.BytesIO(call.kwargs['files']['file'][1]),'rb') as audio:
            assert audio.getframerate()==16000 and audio.getnchannels()==1 and audio.readframes(1)
        with pytest.raises(DomainError): await llm.transcribe(ogg)
        with pytest.raises(DomainError): await llm.transcribe(b'')
        assert request.await_count==2
        with pytest.raises(DomainError, match='Нет текста'):
            await llm.speech('\u200b\u202e\ufe0f')
        assert request.await_count==2
        assert await llm.speech('Те\u200bст!\ufe0f\nЕщё\u202e текст.')==out.getvalue()
        assert request.await_args.kwargs['json']['model']==llm.settings.tts_model
        assert request.await_args.kwargs['json']['input']=='Тест!\nЕщё текст.'
        with pytest.raises(DomainError): await llm.speech('Тест')
    finally: await llm.client.aclose()
