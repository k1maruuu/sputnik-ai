import asyncio, io, math
from pypdf import PdfReader
from sqlalchemy import text
from app.domain.services import DomainError, require
from app.domain.models import User, Family
from app.security import redact_text, model_secrets

def chunks_from_pdf(data):
    reader=PdfReader(io.BytesIO(data)); result=[]
    if len(reader.pages)>150: raise DomainError('Максимум 150 страниц.')
    for n,page in enumerate(reader.pages,1):
        value=' '.join((page.extract_text() or '').split())[:50000]
        for i in range(0,len(value),1000):
            chunk=value[max(0,i-150):i+1000]
            if chunk.strip(): result.append((n,chunk))
    if not result: raise DomainError('PDF без текстового слоя: OCR пока не поддерживается.')
    if len(result)>400: raise DomainError('Слишком много текста; загрузите отдельную главу.')
    return result

def vector_literal(v):
    if not v or not all(math.isfinite(x) for x in v): raise DomainError('Некорректный embedding.')
    return '['+','.join(str(float(x)) for x in v)+']'

class Rag:
    def __init__(self,llm): self.llm=llm
    async def ingest(self,s,user,title,data):
        actor=await s.get(User,user.id)
        require(actor and actor.role=='parent' and actor.family_id==user.family_id,'Учебники загружает родитель.')
        if len(data)>self.llm.settings.max_pdf_bytes: raise DomainError('PDF слишком большой.')
        chunks=await asyncio.wait_for(asyncio.to_thread(chunks_from_pdf,data),30)
        secrets=model_secrets(self.llm.settings)
        chunks=[(n,redact_text(content,secrets)) for n,content in chunks]
        title=redact_text(title,secrets)
        for i in range(0,len(chunks),16):
            batch=chunks[i:i+16]; vectors=await self.llm.embed([x[1] for x in batch]);
            if len(vectors)!=len(batch): raise DomainError('Не все эмбеддинги получены.')
            for (page,content),v in zip(batch,vectors):
                await s.execute(text('INSERT INTO document_chunks(family_id,uploader_id,title,page,content,model,embedding) VALUES (:family,:uploader,:title,:page,:content,:model,CAST(:v AS vector))'),dict(family=actor.family_id,uploader=actor.id,title=title[:200],page=page,content=content,model=self.llm.settings.embedding_model,v=vector_literal(v)))
        return len(chunks)
    async def retrieve(self,s,user,query):
        actor=await s.get(User,user.id)
        require(actor and actor.role=='child' and actor.family_id==user.family_id)
        family_id=actor.family_id
        model=self.llm.settings.embedding_model
        exists=await s.scalar(text('SELECT 1 FROM document_chunks WHERE family_id=:family AND model=:model LIMIT 1'),{'family':family_id,'model':model})
        if not exists: return []
        v=(await self.llm.embed([query]))[0]
        mode=await self.llm.budget_mode()
        limit=2 if mode=='critical' else 3 if mode in ('economy','unknown') else 4
        rows=await s.execute(text('SELECT title,page,content FROM document_chunks WHERE family_id=:family AND model=:model AND vector_dims(embedding)=:dim ORDER BY embedding <=> CAST(:v AS vector) LIMIT :limit'),dict(family=family_id,model=model,dim=len(v),v=vector_literal(v),limit=limit))
        return [dict(x) for x in rows.mappings()]
