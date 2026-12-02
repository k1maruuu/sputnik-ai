"""Offline RAG acceptance; no real user data or contest quota."""
import io
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.domain.models import Document, Family, User, now
from app.domain.services import DomainError
from app.integrations.llm import LLMError
from app.integrations.rag import Rag, chunks_from_pdf, normalize_subject, parse_metadata, split_page, vector_literal


def pdf(*pages):
    writer = PdfWriter()
    for value in pages:
        page = writer.add_blank_page(200, 200)
        if value:
            font = DictionaryObject({NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/Type1'), NameObject('/BaseFont'): NameObject('/Helvetica')})
            page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): DictionaryObject({NameObject('/F1'): writer._add_object(font)})})
            stream = DecodedStreamObject()
            stream.set_data(f'BT /F1 12 Tf 10 100 Td ({value}) Tj ET'.encode())
            page[NameObject('/Contents')] = writer._add_object(stream)
    result = io.BytesIO(); writer.write(result)
    return result.getvalue()


def test_pdf_pages_limits_and_invalid_files():
    assert chunks_from_pdf(pdf('Fractions', 'Angles')) == [(1, 'Fractions'), (2, 'Angles')]
    for data, message in [(b'garbage','не является PDF'),(b'%PDF-broken','повреждён'),(pdf(''),'без текстового слоя')]:
        with pytest.raises(DomainError, match=message): chunks_from_pdf(data)
    with pytest.raises(DomainError, match='Максимум 1'): chunks_from_pdf(pdf('a','b'), 1)
    with pytest.raises(DomainError, match='Слишком много текста'): chunks_from_pdf(pdf('a','b'), 2, 1)


def test_chunk_overlap_and_metadata():
    text = ' '.join(f'word{i}.' for i in range(400))
    chunks = list(split_page(text))
    assert len(chunks) > 2 and all(len(c) <= 1000 for c in chunks)
    assert chunks[0].startswith('word0.') and chunks[-1].endswith('word399.')
    assert chunks[0].split()[-1] in chunks[1].split()
    assert parse_metadata('6 | Математика') == ('Математика',6)
    assert normalize_subject('  Алгебра  ') == 'алгебра'
    for caption in (None,'6','0 | Math','12 | Math','² | Math','6 | '):
        with pytest.raises(DomainError): parse_metadata(caption)
    for value in ([0,0],[float('nan')],[1e100],[True]):
        with pytest.raises(DomainError): vector_literal(value)


class Facade:
    def __init__(self,db): self.db=db
    async def get(self,*a,**kw): return self.db.get(*a,**kw)
    async def scalar(self,*a,**kw): return self.db.scalar(*a,**kw)
    async def scalars(self,*a,**kw): return self.db.scalars(*a,**kw)
    async def flush(self): self.db.flush()
    async def delete(self,x): self.db.delete(x)
    def add(self,x): self.db.add(x)


@pytest.fixture
def setup():
    engine = create_engine('sqlite://')
    for cls in (Family,User,Document): cls.__table__.create(engine)
    with Session(engine,expire_on_commit=False) as db:
        db.add_all([Family(id=i,city='Synthetic',timezone='UTC') for i in (1,2)])
        parent=User(id=11,family_id=1,role='parent',name='Synthetic')
        child=User(id=12,family_id=1,role='child',name='Synthetic',grade=6)
        outsider=User(id=21,family_id=2,role='child',name='Synthetic',grade=6)
        db.add_all([parent,child,outsider]); db.commit()
        llm=SimpleNamespace(settings=Settings(_env_file=None),embed=AsyncMock(),budget_mode=AsyncMock(return_value='normal'))
        yield Rag(llm),Facade(db),parent,child,outsider
    engine.dispose()


async def test_family_management_child_and_dedup(setup):
    rag,s,parent,child,outsider=setup
    data=pdf('Fractions')
    first,queued=await rag.ingest(s,child,'book.pdf',data,'Math',6)
    assert queued and first.status=='pending' and first.uploader_id==child.id
    duplicate,queued=await rag.ingest(s,parent,'renamed.pdf',data,'Math',6)
    assert not queued and duplicate.id==first.id
    separate,queued=await rag.ingest(s,outsider,'book.pdf',data,'Math',6)
    assert queued and separate.id!=first.id
    assert [x.id for x in await rag.list_documents(s,parent)]==[first.id]
    with pytest.raises(DomainError): await rag.delete_document(s,outsider,first.id)
    with pytest.raises(DomainError): await rag.list_documents(s,SimpleNamespace(id=child.id,family_id=2))
    await rag.delete_document(s,parent,first.id)
    assert not await rag.list_documents(s,child)
    assert [x.id for x in await rag.list_documents(s,outsider)]==[separate.id]
    rag.llm.embed.assert_not_awaited()


async def test_limit_and_validation(setup):
    rag,s,parent,child,outsider=setup
    rag.settings.rag_max_documents=1
    with pytest.raises(DomainError): await rag.ingest(s,child,'book.pdf',pdf('x'),'Math',0)
    await rag.ingest(s,child,'book.pdf',pdf('x'),'Math',6)
    with pytest.raises(DomainError,match='лимит'): await rag.ingest(s,parent,'book2.pdf',pdf('y'),'Math',6)


def worker(doc,llm):
    db=SimpleNamespace(scalar=AsyncMock(side_effect=[doc.family_id,doc,None]),get=AsyncMock(return_value=True),execute=AsyncMock())
    @asynccontextmanager
    async def begin(): yield db
    return Rag(llm),SimpleNamespace(begin=begin),db


async def test_worker_progress_and_failure():
    settings=Settings(_env_file=None,rag_batch_size=1,rag_max_attempts=2)
    llm=SimpleNamespace(settings=settings,embed=AsyncMock(return_value=[[1,0]]))
    doc=SimpleNamespace(id=1,family_id=1,uploader_id=2,title='Book',model=settings.embedding_model,status='pending',pending_chunks=[[1,'first'],[2,'second']],indexed_count=0,chunk_count=2,attempts=0,error=None,next_attempt_at=now())
    rag,s,db=worker(doc,llm)
    await rag.index_next(s)
    assert doc.status=='indexing' and doc.indexed_count==1 and doc.pending_chunks
    # Simulate another worker process loading the already committed progress.
    rag,s,db=worker(doc,llm); await rag.index_next(s)
    assert llm.embed.await_args.args[0]==['second'] and doc.status=='ready' and doc.pending_chunks is None
    assert doc.indexed_count==2
    doc.status='pending'; doc.pending_chunks=[[1,'first']]; doc.indexed_count=0; doc.chunk_count=1
    llm.embed.side_effect=LLMError('unavailable')
    rag,s,db=worker(doc,llm); await rag.index_next(s)
    assert doc.status=='indexing' and doc.attempts==1 and doc.next_attempt_at>now()
    doc.next_attempt_at=now()-timedelta(seconds=1)
    rag,s,db=worker(doc,llm); await rag.index_next(s)
    assert doc.status=='failed' and doc.pending_chunks is None and doc.indexed_count==0
    assert 'DELETE FROM document_chunks' in str(db.execute.await_args.args[0])


async def test_retrieval_scope_threshold_fallback_and_budget():
    cfg=Settings(_env_file=None,rag_top_k=5,rag_min_similarity=0.55)
    llm=SimpleNamespace(settings=cfg,embed=AsyncMock(return_value=[[1,0]]),budget_mode=AsyncMock(return_value='critical'))
    child=SimpleNamespace(id=1,family_id=2,role='child',grade=6)
    rows=[{'title':'Exact','page':2,'content':'x','tier':0},{'title':'Legacy','page':1,'content':'y','tier':1}]
    db=SimpleNamespace(get=AsyncMock(return_value=child),scalar=AsyncMock(return_value=1),execute=AsyncMock(return_value=SimpleNamespace(mappings=lambda: rows)))
    rag=Rag(llm)
    result=await rag.retrieve(db,child,'Math fractions',subject='Math',grade=11)
    assert result==[{'title':'Exact','page':2,'content':'x'}]
    sql,params=db.execute.await_args.args
    assert params['grade']==6 and params['subject']=='math' and params['threshold']==0.55 and params['limit']==2 and params['family']==2
    assert "d.status='ready'" in str(sql) and 'c.family_id=d.family_id' in str(sql)
    rows.pop(0)
    assert (await rag.retrieve(db,child,'query',subject='Math'))[0]['title']=='Legacy'
    llm.embed.side_effect=LLMError('unavailable')
    assert await rag.retrieve(db,child,'query')==[]
    db.scalar.return_value=None; llm.embed.reset_mock()
    assert await rag.retrieve(db,child,'query')==[]
    llm.embed.assert_not_awaited()
