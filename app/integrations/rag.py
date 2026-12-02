"""Family-scoped textbook storage, durable indexing and filtered retrieval."""
import asyncio
import hashlib
import io
import math
import struct
from datetime import timedelta

from pypdf import PdfReader
from sqlalchemy import func, select, text

from app.domain.models import Document, Family, User, now
from app.domain.services import DomainError, require
from app.security import model_secrets, redact_text


def split_page(value, size=1000, overlap=150):
    start = 0
    while start < len(value):
        end = min(start + size, len(value))
        if end < len(value):
            # Prefer sentence boundaries, then word boundaries, over cutting words.
            floor = start + size // 2
            sentence = max(value.rfind(mark, floor, end) for mark in ('. ', '! ', '? ', '; '))
            boundary = sentence + 1 if sentence >= floor else value.rfind(' ', floor, end)
            if boundary >= floor:
                end = boundary
        yield value[start:end].strip()
        if end == len(value):
            break
        next_start = max(start + 1, end - overlap)
        space = value.find(' ', next_start, end)
        start = space + 1 if space >= 0 else next_start


def chunks_from_pdf(data, max_pages=150, max_chunks=400):
    require(data.startswith(b'%PDF-'), 'Файл не является PDF.')
    result = []
    try:
        reader = PdfReader(io.BytesIO(data))
        require(not reader.is_encrypted, 'PDF защищён паролем. Загрузите открытый файл.')
        require(len(reader.pages) <= max_pages, f'Максимум {max_pages} страниц.')
        for page_no, page in enumerate(reader.pages, 1):
            value = ' '.join((page.extract_text() or '').split())
            require(len(value) <= 50000, 'Слишком много текста на странице; загрузите отдельную главу.')
            for chunk in split_page(value):
                if chunk:
                    result.append((page_no, chunk))
                    require(len(result) <= max_chunks, 'Слишком много текста; загрузите отдельную главу.')
    except DomainError:
        raise
    except Exception as exc:
        raise DomainError('PDF повреждён или не читается.') from exc
    require(result, 'PDF без текстового слоя: OCR пока не поддерживается. Загрузите текстовый PDF.')
    return result


def vector_literal(v):
    require(v and len(v) <= 16000 and all(type(x) in (int, float) and math.isfinite(x) for x in v), 'Некорректный embedding.')
    try:
        values = [struct.unpack('f', struct.pack('f', x))[0] for x in v]
    except (OverflowError, struct.error) as exc:
        raise DomainError('Некорректный embedding.') from exc
    require(any(values) and all(math.isfinite(x) for x in values), 'Некорректный embedding.')
    return '[' + ','.join(str(float(x)) for x in values) + ']'


def normalize_subject(value):
    return ' '.join((value or '').casefold().replace('ё', 'е').split()) or None


def parse_metadata(caption):
    grade, sep, subject = (caption or '').partition('|')
    require(sep and grade.strip() in {str(n) for n in range(1,12)} and 1 <= len(subject.strip()) <= 100,
            'Добавьте к PDF подпись: 6 | Математика (класс от 1 до 11).')
    return subject.strip(), int(grade)


class Rag:
    def __init__(self, llm):
        self.llm = llm
        self.settings = llm.settings if hasattr(llm, 'settings') else None

    async def actor(self, s, user, *, child_only=False):
        actor = await s.get(User, user.id, populate_existing=True)
        require(actor and actor.family_id == user.family_id and actor.role in (('child',) if child_only else ('parent', 'child')))
        return actor

    async def ingest(self, s, user, title, data, subject=None, grade=None):
        actor = await self.actor(s, user)
        cfg = self.settings
        require(len(data) <= cfg.max_pdf_bytes, 'PDF слишком большой.')
        require(subject and len(subject.strip()) <= 100 and type(grade) is int and 1 <= grade <= 11, 'Укажите предмет и класс.')
        digest = hashlib.sha256(data).hexdigest()
        # Serialise uploads/deletion of a family, including calls outside Telegram.
        require(await s.get(Family, actor.family_id, with_for_update=True))
        actor = await self.actor(s, user)
        doc = await s.scalar(select(Document).where(Document.family_id == actor.family_id, Document.sha256 == digest).with_for_update())
        if doc and doc.status != 'failed':
            return doc, False
        if not doc:
            count = await s.scalar(select(func.count()).select_from(Document).where(Document.family_id == actor.family_id))
            require(count < cfg.rag_max_documents, 'Достигнут лимит учебников семьи. Удалите ненужные.')
        try:
            chunks = await asyncio.wait_for(asyncio.to_thread(chunks_from_pdf, data, cfg.rag_max_pages, cfg.rag_max_chunks), 30)
        except TimeoutError as exc:
            raise DomainError('PDF обрабатывается слишком долго. Загрузите меньший файл.') from exc
        secrets = model_secrets(cfg)
        chunks = [[n, redact_text(content, secrets)] for n, content in chunks]
        subject = normalize_subject(redact_text(subject, secrets))
        require(subject, 'Укажите предмет.')
        if doc:
            await s.execute(text('DELETE FROM document_chunks WHERE document_id=:id'), {'id': doc.id})
        else:
            doc = Document(family_id=actor.family_id, uploader_id=actor.id, sha256=digest)
            s.add(doc)
        doc.title = redact_text(title or 'Учебник.pdf', secrets)[:200]
        doc.subject, doc.grade, doc.model = subject, grade, cfg.embedding_model
        doc.status, doc.pending_chunks = 'pending', chunks
        doc.chunk_count, doc.indexed_count, doc.attempts = len(chunks), 0, 0
        doc.error, doc.next_attempt_at = None, now()
        await s.flush()
        return doc, True

    async def list_documents(self, s, user):
        actor = await self.actor(s, user)
        return (await s.scalars(select(Document).where(Document.family_id == actor.family_id).order_by(Document.id))).all()

    async def delete_document(self, s, user, document_id):
        actor = await self.actor(s, user)
        doc = await s.scalar(select(Document).where(Document.id == document_id, Document.family_id == actor.family_id).with_for_update())
        require(doc, 'Учебник не найден.')
        await s.delete(doc)  # FK removes indexed fragments, including partially indexed ones.

    async def index_next(self, sessions):
        """One committed batch per tick. Row locks exclude concurrent workers/deletion.
        A crash before commit can repeat only the in-flight external request.
        """
        cfg = self.settings
        async with sessions.begin() as s:
            eligible = (Document.status.in_(('pending', 'indexing')), Document.next_attempt_at <= now())
            family_id = await s.scalar(select(Document.family_id).where(*eligible).order_by(Document.next_attempt_at, Document.id).limit(1))
            if family_id is None or not await s.get(Family, family_id, with_for_update={'skip_locked': True}):
                return
            doc = await s.scalar(select(Document).where(*eligible, Document.family_id == family_id)
                .order_by(Document.next_attempt_at, Document.id).limit(1).with_for_update(skip_locked=True))
            if not doc:
                return
            if doc.model != cfg.embedding_model:
                doc.status, doc.error, doc.pending_chunks = 'failed', 'Модель эмбеддингов изменилась. Загрузите PDF заново.', None
                await s.execute(text('DELETE FROM document_chunks WHERE document_id=:id'), {'id': doc.id})
                doc.indexed_count = 0
                return
            batch = doc.pending_chunks[doc.indexed_count:doc.indexed_count + cfg.rag_batch_size]
            doc.status = 'indexing'
            try:
                vectors = await asyncio.wait_for(self.llm.embed([content for _, content in batch]), cfg.llm_timeout + 5)
                require(len(vectors) == len(batch) and batch and len({len(v) for v in vectors}) == 1, 'Некорректный ответ Embeddings.')
                values = [vector_literal(v) for v in vectors]
                # Check that all committed batches use the same embedding dimension.
                dim = await s.scalar(text('SELECT vector_dims(embedding) FROM document_chunks WHERE document_id=:id LIMIT 1'), {'id': doc.id})
                require(dim is None or dim == len(vectors[0]), 'Размер эмбеддингов изменился.')
            except (DomainError, TimeoutError, ValueError, TypeError, IndexError):
                doc.attempts += 1
                doc.error = 'Не удалось получить эмбеддинги.'
                if doc.attempts >= cfg.rag_max_attempts:
                    doc.status, doc.pending_chunks = 'failed', None
                    await s.execute(text('DELETE FROM document_chunks WHERE document_id=:id'), {'id': doc.id})
                    doc.indexed_count = 0
                else:
                    doc.next_attempt_at = now() + timedelta(seconds=15 * 2 ** (doc.attempts - 1))
                return
            for (page, content), vector in zip(batch, values):
                await s.execute(text('''INSERT INTO document_chunks(document_id,family_id,uploader_id,title,page,content,model,embedding)
                    VALUES (:id,:family,:uploader,:title,:page,:content,:model,CAST(:v AS vector))'''),
                    dict(id=doc.id, family=doc.family_id, uploader=doc.uploader_id, title=doc.title, page=page, content=content, model=doc.model, v=vector))
            doc.indexed_count += len(batch)
            doc.attempts, doc.error, doc.next_attempt_at = 0, None, now()
            if doc.indexed_count == doc.chunk_count:
                doc.status, doc.pending_chunks = 'ready', None

    async def retrieve(self, s, user, query, *, subject=None, grade=None):
        actor = await self.actor(s, user, child_only=True)
        cfg = self.settings
        grade = actor.grade  # never trust a grade supplied by a model
        subject = normalize_subject(subject)
        params = dict(family=actor.family_id, model=cfg.embedding_model, subject=subject, grade=grade)
        scope = '''FROM document_chunks c JOIN documents d ON c.document_id=d.id AND c.family_id=d.family_id
            WHERE d.family_id=:family AND d.status='ready' AND c.model=:model
            AND (CAST(:subject AS text) IS NULL OR d.subject IS NULL OR d.subject=:subject)
            AND (d.grade IS NULL OR d.grade=CAST(:grade AS integer))'''
        if not await s.scalar(text('SELECT 1 ' + scope + ' LIMIT 1'), params):
            return []
        try:
            vectors = await asyncio.wait_for(self.llm.embed([query]), cfg.llm_timeout + 5)
            require(len(vectors) == 1, 'Некорректный ответ Embeddings.')
            v = vectors[0]
            literal = vector_literal(v)
            mode = await self.llm.budget_mode()
        except (DomainError, TimeoutError, ValueError, TypeError, IndexError):
            return []
        limit = min(cfg.rag_top_k, 2 if mode == 'critical' else 3 if mode in ('economy', 'unknown') else cfg.rag_top_k)
        params.update(dim=len(v), v=literal, limit=limit, threshold=cfg.rag_min_similarity)
        # CASE avoids applying cosine distance to legacy vectors of a different dimension.
        distance = 'CASE WHEN vector_dims(c.embedding)=:dim THEN c.embedding <=> CAST(:v AS vector) END'
        exact = '((CAST(:subject AS text) IS NULL OR d.subject=:subject) AND (CAST(:grade AS integer) IS NULL OR d.grade=:grade))'
        rank = f'CASE WHEN {exact} THEN 0 ELSE 1 END'
        rows = await s.execute(text(f'SELECT d.title,c.page,c.content,{rank} AS tier ' + scope +
            f' AND (1 - ({distance})) >= :threshold ORDER BY tier, ({distance}), c.id LIMIT :limit'), params)
        matches = [dict(row) for row in rows.mappings()]
        return [{k: row[k] for k in ('title', 'page', 'content')} for row in matches if row['tier'] == matches[0]['tier']]
