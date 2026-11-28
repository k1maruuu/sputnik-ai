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
