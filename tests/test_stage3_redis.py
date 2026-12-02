"""Opt-in Redis integration test; no production data is used."""
import os
import secrets
import pytest
from app.security import allow

@pytest.mark.skipif(not os.getenv('TEST_REDIS_URL'),reason='requires isolated Redis')
async def test_real_redis_limit():
    from redis.asyncio import Redis
    import asyncio
    redis=Redis.from_url(os.environ['TEST_REDIS_URL'])
    scope='stage3-test-'+secrets.token_hex(8); key=f'security:rate:{scope}:1'
    try:
        results=await asyncio.gather(*(allow(redis,scope,1,3,60) for _ in range(10)))
        assert sum(results)==3
        assert 0<await redis.ttl(key)<=60
        assert await allow(redis,scope,2,3,60)
    finally:
        await redis.delete(key,f'security:rate:{scope}:2'); await redis.aclose()
