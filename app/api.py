from fastapi import FastAPI, HTTPException
from sqlalchemy import text

def create_api(sessions,redis):
    app=FastAPI(title='Zaychik',version='0.1.0',docs_url=None,redoc_url=None,openapi_url=None)
    @app.get('/health/live')
    async def live(): return {'status':'ok'}
    @app.get('/health/ready')
    async def ready():
        try:
            async with sessions() as s:
                await s.execute(text('SELECT 1 FROM agent_requests LIMIT 1'))
                await s.execute(text('SELECT 1 FROM dialog_flows LIMIT 1'))
                await s.execute(text('SELECT revoked FROM invites LIMIT 1'))
            await redis.ping()
        except Exception: raise HTTPException(503,'not ready')
        return {'status':'ready'}
    return app
