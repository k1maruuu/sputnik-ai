"""Stage 10: no real Telegram, model credentials or production data."""
import asyncio
import json
import logging
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from prometheus_client import REGISTRY
from app import observability as obs
from app.api import create_api
from app.config import Settings
from app.integrations.llm import LLM, LLMError
from app.agent.tools import Registry
from app.domain.services import DomainError


def metric(name, **labels):
    return REGISTRY.get_sample_value(name, labels) or 0


def test_json_logs_and_context_are_private(caplog):
    with caplog.at_level(logging.INFO, logger='app.observability'):
        with obs.request_scope():
            rid = obs.REQUEST_ID.get()
            obs.event('agent.started', text='private child message', user_id=12345)
            with obs.request_scope():
                obs.event('llm.request', model='synthetic', endpoint='chat/completions', payload='private')
        assert obs.REQUEST_ID.get() is None
    rendered = [json.loads(obs.JsonFormatter().format(r)) for r in caplog.records]
    assert [r['event'] for r in rendered] == ['agent.started','llm.request']
    assert all(r['request_id']==rid for r in rendered)
    assert 'private' not in json.dumps(rendered) and '12345' not in json.dumps(rendered)
    record = logging.LogRecord('aiogram.event', logging.ERROR, '', 1, 'secret %s', ('payload',), None)
    assert 'secret' not in obs.JsonFormatter().format(record)


async def test_llm_counts_known_unknown_and_failure_without_extra_api_calls():
    cfg = Settings(_env_file=None, agent_model='test-stage10-model', llm_retries=0)
    calls=[]
    def respond(request):
        calls.append(request.url.path)
        if request.url.path.endswith('/usage'):
            return httpx.Response(200,json={'remainingTokens':10000,'remaining':100})
        message={'choices':[{'message':{'content':'ok'}}]}
        model_calls=calls.count('/v1/chat/completions')
        if model_calls==1: return httpx.Response(200,json={**message,'usage':{'total_tokens':7}})
        if model_calls==2: return httpx.Response(200,json=message)
        return httpx.Response(401)
    model=cfg.agent_model; endpoint='chat/completions'
    success=metric('zaychik_llm_requests_total',model=model,endpoint=endpoint,status='success')
    failure=metric('zaychik_llm_requests_total',model=model,endpoint=endpoint,status='error')
    tokens=metric('zaychik_llm_tokens_total',model=model)
    unknown=metric('zaychik_llm_unknown_usage_total',model=model)
    llm=LLM(cfg,transport=httpx.MockTransport(respond))
    try:
        await llm.chat([]); await llm.chat([])
        with pytest.raises(LLMError): await llm.chat([])
    finally: await llm.client.aclose()
    assert metric('zaychik_llm_requests_total',model=model,endpoint=endpoint,status='success')==success+2
    assert metric('zaychik_llm_requests_total',model=model,endpoint=endpoint,status='error')==failure+1
    assert metric('zaychik_llm_tokens_total',model=model)==tokens+7
    assert metric('zaychik_llm_unknown_usage_total',model=model)==unknown+2
    assert calls.count('/v1/chat/completions')==3 and calls.count('/v1/usage')==2


async def test_tool_metrics_validate_before_execution():
    registry=Registry(None,None)
    svc=SimpleNamespace(u=SimpleNamespace(role='parent'), shopping=AsyncMock(return_value=[]))
    # Use the actual method from registry rather than mock its outer validation.
    from app.agent.tools import TOOLS
    name='get_shopping_list'
    method=AsyncMock(return_value=[])
    setattr(svc, TOOLS[name].method, method)
    ok=metric('zaychik_tool_calls_total',tool=name,status='success')
    failed=metric('zaychik_tool_calls_total',tool=name,status='failed')
    assert await registry.execute(svc,name,{})==[]
    with pytest.raises(Exception): await registry.execute(svc,name,{'unexpected':True})
    assert method.await_count==1
    assert metric('zaychik_tool_calls_total',tool=name,status='success')==ok+1
    assert metric('zaychik_tool_calls_total',tool=name,status='failed')==failed+1
    with pytest.raises(DomainError): await registry.execute(svc,'unknown-user-input',{})
    assert metric('zaychik_tool_calls_total',tool='unknown',status='failed')>=1


async def test_drain_finishes_running_work_and_rejects_new_work():
    drain=obs.Drain(); started=asyncio.Event(); release=asyncio.Event()
    async def work():
        started.set(); await release.wait(); return 'committed'
    task=asyncio.create_task(drain.run(work)); await started.wait()
    close=asyncio.create_task(drain.close(1)); await asyncio.sleep(0)
    never=AsyncMock()
    await drain.run(never); never.assert_not_awaited()
    release.set()
    assert await close and await task=='committed' and not drain.tasks


async def test_drain_cancels_and_waits_for_cleanup():
    drain=obs.Drain(); started=asyncio.Event(); cleaned=asyncio.Event()
    async def work():
        started.set()
        try: await asyncio.Event().wait()
        finally: cleaned.set()
    task=asyncio.create_task(drain.run(work)); await started.wait()
    assert not await drain.close(.01)
    assert task.cancelled() and cleaned.is_set() and not drain.tasks


async def test_metrics_and_readiness():
    sessions=MagicMock(); db=AsyncMock(); sessions.return_value.__aenter__.return_value=db
    redis=AsyncMock(); drain=obs.Drain()
    obs.REQUESTS.labels('message').inc()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_api(sessions,redis,drain)),base_url='http://test') as client:
        response=await client.get('/metrics')
        assert response.status_code==200 and 'zaychik_requests_total' in response.text
        redis.ping.assert_not_awaited()
        assert (await client.get('/health/ready')).status_code==200
        drain.accepting=False
        assert (await client.get('/health/ready')).status_code==503
        assert (await client.get('/health/live')).status_code==200


@pytest.mark.skipif(os.name=='nt', reason='POSIX container script')
def test_backup_retention_atomicity_and_restore_confirmation(tmp_path):
    root=Path(__file__).resolve().parents[1]
    bin_dir=tmp_path/'bin'; bin_dir.mkdir(); backup_dir=tmp_path/'backup'; backup_dir.mkdir()
    def executable(name, content):
        script=bin_dir/name; script.write_text('#!/bin/sh\n'+content); script.chmod(0o700)
    executable('pg_dump', 'for arg in "$@"; do case "$arg" in --file=*) echo synthetic > "${arg#--file=}";; esac; done\nexit "${DUMP_EXIT:-0}"\n')
    executable('pg_restore', 'exit 0\n')
    env={**os.environ,'PATH':str(bin_dir)+os.pathsep+os.environ['PATH'],'BACKUP_DIR':str(backup_dir),'PGDATABASE':'synthetic'}
    old=backup_dir/'zaychik-2000-01-01.dump'; old.write_text('old'); os.utime(old,(time.time()-9*86400,)*2)
    cmd=['sh',str(root/'scripts/backup.sh'),'once']
    assert subprocess.run(cmd,env={**env,'DUMP_EXIT':'1'}).returncode!=0
    assert list(backup_dir.iterdir())==[old]
    subprocess.run(cmd,env=env,check=True)
    dumps=list(backup_dir.glob('*.dump')); assert len(dumps)==1 and not old.exists()
    subprocess.run(cmd,env=env,check=True); assert list(backup_dir.glob('*.dump'))==dumps
    restore=['sh',str(root/'scripts/restore.sh'),dumps[0].name]
    assert subprocess.run(restore,env=env).returncode==2
    subprocess.run([*restore,'--confirm-restore'],env=env,check=True)
