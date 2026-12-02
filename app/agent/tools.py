from dataclasses import dataclass
from pydantic import BaseModel, ConfigDict, Field, create_model, model_validator
from app.agent.schemas import Day, Clock, Timestamp, Weekdays
from typing import Literal, Annotated
from app.domain.services import DomainError
from app.integrations.weather import weather
from app.integrations.diary import DisabledDiaryProvider, MockDiaryProvider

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

class Args(BaseModel):
    model_config=ConfigDict(extra='forbid')
    @model_validator(mode='after')
    def dependent_fields(self):
        if getattr(self,'recurrence',None)=='weekdays' and not getattr(self,'weekdays',None):
            raise ValueError('Укажите дни недели')
        if getattr(self,'action',None)=='move' and not getattr(self,'new_time',None):
            raise ValueError('Укажите новое время')
        if getattr(self,'action',None)=='cancel' and getattr(self,'new_time',None) is not None:
            raise ValueError('При отмене новое время не нужно')
        return self

def tool(name,group,description,method,roles=('parent','child'),/,**fields):
    return Tool(name,group,description,create_model(name+'Args',__base__=Args,**fields),method,roles)
S=(str,Field(min_length=1,max_length=400)); ID=(int,Field(strict=True,gt=0,description='ID из результата разрешенного чтения')); CHILD=(str|None,Field(default=None,min_length=1,max_length=32,description='Публичный ID связанного школьника; не угадывать')); P=('parent',); C=('child',)
TOOLS={x.name:x for x in [
 tool('get_children','family','Список доступных детей с ID','children',P),
 tool('get_tasks','family','Активные поручения и ID экземпляров','tasks',child_id=CHILD),
 tool('create_task','family','Создать поручение. day YYYY-MM-DD, clock HH:MM; weekdays 0=понедельник. Для повторения используй recurrence.','create_task',P,description=S,day=(Day,...),clock=(Clock,...),child_id=CHILD,recurrence=(Literal['once','daily','weekly','weekdays'],'once'),weekdays=(Weekdays|None,None),reminder=(int,Field(0,strict=True,ge=0,le=10080,description="За сколько минут напомнить; 0 — без напоминания"))),
 tool('mark_task_done','family','Отметить конкретный occurrence. Сначала получи список, при неоднозначности уточни.','done',C,oid=ID),
 tool('confirm_task','family','Подтвердить выполненное поручение','confirm',P,oid=ID,comment=(str,Field('',max_length=500))),
 tool('skip_occurrence','family','Пропустить экземпляр','skip',P,oid=ID),
 tool('change_recurrence','family','Изменить правило повторения серии на будущее','change_recurrence',P,task_id=ID,recurrence=(Literal['daily','weekly','weekdays'],...),weekdays=(Weekdays|None,None)),
 tool('cancel_task_series','family','Отменить серию поручений','cancel_task',P,task_id=ID),
 tool('get_shopping_list','family','Семейный список покупок','shopping'),
 tool('add_to_shopping_list','family','Добавить покупку','add_item',title=S),
 tool('change_shopping_item','family','Отметить покупку или удалить по ID','change_item',item_id=ID,action=(Literal['buy','delete'],...)),
 tool('get_calendar_events','calendar','События за дату или 1–7 дней. day YYYY-MM-DD; без даты — сегодня.','events',day=(Day|None,None),days=(int,Field(1,strict=True,ge=1,le=7)),calendar=(Literal['both','school','family'],'both'),child_id=CHILD),
 tool('create_calendar_event','calendar','Создать событие; starts_at ISO 8601 с местным временем','create_event',title=S,starts_at=(Timestamp,...),calendar=(Literal['school','family'],'family'),child_id=CHILD),
 tool('change_calendar_event','calendar','Перенос или отмена по ID. new_time ISO при переносе.','event_change',event_id=ID,action=(Literal['move','cancel'],...),new_time=(Timestamp|None,None)),
 tool('approve_calendar_change','calendar','Подтвердить или отклонить запрос','approve',P,change_id=ID,accept=(bool,...)),
 tool('set_reminder','calendar','Будильник/одноразовое напоминание; when ISO 8601','remind',title=S,when=(Timestamp,...)),
 tool('set_recurring_reminder','calendar','Повторяющееся личное напоминание; day YYYY-MM-DD, clock HH:MM','recurring_reminder',title=S,day=(Day,...),clock=(Clock,...),recurrence=(Literal['daily','weekly','weekdays'],'daily'),weekdays=(Weekdays|None,None)),
 tool('get_recurring_reminders','calendar','Список личных повторяющихся напоминаний','reminders'),
 tool('cancel_recurring_reminder','calendar','Отменить личное повторяющееся напоминание','cancel_reminder',rule_id=ID),
 tool('get_diary_schedule','calendar','Расписание уроков из электронного дневника за day YYYY-MM-DD','diary_schedule',day=(Day|None,None)),
 tool('get_homework','calendar','Дневник за день (если подключен); day YYYY-MM-DD','diary',day=(Day|None,None),subject=(str|None,Field(None,max_length=100))),
 tool('get_weather','calendar','Прогноз по городу профиля, day YYYY-MM-DD','weather',day=(Day|None,None)),
 tool('set_city','family','Изменить город семейного профиля','city',P,city=S),
 tool('get_reports','family','Отчеты по связанному ребенку','reports',P,child_id=CHILD),
 tool('explain_homework_topic','tutor','Объяснить тему, сразу создать 2–5 контрольных вопросов','lesson',C,topic=S,subject=(str,Field('',max_length=100)),count=(int,Field(3,strict=True,ge=2,le=5))),
 tool('get_pending_questions','tutor','Получить последнюю незавершенную учебную сессию','pending',C),
 tool('evaluate_control_answers','tutor','Проверить ответы по session_id. Передай фактические ответы ученика; все вопросы должны быть отвечены.','evaluate',C,session_id=ID,answers=(list[Annotated[str,Field(min_length=1,max_length=2000)]],Field(min_length=2,max_length=5))),
]}

# Calendar approvals must come from a Telegram command/button, never an LLM.
HUMAN_ONLY = frozenset({'approve_calendar_change'})

class Registry:
    def __init__(self,diary,tutor,settings=None): self.diary=diary; self.tutor=tutor; self.settings=settings
    def definitions(self,role): return [t.definition() for t in TOOLS.values() if role in t.roles and t.group!='control' and t.name not in HUMAN_ONLY]
    def diary_for(self,svc):
        if isinstance(self.diary,MockDiaryProvider) and self.settings is not None and not svc.f.is_demo:
            return DisabledDiaryProvider()
        return self.diary
    async def execute(self,svc,name,args):
        t=TOOLS.get(name)
        if not t or name in HUMAN_ONLY or t.group=='control' or svc.u.role not in t.roles: raise DomainError('Инструмент недоступен для вашей роли.')
        parsed=t.schema.model_validate(args).model_dump()
        if t.method in ('events','diary_schedule','diary','weather') and parsed.get('day') is None: parsed['day']=svc.today.isoformat()
        if t.method=='diary_schedule':
            from datetime import date
            return await self.diary_for(svc).schedule(date.fromisoformat(parsed['day']))
        if t.method=='diary':
            from datetime import date
            return await self.diary_for(svc).homework(date.fromisoformat(parsed['day']),parsed['subject'])
        if t.method=='weather':
            from datetime import date,timedelta
            day=date.fromisoformat(parsed['day'])
            if not svc.today<=day<=svc.today+timedelta(days=6): raise DomainError('Прогноз доступен на ближайшие семь дней.')
            return await weather(svc.f.city,parsed['day'])
        if t.method=='event_change' and self.settings is not None: return await svc.event_change(**parsed,approval_hours=self.settings.approval_hours)
        if t.group=='tutor': return await getattr(self.tutor,t.method)(svc,**parsed)
        return await getattr(svc,t.method)(**parsed)

# Only these methods are safe to run concurrently in independent DB sessions.
# Control is handled by the graph, never by a domain service.
TOOLS['request_clarification']=tool('request_clarification','control','Остановить действие и уточнить отсутствующий или неоднозначный параметр. target — разрешенный инструмент; arguments — только уже известные параметры; field — имя уточняемого поля. Не выдумывай данные.', 'clarify', target=(str,Field(min_length=1,max_length=80)), arguments=(dict,Field(default_factory=dict)), field=(str,Field(min_length=1,max_length=40)), query=(str,Field('',max_length=200)))

READ_ONLY = frozenset({'get_children','get_shopping_list','get_calendar_events',
    'get_recurring_reminders','get_diary_schedule','get_homework','get_weather',
    'get_reports','get_pending_questions'})
