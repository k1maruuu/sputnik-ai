import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, time, timedelta
from pathlib import Path
from secrets import compare_digest
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.admin import data
from app.db import create_db
from app.integrations.llm import LLM, LLMError


ASSETS = Path(__file__).with_name('web')
PAGE_SIZE = 25
Days = Annotated[int, Query(ge=1, le=30)]
Page = Annotated[int, Query(ge=1, le=10000)]


def create_admin(settings, *, sessions=None, llm=None):
    password = settings.admin_password.get_secret_value().encode('utf-8')
    if len(password) < 20:
        raise ValueError('ADMIN_PASSWORD is required')
    zone = ZoneInfo(settings.timezone)
    engine = None
    if sessions is None:
        engine, sessions = create_db(settings)
    owns_llm = llm is None
    llm = llm if llm is not None else LLM(settings)
    basic = HTTPBasic(realm='Sputnik Admin')

    async def authenticate(credentials: Annotated[HTTPBasicCredentials, Depends(basic)]):
        valid_user = compare_digest(credentials.username.encode('utf-8'), b'admin')
        valid_password = compare_digest(credentials.password.encode('utf-8'), password)
        if not (valid_user and valid_password):
            raise HTTPException(401, 'Требуется вход', headers={'WWW-Authenticate': 'Basic realm="Sputnik Admin"'})

    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield
        finally:
            if engine is not None:
                await engine.dispose()
            if owns_llm:
                await llm.client.aclose()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None,
                  dependencies=[Depends(authenticate)], lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=['127.0.0.1', 'localhost'])

    @app.middleware('http')
    async def private_response(request, call_next):
        response = await call_next(request)
        response.headers['Cache-Control'] = 'no-store'
        response.headers['Content-Security-Policy'] = (
            "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
            "img-src 'self'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'"
        )
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response

    def period(days):
        today = datetime.now(zone).date()
        return datetime.combine(today - timedelta(days=days - 1), time.min, tzinfo=zone), today

    @app.get('/')
    async def site():
        return FileResponse(ASSETS / 'index.html')

    @app.get('/assets/{file}')
    async def asset(file: Literal['style.css', 'dashboard.js']):
        return FileResponse(ASSETS / file)

    @app.get('/api/overview')
    async def get_overview(days: Days = 7):
        since, today = period(days)
        async with sessions() as session:
            snapshot = await data.overview(session, since, zone.key)
        return {**snapshot, 'from': since.date(), 'to': today, 'timezone': zone.key}

    @app.get('/api/groups')
    async def get_groups(days: Days = 7, page: Page = 1):
        since, _ = period(days)
        async with sessions() as session:
            items = await data.groups(session, since, (page - 1) * PAGE_SIZE, PAGE_SIZE + 1)
        return {'items': items[:PAGE_SIZE], 'has_next': len(items) > PAGE_SIZE, 'timezone': zone.key}

    @app.get('/api/students')
    async def get_students(days: Days = 7, page: Page = 1, family_id: Annotated[int | None, Query(ge=1)] = None):
        since, _ = period(days)
        async with sessions() as session:
            items = await data.students(session, since, family_id, (page - 1) * PAGE_SIZE, PAGE_SIZE + 1)
        return {'items': items[:PAGE_SIZE], 'has_next': len(items) > PAGE_SIZE, 'timezone': zone.key}

    @app.get('/api/quota')
    async def quota():
        try:
            async with asyncio.timeout(8):
                usage = await llm.usage()
        except (LLMError, TimeoutError):
            return {'status': 'unavailable'}
        if not usage or not llm.quota_fresh:
            return {'status': 'unavailable'}
        return {'status': 'available', 'tokens': usage['remainingTokens'], 'requests': usage['remaining']}

    return app
