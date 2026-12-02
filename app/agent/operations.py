"""Request-scoped durable receipts. The operation and domain write share one transaction."""
import hashlib
import json
from datetime import timedelta
from sqlalchemy import select, delete, text
from app.domain.models import AgentRequest, AgentOperation, now
from app.domain.services import DomainError


def stable_id(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def operation_id(request_id, name, args):
    return stable_id(request_id, name, args)


class Journal:
    def __init__(self, sessions):
        self.sessions = sessions

    async def lock(self, session, rid):
        # Transaction-scoped lock, released even on disconnect/cancellation.
        key = int.from_bytes(bytes.fromhex(rid)[:8], 'big', signed=True)
        return await session.scalar(text('SELECT pg_try_advisory_xact_lock(:key)'), {'key': key})

    async def start(self, rid, user):
        async with self.sessions.begin() as s:
            row = await s.get(AgentRequest, rid)
            if row:
                if row.user_id != user.id or row.family_id != user.family_id:
                    raise DomainError('Запрос недоступен.')
                return row, False
            row = AgentRequest(id=rid, user_id=user.id, family_id=user.family_id, trace={}, status='running')
            s.add(row)
            return row, True

    async def receipts(self, rid):
        async with self.sessions() as s:
            rows = (await s.scalars(select(AgentOperation).where(AgentOperation.request_id==rid).order_by(AgentOperation.created_at, AgentOperation.id))).all()
            return [(row.tool, row.result) for row in rows]

    async def finish(self, rid, answer, status, trace):
        async with self.sessions.begin() as s:
            row = await s.get(AgentRequest, rid)
            row.answer, row.status, row.trace = answer, status, trace

    async def find(self, rid, name, args):
        async with self.sessions() as s:
            row=await s.get(AgentOperation,operation_id(rid,name,args))
            return row.result if row else None

    async def mutate(self, session, rid, name, args, execute):
        oid = operation_id(rid, name, args)
        prior = await session.get(AgentOperation, oid)
        if prior: return prior.result
        result = await execute()
        if not isinstance(result, dict) or 'error' in result:
            raise DomainError('Инструмент не подтвердил операцию.')
        result = json.loads(json.dumps(result, ensure_ascii=False, default=str))
        session.add(AgentOperation(id=oid, request_id=rid, tool=name, result=result))
        await session.flush()
        return result


async def purge_journal(sessions, days):
    journal=Journal(sessions)
    async with sessions.begin() as s:
        stale=(await s.scalars(select(AgentRequest.id).where(AgentRequest.created_at < now()-timedelta(days=days)).order_by(AgentRequest.created_at).limit(500))).all()
        for rid in stale:
            if await journal.lock(s,rid): await s.execute(delete(AgentRequest).where(AgentRequest.id==rid))
