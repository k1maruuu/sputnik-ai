import os
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import delete

from app.admin.api import create_admin
from app.config import Settings
from app.db import create_db
from app.domain.models import AgentRequest, Family, HomeworkSession, User
from app.integrations.llm import LLMError


PASSWORD = 'synthetic-admin-fixture-only'
AUTH = ('admin', PASSWORD)


def local_settings(**kwargs):
    return Settings(_env_file=None, admin_password=PASSWORD, **kwargs)


async def test_dashboard_and_all_data_routes_require_authentication():
    sessions = MagicMock()
    llm = SimpleNamespace(usage=AsyncMock(), quota_fresh=True)
    app = create_admin(local_settings(), sessions=sessions, llm=llm)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://localhost') as client:
        for path in ('/', '/api/overview', '/api/groups', '/api/students', '/api/quota', '/assets/dashboard.js'):
            denied = await client.get(path)
            assert denied.status_code == 401 and denied.headers['cache-control'] == 'no-store'
        assert (await client.get('/', auth=('admin', 'wrong'))).status_code == 401
        assert (await client.get('/', headers={'Host': 'external.example'}, auth=AUTH)).status_code == 400
        site = await client.get('/', auth=AUTH)
        assert site.status_code == 200 and 'Спутник' in site.text
        assert "frame-ancestors 'none'" in site.headers['content-security-policy']
        for file in ('style.css', 'dashboard.js'):
            assert (await client.get(f'/assets/{file}', auth=AUTH)).status_code == 200
    sessions.assert_not_called()
    llm.usage.assert_not_awaited()


async def test_dashboard_quota_is_read_only_and_marks_provider_failure():
    llm = SimpleNamespace(usage=AsyncMock(side_effect=[{'remainingTokens': 140, 'remaining': 2}, LLMError('failure')]),
                          quota_fresh=True)
    app = create_admin(local_settings(), sessions=MagicMock(), llm=llm)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://localhost', auth=AUTH) as client:
        assert (await client.get('/api/quota')).json() == {'status': 'available', 'tokens': 140, 'requests': 2}
        assert (await client.get('/api/quota')).json() == {'status': 'unavailable'}


@pytest.mark.skipif(not os.getenv('TEST_DATABASE_URL'), reason='Requires the dedicated PostgreSQL instance')
async def test_dashboard_aggregates_history_and_filters_students_without_exposing_private_payloads():
    settings = local_settings(database_url=os.environ['TEST_DATABASE_URL'])
    engine, sessions = create_db(settings)
    student_id = -(uuid4().int % (10**15)) - 1
    public_id = uuid4().hex
    request_id = uuid4().hex
    family_ids = []
    try:
        async with sessions.begin() as session:
            families = [Family(city='synthetic-private', timezone='Asia/Yakutsk', is_demo=True) for _ in range(2)]
            session.add_all(families)
            await session.flush()
            family_ids = [group.id for group in families]
            session.add(User(id=student_id, family_id=family_ids[0], public_id=public_id, name='synthetic-private', role='child', grade=6))
            await session.flush()
            session.add(AgentRequest(id=request_id, user_id=student_id, family_id=family_ids[0], status='completed',
                                     answer='synthetic-private', trace={
                                         'requests': 2, 'tokens_used': 890, 'unknown_usage': 0,
                                         'model_usage': {'test-dashboard': {'requests': 2, 'tokens': 890,
                                                                           'prompt_tokens': 700, 'completion_tokens': 190,
                                                                           'split_calls': 2}},
                                     }))
            session.add(HomeworkSession(child_id=student_id, topic='synthetic-private', questions=[], status='COMPLETED',
                                        completed_at=datetime.now(timezone.utc)))
        app = create_admin(settings, sessions=sessions, llm=SimpleNamespace())
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://localhost', auth=AUTH) as client:
            overview = await client.get('/api/overview?days=7')
            assert overview.status_code == 200
            data = overview.json()
            assert data['summary']['tokens'] >= 890
            model = next(row for row in data['models'] if row['name'] == 'test-dashboard')
            assert model['tokens'] == 890 and model['input_tokens'] == 700 and model['output_tokens'] == 190
            groups = await client.get('/api/groups?days=7')
            assert groups.status_code == 200 and any(group['id'] == family_ids[0] for group in groups.json()['items'])
            student = await client.get(f'/api/students?days=7&family_id={family_ids[0]}')
            details, = student.json()['items']
            assert details['student'] == public_id[:8] and details['tokens'] == 890 and details['completed_lessons'] == 1
            empty = await client.get(f'/api/students?family_id={family_ids[1]}')
            assert empty.json()['items'] == []
            for response in (overview, groups, student):
                assert all(value not in response.text for value in ('synthetic-private', str(student_id), public_id, request_id))
    finally:
        if family_ids:
            async with sessions.begin() as session:
                await session.execute(delete(HomeworkSession).where(HomeworkSession.child_id == student_id))
                await session.execute(delete(AgentRequest).where(AgentRequest.id == request_id))
                await session.execute(delete(User).where(User.id == student_id))
                await session.execute(delete(Family).where(Family.id.in_(family_ids)))
        await engine.dispose()
