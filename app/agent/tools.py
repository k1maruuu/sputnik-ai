from dataclasses import dataclass
from pydantic import BaseModel, ConfigDict, Field, create_model
from typing import Literal
from app.domain.services import DomainError
from app.integrations.weather import weather

@dataclass
class Tool:
    name:str
    group:str
    description:str
    schema:type[BaseModel]
    method:str
    roles:tuple[str,...]
    def definition(self):
        return {'type':'function','function':{'name':self.name,'description':self.description,'parameters':self.schema.model_json_schema()}}

def tool(name,group,description,method,roles=('parent','child'),/,**fields):
    return Tool(name,group,description,create_model(name+'Args',__config__=ConfigDict(extra='forbid'),**fields),method,roles)
S=(str,Field(min_length=1,max_length=400)); ID=(int,Field(gt=0)); CHILD=(str|None,None); P=('parent',); C=('child',)
TOOLS={x.name:x for x in [
 tool('get_children','family','Список доступных детей с ID','children',P),
 tool('get_tasks','family','Активные поручения и ID экземпляров','tasks',child_id=CHILD),
 tool('create_task','family','Создать поручение. day YYYY-MM-DD, clock HH:MM; weekdays 0=понедельник. Для повторения используй recurrence.','create_task',P,description=S,day=S,clock=S,child_id=CHILD,recurrence=(Literal['once','daily','weekly','weekdays'],'once'),weekdays=(list[int]|None,None),reminder=(int,0)),
 tool('mark_task_done','family','Отметить конкретный occurrence. Сначала получи список, при неоднозначности уточни.','done',C,oid=ID),
 tool('confirm_task','family','Подтвердить выполненное поручение','confirm',P,oid=ID,comment=(str,'')),
 tool('skip_occurrence','family','Пропустить экземпляр','skip',P,oid=ID),
 tool('change_recurrence','family','Изменить правило повторения серии на будущее','change_recurrence',P,task_id=ID,recurrence=(Literal['daily','weekly','weekdays'],...),weekdays=(list[int]|None,None)),
 tool('cancel_task_series','family','Отменить серию поручений','cancel_task',P,task_id=ID),
 tool('get_shopping_list','family','Семейный список покупок','shopping'),
 tool('add_to_shopping_list','family','Добавить покупку','add_item',title=S),
 tool('change_shopping_item','family','Отметить покупку или удалить по ID','change_item',item_id=ID,action=(Literal['buy','delete'],...)),
 tool('get_calendar_events','calendar','События за дату или 1–7 дней. day YYYY-MM-DD.','events',day=S,days=(int,1),calendar=(Literal['both','school','family'],'both'),child_id=CHILD),
 tool('create_calendar_event','calendar','Создать событие; starts_at ISO 8601 с местным временем','create_event',title=S,starts_at=S,calendar=(Literal['school','family'],'family'),child_id=CHILD),
 tool('change_calendar_event','calendar','Перенос или отмена по ID. new_time ISO при переносе.','event_change',event_id=ID,action=(Literal['move','cancel'],...),new_time=(str|None,None)),
 tool('approve_calendar_change','calendar','Подтвердить или отклонить запрос','approve',P,change_id=ID,accept=(bool,True)),
 tool('set_reminder','calendar','Будильник/одноразовое напоминание; when ISO 8601','remind',title=S,when=S),
 tool('set_recurring_reminder','calendar','Повторяющееся личное напоминание; day YYYY-MM-DD, clock HH:MM','recurring_reminder',title=S,day=S,clock=S,recurrence=(Literal['daily','weekly','weekdays'],'daily'),weekdays=(list[int]|None,None)),
 tool('get_recurring_reminders','calendar','Список личных повторяющихся напоминаний','reminders'),
 tool('cancel_recurring_reminder','calendar','Отменить личное повторяющееся напоминание','cancel_reminder',rule_id=ID),
 tool('get_diary_schedule','calendar','Расписание уроков из электронного дневника за day YYYY-MM-DD','diary_schedule',day=S),
 tool('get_homework','calendar','Дневник за день (если подключен); day YYYY-MM-DD','diary',day=S,subject=(str|None,None)),
 tool('get_weather','calendar','Прогноз по городу профиля, day YYYY-MM-DD','weather',day=S),
 tool('set_city','family','Изменить город семейного профиля','city',P,city=S),
 tool('get_reports','family','Отчеты по связанному ребенку','reports',P,child_id=CHILD),
 tool('explain_homework_topic','tutor','Объяснить тему, сразу создать 2–5 контрольных вопросов','lesson',C,topic=S,subject=(str,''),count=(int,3)),
 tool('get_pending_questions','tutor','Получить последнюю незавершенную учебную сессию','pending',C),
 tool('evaluate_control_answers','tutor','Проверить ответы по session_id. Передай фактические ответы ученика; все вопросы должны быть отвечены.','evaluate',C,session_id=ID,answers=(list[str],Field(min_length=2,max_length=5))),
]}

class Registry:
    def __init__(self,diary,tutor): self.diary=diary; self.tutor=tutor
    def definitions(self,role): return [t.definition() for t in TOOLS.values() if role in t.roles]
    async def execute(self,svc,name,args):
        t=TOOLS.get(name)
        if not t or svc.u.role not in t.roles: raise DomainError('Инструмент недоступен для вашей роли.')
        parsed=t.schema.model_validate(args).model_dump()
        if t.method=='diary_schedule':
            from datetime import date
            return await self.diary.schedule(date.fromisoformat(parsed['day']))
        if t.method=='diary':
            from datetime import date
            return await self.diary.homework(date.fromisoformat(parsed['day']),parsed['subject'])
        if t.method=='weather':
            from datetime import date,timedelta
            day=date.fromisoformat(parsed['day'])
            if not svc.today<=day<=svc.today+timedelta(days=6): raise DomainError('Прогноз доступен на ближайшие семь дней.')
            return await weather(svc.f.city,parsed['day'])
        if t.group=='tutor': return await getattr(self.tutor,t.method)(svc,**parsed)
        return await getattr(svc,t.method)(**parsed)

# Only these methods are safe to run concurrently in independent DB sessions.
READ_ONLY = frozenset({'get_children','get_shopping_list','get_calendar_events',
    'get_recurring_reminders','get_diary_schedule','get_homework','get_weather',
    'get_reports','get_pending_questions'})
