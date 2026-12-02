from typing import Protocol
from datetime import date

class DiaryProvider(Protocol):
    async def homework(self,day:date,subject:str|None=None)->list[dict]: ...
    async def schedule(self,day:date)->list[dict]: ...

class MockDiaryProvider:
    async def schedule(self,day):
        if day.weekday()>=5: return []
        return [{'title':title,'time':day.isoformat()+'T'+clock,'calendar':'school','source':'Демонстрационный дневник'} for clock,title in [('08:30','Математика'),('09:25','Русский язык'),('10:20','Английский язык')]]
    async def homework(self,day,subject=None):
        rows=[{'subject':'Математика','task':'Повторить обыкновенные дроби, № 245–246'}, {'subject':'Русский язык','task':'Упражнение 18, повторить правило'}, {'subject':'Английский язык','task':'Выучить 10 слов'}]
        return [dict(x,date=day.isoformat(),source='Демонстрационный дневник') for x in rows if not subject or subject.casefold() in x['subject'].casefold()]

class DisabledDiaryProvider:
    async def schedule(self,day): return []
    async def homework(self,day,subject=None): return [{'source':'Дневник не подключен'}]


class PostgresDiaryProvider:
    """One provider instance per authorized child; external providers implement the read protocol."""
    def __init__(self, session, child_id, tz, demo=False, grade=None):
        self.s = session
        self.child_id = child_id
        self.tz = tz
        self.grade = grade
        self.source = 'Демонстрационный дневник' if demo else 'Электронный дневник'

    async def entries(self, day, kind):
        from sqlalchemy import select
        from app.domain.models import DiaryEntry
        return (await self.s.scalars(select(DiaryEntry).where(
            DiaryEntry.child_id==self.child_id, DiaryEntry.day==day,
            DiaryEntry.kind==kind).order_by(DiaryEntry.clock, DiaryEntry.id))).all()

    async def schedule(self, day):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        def stamp(clock):
            return datetime.fromisoformat(f'{day}T{clock}').replace(tzinfo=ZoneInfo(self.tz)).isoformat()
        return [{'diary_id':e.id,'title':e.subject,'time':stamp(e.clock),
            'end_time':stamp(e.end_clock),'grade':self.grade,'calendar':'school','source':self.source}
            for e in await self.entries(day,'lesson')]

    async def homework(self, day, subject=None):
        return [{'diary_id':e.id,'subject':e.subject,'task':e.content,'date':str(day),'grade':self.grade,'source':self.source}
            for e in await self.entries(day,'homework') if not subject or subject.casefold() in e.subject.casefold()]


async def seed_demo(svc, child_id):
    """Only called by the explicit demo command, never seed real families."""
    from datetime import timedelta
    from sqlalchemy import select
    from app.domain.models import DiaryEntry, User
    from app.domain.services import require
    svc.parent(); require(svc.f.is_demo)
    cid=await svc.target(child_id)
    # Seed only empty days in this seven-day window; never overwrite existing records.
    await svc.s.get(User,cid,with_for_update=True)
    for i in range(7):
        day=svc.today+timedelta(days=i)
        if day.weekday()>=5 or await svc.s.scalar(select(DiaryEntry.id).where(DiaryEntry.child_id==cid,DiaryEntry.day==day).limit(1)): continue
        for subject,clock,end,homework in [
            ('Математика','08:30','09:15','Повторить дроби, упражнения 245–246'),
            ('Русский язык','09:25','10:10','Упражнение 18'),
            ('Английский язык','10:20','11:05','Выучить 10 слов')]:
            await svc.write_diary('lesson',str(day),subject,child_id,clock,end)
            await svc.write_diary('homework',str(day),subject,child_id,content=homework)
