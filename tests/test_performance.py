"""Offline regression tests for stage 5; real PostgreSQL locks are opt-in."""
import asyncio
import os
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.orm import Session

from app.agent.context import profile
from app.agent.history import recent, record
from app.agent.operations import Journal, stable_id
from app.config import Settings
from app.db import create_db
from app.domain.models import Base, ChatMessage, Family, User
from app.domain.services import DomainError
from app.domain.tutor import Lesson, Tutor
from app.integrations.llm import LLM, LLMError, UsageTrace, trace_context
from app.integrations.weather import weather, weather_client


def settings(**kwargs):
    return Settings(_env_file=None, llm_retries=0, **kwargs)


async def test_quota_cache_does_not_make_http_calls():
    llm = LLM(settings(), transport=httpx.MockTransport(lambda r: pytest.fail('unexpected HTTP call')))
    try:
        assert llm.cached_budget_mode() == 'unknown'
        llm.quota = {'remainingTokens': 100000, 'remaining': 1000}
        llm.quota_at, llm.quota_fresh = time.monotonic(), True
        assert llm.cached_budget_mode() == 'normal'
        llm.quota_at -= llm.settings.quota_cache_seconds + 1
        assert llm.cached_budget_mode() == 'unknown'
    finally:
        await llm.client.aclose()


async def test_waiting_model_request_does_not_consume_quota():
    entered, release = asyncio.Event(), asyncio.Event()
    paths = []

    async def respond(request):
        paths.append(request.url.path)
        if request.url.path.endswith('/usage'):
            return httpx.Response(200, json={'remainingTokens': 100000, 'remaining': 100})
        entered.set()
        await release.wait()
        return httpx.Response(200, json={'choices': [{'message': {'content': 'ok'}}],
                                         'usage': {'total_tokens': 10}})

    llm = LLM(settings(llm_concurrency=1, llm_queue_timeout=1), transport=httpx.MockTransport(respond))
    first = asyncio.create_task(llm.chat([]))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert llm.quota['remaining'] == 99
        trace = UsageTrace()
        token = trace_context.set(trace)
        try:
            with pytest.raises(LLMError, match='Очередь'):
                await llm.chat([])
            assert trace.requests == 0 and trace.unknown_usage == 0
            assert llm.quota['remaining'] == 99
            # Cancellation while waiting is also free of local charges.
            waiting = asyncio.create_task(llm.chat([]))
            await asyncio.sleep(0)
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
            assert trace.requests == 0
            assert paths == ['/v1/usage', '/v1/chat/completions']
        finally:
            trace_context.reset(token)
        release.set()
        assert (await first).content == 'ok'
        assert (await llm.chat([])).content == 'ok'
        assert llm.quota['remaining'] == 98
    finally:
        release.set()
        await asyncio.gather(first, return_exceptions=True)
        await llm.client.aclose()


async def test_reported_token_split_is_recorded_only_when_complete():
    usages = iter([{'total_tokens': 10, 'prompt_tokens': 7, 'completion_tokens': 3},
                   {'total_tokens': 10, 'prompt_tokens': 7},
                   {'total_tokens': 10, 'prompt_tokens': 9, 'completion_tokens': 9}])

    def respond(request):
        if request.url.path.endswith('/usage'):
            return httpx.Response(200, json={'remainingTokens': 100000, 'remaining': 100})
        return httpx.Response(200, json={'choices': [{'message': {'content': 'ok'}}], 'usage': next(usages)})

    llm = LLM(settings(), transport=httpx.MockTransport(respond))
    trace = UsageTrace()
    token = trace_context.set(trace)
    try:
        for _ in range(3):
            await llm.chat([])
        assert trace.by_model[llm.settings.agent_model] == {
            'requests': 3, 'tokens': 30, 'unknown_usage': 0,
            'prompt_tokens': 7, 'completion_tokens': 3, 'split_calls': 1,
        }
    finally:
        trace_context.reset(token)
        await llm.client.aclose()


async def test_tutor_does_not_retry_exhausted_transport():
    llm = SimpleNamespace(settings=settings(), budget_mode=AsyncMock(return_value='normal'),
                          json=AsyncMock(side_effect=LLMError('transport unavailable', fallback=True)))
    with pytest.raises(LLMError, match='transport unavailable'):
        await Tutor(llm, None).structured([], Lesson, lambda value: True)
    assert llm.json.await_count == 1


async def test_tutor_retries_only_invalid_model_json():
    llm = SimpleNamespace(settings=settings(), budget_mode=AsyncMock(return_value='normal'),
                          json=AsyncMock(side_effect=[LLMError('invalid JSON', fallback=True, invalid_response=True),
                            {'explanation': 'Example', 'questions': [{'question': 'Q1', 'criterion': 'A'},
                                                                     {'question': 'Q2', 'criterion': 'B'}]}]))
    assert len((await Tutor(llm, None).structured([], Lesson, lambda value: True)).questions) == 2
    assert llm.json.await_count == 2


async def test_weather_reuses_client_and_geocoding_but_not_forecast(monkeypatch):
    paths = []
    fail = False

    def respond(request):
        paths.append(request.url.host)
        if request.url.host.startswith('geocoding'):
            return httpx.Response(200, json={'results': [{'name': 'Якутск', 'latitude': 62, 'longitude': 129}]})
        if fail:
            return httpx.Response(503)
        return httpx.Response(200, json={'daily': {'temperature_2m_min': [-25], 'temperature_2m_max': [-18]}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr('app.integrations.weather.httpx.AsyncClient', lambda **kwargs: client)
    await weather_client.start()
    try:
        assert (await weather('Якутск', '2026-12-04'))['min_c'] == -25
        assert (await weather('Якутск', '2026-12-05'))['date'] == '2026-12-05'
        assert paths.count('geocoding-api.open-meteo.com') == 1
        assert paths.count('api.open-meteo.com') == 2
        assert weather_client.client is client
        fail = True
        with pytest.raises(DomainError, match='Погодная станция'):
            await weather('Якутск', '2026-12-05')
        assert paths.count('api.open-meteo.com') == 3  # never a cached forecast
        # Expired geocoding entries are refreshed.
        stamp, loc = weather_client.locations['якутск']
        weather_client.locations['якутск'] = (stamp - 3601, loc)
        fail = False
        await weather('Якутск', '2026-12-05')
        assert paths.count('geocoding-api.open-meteo.com') == 2
    finally:
        await weather_client.close()
    assert client.is_closed and not weather_client.locations


async def test_history_upsert_one_statement_and_bounded_private_read():
    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    statements = []
    with Session(engine) as db, db.begin():
        db.add_all([Family(id=1, city='Якутск', timezone='Asia/Yakutsk'),
                    User(id=1, family_id=1, role='parent', name='Synthetic'),
                    User(id=2, family_id=1, role='child', name='Synthetic')])

    @event.listens_for(engine, 'before_cursor_execute')
    def capture(conn, cursor, statement, params, context, many):
        statements.append(statement)

    @asynccontextmanager
    async def begin():
        with Session(engine) as db, db.begin():
            yield SimpleNamespace(execute=AsyncMock(side_effect=db.execute))

    try:
        sessions = SimpleNamespace(begin=begin)
        await record(sessions, settings(), 1, 'user:1', 'user', 'old')
        assert len(statements) == 1 and 'INSERT' in statements[0]
        await record(sessions, settings(), 1, 'user:1', 'user', 'x' * 1000)
        await record(sessions, settings(), 2, 'user:2', 'user', 'foreign message')
        await record(sessions, settings(), 99, 'user:3', 'user', 'unknown account')
        with Session(engine) as db:
            assert len(db.scalars(select(ChatMessage)).all()) == 2
            svc = SimpleNamespace(u=SimpleNamespace(id=1), f=SimpleNamespace(id=1),
                                  s=SimpleNamespace(execute=AsyncMock(side_effect=db.execute)))
            rows = await recent(svc, budget=100)
            assert len(rows) == 1 and len(rows[0]['content']) == 100
            assert rows[0]['content'].endswith('[сокращено]')
            assert 'foreign' not in str(rows)
            assert db.scalar(select(ChatMessage.content).where(ChatMessage.user_id == 1)) == 'x' * 1000
    finally:
        engine.dispose()


async def test_profile_does_not_repeat_linked_children_query():
    user = SimpleNamespace(role='parent', public_id='parent', name='Synthetic', grade=None, selected_child='linked')
    svc = SimpleNamespace(u=user, f=SimpleNamespace(city='Якутск', timezone='Asia/Yakutsk'),
                          children=AsyncMock(return_value=[{'id': 'linked', 'label': 'Synthetic'}]),
                          selected_child=AsyncMock(side_effect=AssertionError('redundant query')))
    assert (await profile(svc))['selected_child'] == 'linked'
    svc.children.assert_awaited_once()
    user.selected_child = 'foreign'
    assert (await profile(svc))['selected_child'] is None


@pytest.mark.skipif(not os.getenv('TEST_DATABASE_URL'), reason='requires isolated PostgreSQL')
async def test_lock_pool_does_not_block_business_pool_and_locks_still_conflict():
    cfg = settings(database_url=os.environ['TEST_DATABASE_URL'], db_pool_size=2, db_max_overflow=0,
                   agent_concurrency=1)
    engine, business = create_db(cfg)
    lock_engine, locks = create_db(cfg, lock_only=True)
    journal = Journal(business)
    rid = stable_id('stage5-lock', time.monotonic_ns())
    try:
        async with locks.begin() as s:
            assert await journal.lock(s, rid)
            assert engine.pool.checkedout() == 0 and lock_engine.pool.checkedout() == 1
            async with business.begin() as b:
                assert not await journal.lock(b, rid)
                assert await b.scalar(text('SELECT 1')) == 1
        async with business.begin() as b:
            assert await journal.lock(b, rid)
    finally:
        await engine.dispose()
        await lock_engine.dispose()
