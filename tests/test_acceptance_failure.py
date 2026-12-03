"""Final acceptance: failures must be observable without pretending writes succeeded."""

import httpx
import pytest
from sqlalchemy.exc import OperationalError
from unittest.mock import AsyncMock, MagicMock

from app.api import create_api
from app.config import Settings
from app.integrations.llm import LLM, LLMError, UsageTrace, trace_context


@pytest.mark.parametrize("status", [401, 403, 400, 429, 503])
async def test_failed_model_attempt_has_unknown_usage(status):
    def respond(request):
        if request.url.path.endswith("/usage"):
            return httpx.Response(200, json={"remainingTokens": 20000, "remaining": 50})
        return httpx.Response(status)

    llm = LLM(Settings(_env_file=None, llm_retries=0), transport=httpx.MockTransport(respond))
    trace = UsageTrace()
    token = trace_context.set(trace)
    try:
        with pytest.raises(LLMError):
            await llm.chat([{"role": "user", "content": "Synthetic"}])
        assert trace.requests == 1
        assert trace.tokens == 0
        assert trace.unknown_usage == 1
        assert trace.by_model[llm.settings.agent_model]["unknown_usage"] == 1
    finally:
        trace_context.reset(token)
        await llm.client.aclose()


async def test_transport_timeout_retry_is_bounded(monkeypatch):
    calls = []

    def respond(request):
        if request.url.path.endswith("/usage"):
            return httpx.Response(200, json={"remainingTokens": 20000, "remaining": 50})
        calls.append(request.url.path)
        raise httpx.ReadTimeout("synthetic timeout", request=request)

    monkeypatch.setattr("app.integrations.llm.asyncio.sleep", AsyncMock())
    llm = LLM(Settings(_env_file=None, llm_retries=1), transport=httpx.MockTransport(respond))
    trace = UsageTrace()
    token = trace_context.set(trace)
    try:
        with pytest.raises(LLMError, match="недоступен"):
            await llm.chat([])
        assert len(calls) == trace.requests == trace.unknown_usage == 2
        assert trace.tokens == 0
    finally:
        trace_context.reset(token)
        await llm.client.aclose()


@pytest.mark.parametrize("dependency", ["database", "redis"])
async def test_readiness_recovers_after_dependency_failure(dependency):
    sessions = MagicMock()
    db = AsyncMock()
    sessions.return_value.__aenter__.return_value = db
    redis = AsyncMock()
    if dependency == "database":
        db.execute.side_effect = OperationalError("SELECT", {}, RuntimeError("synthetic"))
    else:
        redis.ping.side_effect = ConnectionError("synthetic")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_api(sessions, redis)),
        base_url="http://test",
    ) as client:
        assert (await client.get("/health/live")).status_code == 200
        response = await client.get("/health/ready")
        assert response.status_code == 503
        assert response.json() == {"detail": "not ready"}
        db.execute.side_effect = None
        redis.ping.side_effect = None
        assert (await client.get("/health/ready")).status_code == 200


@pytest.mark.parametrize(("fresh", "tokens", "requests"), [(False, 20000, 50), (True, 9999, 50), (True, 20000, 1)])
async def test_live_probe_refuses_stale_or_low_quota(fresh, tokens, requests):
    from scripts.acceptance_live import fresh_quota

    llm = MagicMock(quota_fresh=fresh)
    llm.usage = AsyncMock(return_value={"remainingTokens": tokens, "remaining": requests})
    with pytest.raises(RuntimeError, match="quota"):
        await fresh_quota(llm, 10000, 2)
    llm.usage.assert_awaited_once_with(force=True)
