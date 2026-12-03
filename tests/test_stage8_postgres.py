"""Opt-in test on isolated PostgreSQL with pgvector and Alembic head 0009."""
import os
import secrets
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text, func
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from app.config import Settings
from app.domain.models import Document, Family, User
from app.domain.services import DomainError
from app.integrations.rag import Rag
from test_stage8 import pdf

pytestmark = pytest.mark.skipif(not os.getenv('TEST_DATABASE_URL'), reason='requires isolated migrated PostgreSQL + pgvector')


async def test_real_vectors_queue_recovery_scope_and_cascade():
    engine = create_async_engine(os.environ['TEST_DATABASE_URL'])
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    cfg = Settings(_env_file=None, rag_batch_size=1, rag_min_similarity=0.6)
    llm = SimpleNamespace(settings=cfg, embed=AsyncMock(), budget_mode=AsyncMock(return_value='normal'))
    def vectors(values):
        return [[0, 1] if v=='Unrelated' else [1, 0] for v in values]
    llm.embed.side_effect = vectors
    rag = Rag(llm)
    uid = secrets.randbelow(10**12) + 10**12
    family_ids = []
    try:
        async with sessions.begin() as s:
            f1, f2 = (Family(city='Synthetic', timezone='UTC') for _ in range(2))
            s.add_all([f1,f2]); await s.flush()
            family_ids = [f1.id,f2.id]
            parent = User(id=uid,family_id=f1.id,role='parent',name='Synthetic')
            child = User(id=uid+1,family_id=f1.id,role='child',name='Synthetic',grade=6)
            foreign = User(id=uid+2,family_id=f2.id,role='child',name='Synthetic',grade=6)
            s.add_all([parent,child,foreign]); await s.flush()
            first,_ = await rag.ingest(s,child,'Exact.pdf',pdf('Fractions','Unrelated'),'Math',6)
            wrong_grade,_ = await rag.ingest(s,parent,'Grade7.pdf',pdf('Other grade'),'Math',7)
            wrong_subject,_ = await rag.ingest(s,parent,'History.pdf',pdf('History'),'History',6)
            other,_ = await rag.ingest(s,foreign,'Foreign.pdf',pdf('Secret'),'Math',6)
            legacy,_ = await rag.ingest(s,parent,'Legacy.pdf',pdf('Old chapter'),'Math',6)
            legacy.grade=legacy.subject=None
            first_id=first.id
        # First batch is durable but not searchable until all batches commit.
        await rag.index_next(sessions)
        async with sessions.begin() as s:
            first=await s.get(Document,first_id)
            assert first.status=='indexing' and first.indexed_count==1
            assert not await rag.retrieve(s,child,'Fractions',subject='Math')
        for _ in range(5): await Rag(llm).index_next(sessions)
        async with sessions.begin() as s:
            first=await s.get(Document,first_id)
            assert first.status=='ready' and first.indexed_count==2 and first.pending_chunks is None
            assert await s.scalar(text('SELECT count(*) FROM document_chunks WHERE document_id=:id'),{'id':first_id})==2
            rows=await rag.retrieve(s,child,'Fractions',subject='Math')
            assert [(r['title'],r['page']) for r in rows]==[('Exact.pdf',1)]
            assert [r['title'] for r in await rag.retrieve(s,foreign,'Fractions',subject='Math')]==['Foreign.pdf']
            with pytest.raises(DomainError): await rag.delete_document(s,foreign,first_id)
            duplicate,queued=await rag.ingest(s,parent,'Renamed.pdf',pdf('Fractions','Unrelated'),'Math',6)
            assert duplicate.id==first_id and not queued
            await rag.delete_document(s,parent,first_id)
        async with sessions.begin() as s:
            assert not await s.scalar(text('SELECT count(*) FROM document_chunks WHERE document_id=:id'),{'id':first_id})
            assert [r['title'] for r in await rag.retrieve(s,child,'Fractions',subject='Math')]==['Legacy.pdf']
            assert await s.scalar(select(func.count()).select_from(Document).where(Document.family_id==family_ids[1]))==1
    finally:
        # Only synthetic accounts/families created here. Document FKs cascade.
        if family_ids:
            async with sessions.begin() as s:
                for ident in (uid,uid+1,uid+2):
                    u=await s.get(User,ident)
                    if u: await s.delete(u)
                await s.flush()
                for ident in family_ids:
                    f=await s.get(Family,ident)
                    if f: await s.delete(f)
        await engine.dispose()
