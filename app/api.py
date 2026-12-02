import asyncio
from fastapi import FastAPI, HTTPException
from sqlalchemy import text
from prometheus_client import generate_latest, CONTENT_TYPE_LATEST
from starlette.responses import Response

def create_api(sessions,redis,drain=None):
    app=FastAPI(title='Zaychik',version='1.0.0',docs_url=None,redoc_url=None,openapi_url=None)
    @app.get('/metrics')
    async def metrics():
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
    @app.get('/health/live')
    async def live(): return {'status':'ok'}
    @app.get('/health/ready')
    async def ready():
        if drain is not None and not drain.accepting: raise HTTPException(503,'stopping')
        try:
            async with asyncio.timeout(3):
                async with sessions() as s:
                    await s.execute(text('SELECT 1 FROM agent_requests LIMIT 1'))
                    await s.execute(text('SELECT 1 FROM dialog_flows LIMIT 1'))
                    await s.execute(text('SELECT revoked FROM invites LIMIT 1'))
                    await s.execute(text('SELECT status FROM notifications LIMIT 1'))
                    await s.execute(text('SELECT status FROM documents LIMIT 1'))
                await redis.ping()
        except Exception: raise HTTPException(503,'not ready')
        return {'status':'ready'}
    return app
