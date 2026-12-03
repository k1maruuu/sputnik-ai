import time
from dataclasses import dataclass
from pydantic import BaseModel, ConfigDict, Field, create_model, model_validator
from pydantic.json_schema import GenerateJsonSchema
from app.agent.schemas import Day, Clock, Timestamp, Weekdays, result_contract
from app import observability as obs
from typing import Literal, Annotated
from app.domain.services import DomainError, local_dt
from app.integrations.weather import weather
from app.integrations.diary import DisabledDiaryProvider, MockDiaryProvider

class ToolSchema(GenerateJsonSchema):
    def field_title_should_be_set(self, schema):
        return False

    def model_schema(self, schema):
        result = super().model_schema(schema)
        result.pop('title', None)
        return result


@dataclass
class Tool:
    name:str
    group:str
    description:str
    schema:type[BaseModel]
    method:str
    roles:tuple[str,...]
    def definition(self):
        return {'type':'function','function':{'name':self.name,'description':self.description,'parameters':self.schema.model_json_schema(schema_generator=ToolSchema)}}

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
        if getattr(self,'period',None)=='custom' or getattr(self,'start',None) or getattr(self,'end',None):
            if not getattr(self,'start',None) or not getattr(self,'end',None):
                raise ValueError('Укажите обе даты отчета')
        return self

def tool(name,group,description,method,roles=('parent','child'),/,**fields):
    return Tool(name,group,description,create_model(name+'Args',__base__=Args,**fields),method,roles)
S=(str,Field(min_length=1,max_length=400)); ID=(int,Field(strict=True,gt=0,description='ID из результата разрешенного чтения')); CHILD=(str|None,Field(default=None,min_length=1,max_length=32,description='Публичный ID связанного школьника; не угадывать')); P=('parent',); C=('child',)
TOOLS={x.name:x for x in [
 tool('create_invitation','family','Создать одноразовое приглашение в семью для школьника или второго родителя. Только по просьбе пригласить/подключить участника, не для назначения поручения. Код выдаётся ботом после записи.','create_invitation',P,invite_role=(Literal['child','parent'],...)),
 tool('get_invitations','family','Посмотреть действующие приглашения семьи, начиная с последнего.','get_invitations',P),
 tool('revoke_invitation','family','Отозвать действующее приглашение по публичному ID из списка. Не угадывать. Требует подтверждения.','revoke_invitation',P,invitation_id=(str,Field(pattern=r'^[0-9a-f]{16}$'))),
 tool('get_school_plan','family','Подготовка к школе: получить расписание, ДЗ, погоду, события и поручения на указанную дату; использовать для единого плана и рекомендаций.','school_plan',day=(Day,...),child_id=CHILD),
 tool('create_task_after_school','family','Создать разовое поручение через offset_minutes после окончания уроков; сервер вычисляет время. clock только при отсутствии расписания, если родитель явно назвал время поручения. reminder 0 отключает; по умолчанию 15 минут.','task_after_school',P,description=S,day=(Day,...),offset_minutes=(int,Field(strict=True,ge=0,le=1440)),child_id=CHILD,clock=(Clock|None,None),reminder=(int|None,Field(None,strict=True,ge=0,le=10080))),
 tool('set_morning_summary','calendar','Регулярная динамическая утренняя сводка для себя, каждый день в указанное время, day — дата начала, по умолчанию сегодня или завтра, если время прошло.','morning_summary',day=(Day|None,None),clock=(Clock,...)),
 tool('prepare_diary_lesson','tutor','Подготовиться к уроку по фактическому ДЗ из дневника на дату и предмет; при нескольких записях сервер уточняет выбор.','prepare_lesson',C,day=(Day,...),subject=(str,Field(min_length=1,max_length=100)),homework_id=(int|None,Field(None,strict=True,gt=0)),count=(int,Field(3,strict=True,ge=2,le=5))),
 tool('get_parents','family','Связанные родители школьника: label — обращение для текущего ребёнка, name — имя, id — только для параметров инструментов.','parent_profiles',C),
 tool('set_parent_alias','family','По явной просьбе школьника сохранить его личное обращение к связанному родителю. Сначала get_parents, при нескольких совпадениях уточни выбор. alias=null сбрасывает обращение.','set_parent_alias',C,parent_id=(str,Field(min_length=1,max_length=32)),alias=(str|None,Field(...,min_length=1,max_length=40))),
 tool('get_children','family','Список доступных школьников: label — имя или псевдоним для пользователя, id — только для параметров инструментов','children',P),
 tool('get_family_members','family','Кто входит в семью в Спутнике и кто текущий пользователь. you содержит имя, роль родителя или школьника и класс, members содержит доступных участников. Школьник получает список связанных родителей. Применяй для «Кто в моей семье?», «Кем я здесь числюсь?» и для вопросов, где это сочетается с другими данными.','family_members'),
 tool('get_tasks','family','Активные поручения, автор и ID экземпляров. Если школьник спрашивает о поручениях конкретного родителя, сначала get_parents, затем parent_id.','tasks',child_id=CHILD,parent_id=(str|None,Field(None,min_length=1,max_length=32))),
 tool('create_task','family','Создать поручение школьнику (в том числе выполнить ДЗ). day YYYY-MM-DD, clock — дедлайн HH:MM; reminder — минут до дедлайна, уведомление получает школьник. Если просили напомнить школьнику, а интервал не задан, 15 минут. weekdays 0=понедельник. Для повторения используй recurrence.','create_task',P,description=S,day=(Day,...),clock=(Clock,...),child_id=CHILD,recurrence=(Literal['once','daily','weekly','weekdays'],'once'),weekdays=(Weekdays|None,None),reminder=(int,Field(0,strict=True,ge=0,le=10080,description="За сколько минут напомнить; 0 — без напоминания"))),
 tool('mark_task_done','family','Отметить конкретный occurrence. Сначала получи список, при неоднозначности уточни.','done',C,oid=ID),
 tool('confirm_task','family','Подтвердить выполненное поручение','confirm',P,oid=ID,comment=(str,Field('',max_length=500))),
 tool('comment_task','family','Оставить отдельный комментарий к поручению по ID экземпляра','comment_task',P,oid=ID,comment=(str,Field(min_length=1,max_length=500))),
 tool('skip_occurrence','family','Пропустить экземпляр','skip',P,oid=ID),
 tool('get_transferable_tasks','family','Список активных поручений всех связанных школьников, включая будущие, с ID серии и именем. Использовать для поиска перед переназначением.','transferable_tasks',P),
 tool('reassign_task','family','Переназначить существующее активное поручение другому связанному школьнику. Получи task_id из get_transferable_tasks и явный child_id из get_children. Переносится только невыполненная работа, история остаётся у исходного ребёнка. Требуется подтверждение.','reassign_task',P,task_id=ID,child_id=(str,Field(min_length=1,max_length=32))),
 tool('change_recurrence','family','Изменить правило повторения серии на будущее','change_recurrence',P,task_id=ID,recurrence=(Literal['daily','weekly','weekdays'],...),weekdays=(Weekdays|None,None)),
 tool('cancel_task_series','family','Отменить серию поручений','cancel_task',P,task_id=ID),
 tool('get_shopping_list','family','Семейный список покупок. Для вопроса школьника о покупках конкретного родителя сначала get_parents, затем передай parent_id; старые покупки без автора не попадут в фильтр.','shopping',parent_id=(str|None,Field(None,min_length=1,max_length=32))),
 tool('add_to_shopping_list','family','Добавить один товар; совпадения требуют подтверждения','add_item',title=(str,Field(min_length=1,max_length=200))),
 tool('add_shopping_items','family','Добавить несколько товаров одной операцией; совпадения требуют подтверждения','add_items',titles=(list[Annotated[str,Field(min_length=1,max_length=200)]],Field(min_length=1,max_length=20))),
 tool('change_shopping_item','family','Отметить покупку или удалить по ID','change_item',item_id=ID,action=(Literal['buy','delete'],...)),
 tool('get_calendar_events','calendar','Объединенные события личного/семейного календаря и уроки дневника за дату или 1–7 дней. day YYYY-MM-DD; без даты — сегодня.','events',day=(Day|None,None),days=(int,Field(1,strict=True,ge=1,le=7)),calendar=(Literal['both','school','family'],'both'),child_id=CHILD),
 tool('create_calendar_event','calendar','Создать событие; starts_at ISO 8601 с местным временем','create_event',title=S,starts_at=(Timestamp,...),calendar=(Literal['school','family'],'family'),child_id=CHILD,reminder_minutes=(int,Field(30,strict=True,ge=0,le=10080,description='Минут до события; 0 отключает напоминание'))),
 tool('reassign_calendar_event','calendar','Переназначить будущее личное событие другому школьнику. Только создавший событие родитель; ID события из get_calendar_events, ребёнка из get_children; подтверждение обязательно.','reassign_event',P,event_id=ID,child_id=(str,Field(min_length=1,max_length=32))),
 tool('change_calendar_event','calendar','Перенос или отмена по ID. new_time ISO при переносе.','event_change',event_id=ID,action=(Literal['move','cancel'],...),new_time=(Timestamp|None,None)),
 tool('get_pending_calendar_changes','calendar','Ожидающие согласования собственные запросы и запросы к создателю','pending_event_changes'),
 tool('set_event_reminder','calendar','Изменить напоминание своего события; 0 отключает','event_reminder',event_id=ID,reminder_minutes=(int,Field(strict=True,ge=0,le=10080))),
 tool('approve_calendar_change','calendar','Подтвердить или отклонить запрос','approve',P,change_id=ID,accept=(bool,...)),
 tool('set_reminder','calendar','Личный будильник/одноразовое напоминание только текущему пользователю; when ISO 8601. Не использовать для уведомления школьника о поручении родителя.','remind',title=S,when=(Timestamp,...)),
 tool('set_recurring_reminder','calendar','Повторяющееся личное напоминание; day YYYY-MM-DD, clock HH:MM','recurring_reminder',title=S,day=(Day,...),clock=(Clock,...),recurrence=(Literal['daily','weekly','weekdays'],'daily'),weekdays=(Weekdays|None,None)),
 tool('get_recurring_reminders','calendar','Список всех активных личных напоминаний, разовых и повторяющихся','reminders'),
 tool('cancel_recurring_reminder','calendar','Отменить личное напоминание любого типа','cancel_reminder',rule_id=ID),
 tool('edit_reminder','calendar','Изменить личное напоминание, сохрани неизменяемые поля из чтения','edit_reminder',rule_id=ID,title=S,day=(Day,...),clock=(Clock,...),recurrence=(Literal['once','daily','weekly','weekdays'],...),weekdays=(Weekdays|None,None)),
 tool('get_diary_schedule','calendar','Расписание уроков из дневника на 1–7 дней','diary_schedule',day=(Day|None,None),days=(int,Field(1,strict=True,ge=1,le=7)),child_id=CHILD),
 tool('get_homework','calendar','Домашние задания из дневника на 1–7 дней, по предмету','diary',day=(Day|None,None),subject=(str|None,Field(None,max_length=100)),days=(int,Field(1,strict=True,ge=1,le=7)),child_id=CHILD),
 tool('save_diary_lesson','calendar','Создать или изменить урок в дневнике ребенка. Для изменения передай diary_id из чтения как entry_id и все поля','save_lesson',P,day=(Day,...),subject=(str,Field(min_length=1,max_length=100)),clock=(Clock,...),end_clock=(Clock,...),child_id=CHILD,entry_id=(int|None,Field(None,strict=True,gt=0))),
 tool('save_diary_homework','calendar','Создать или изменить домашнее задание. Для изменения передай diary_id из чтения как entry_id и все поля','save_homework',P,day=(Day,...),subject=(str,Field(min_length=1,max_length=100)),content=(str,Field(min_length=1,max_length=2000)),child_id=CHILD,entry_id=(int|None,Field(None,strict=True,gt=0))),
 tool('reassign_diary_entry','calendar','Переназначить будущую запись собственного дневника другому школьнику, без переноса оценок и учебной истории. entry_id из get_diary_schedule/get_homework, child_id из get_children; требует подтверждения.','reassign_diary',P,entry_id=ID,child_id=(str,Field(min_length=1,max_length=32))),
 tool('delete_diary_entry','calendar','Удалить запись дневника по diary_id','delete_diary',P,entry_id=ID),
 tool('get_weather','calendar','Прогноз по городу профиля, day YYYY-MM-DD','weather',day=(Day|None,None)),
 tool('set_city','family','Изменить город семейного профиля','city',P,city=S),
 tool('get_reports','family','Отчеты по связанному ребенку за последние 7 дней по умолчанию; day/week/month или start и end YYYY-MM-DD','reports',P,child_id=CHILD,start=(Day|None,None),end=(Day|None,None),period=(Literal['day','week','month','custom'],'week')),
 tool('explain_homework_topic','tutor','Объяснить тему и создать учебную сессию; вопросы выдаются после явной готовности ученика','lesson',C,topic=S,subject=(str,Field('',max_length=100)),count=(int,Field(3,strict=True,ge=2,le=5))),
 tool('get_pending_questions','tutor','Получить список незавершенных занятий школьника. Чтобы открыть одно, школьник пишет «Продолжи занятие» и тему или номер','pending',C),
 tool('evaluate_control_answers','tutor','Проверить только сохраненные ответы по session_id. Доступно после ответов на все вопросы.','evaluate',C,session_id=ID),
]}

# Approvals and grading entry points are human-triggered, never autonomous LLM actions.
HUMAN_ONLY = frozenset({'approve_calendar_change','evaluate_control_answers'})


def available_tools(role):
    return [t for t in TOOLS.values() if role in t.roles and t.group!='control' and t.name not in HUMAN_ONLY]


class Registry:
    def __init__(self,diary,tutor,settings=None): self.diary=diary; self.tutor=tutor; self.settings=settings
    def definitions(self,role): return [t.definition() for t in available_tools(role)]
    def diary_for(self,svc):
        if isinstance(self.diary,MockDiaryProvider) and self.settings is not None and not svc.f.is_demo:
            return DisabledDiaryProvider()
        return self.diary
    async def calendar_events(self,svc,day,days=1,calendar='both',child_id=None):
        child_id=child_id or await svc.selected_child()
        rows=await svc.events(day,days,calendar,child_id)
        if calendar!='family':
            from datetime import date,timedelta
            if callable(self.diary):
                children=[x for x in await svc.children() if child_id is None or x['id']==child_id] if svc.u.role=='parent' else [{'id':child_id}]
                for child in children:
                    provider=await svc.diary_provider(child['id'],self.diary)
                    for i in range(days):
                        lessons=await provider.schedule(date.fromisoformat(day)+timedelta(days=i))
                        rows.extend(dict(x,child=child.get('label')) if child.get('label') else x for x in lessons)
            else:
                for i in range(days): rows.extend(await self.diary_for(svc).schedule(date.fromisoformat(day)+timedelta(days=i)))
        return sorted(rows,key=lambda x:local_dt(x['time'],svc.f.timezone))
    async def execute(self,svc,name,args):
        label=name if name in TOOLS else 'unknown'
        started=time.monotonic(); status='failed'
        obs.event('tool.selected', tool=label)
        try:
            result=await self._execute(svc,name,args)
            status=result_contract(result).status
            if name=='get_school_plan' and isinstance(result,dict) and result.get('unavailable'): status='partial'
            return result
        finally:
            duration=time.monotonic()-started
            obs.TOOLS.labels(label,status).inc(); obs.TOOL_DURATION.labels(label).observe(duration)
            failed=status not in ('success','confirmation_required','clarification_required')
            if failed: obs.ERRORS.labels('tool').inc()
            obs.event('tool.failed' if failed else 'tool.executed', tool=label,status=status,duration_ms=int(duration*1000))

    async def _execute(self,svc,name,args):
        t=TOOLS.get(name)
        if t not in available_tools(svc.u.role):
            raise DomainError('Это действие выполняется через меню участником с подходящей ролью.','forbidden')
        parsed=t.schema.model_validate(args).model_dump()
        if name in ('get_shopping_list','get_tasks') and parsed.get('parent_id') is None: parsed.pop('parent_id',None)
        obs.event('tool.validated', tool=name)
        if t.method in ('events','diary_schedule','diary','weather','morning_summary') and parsed.get('day') is None: parsed['day']=svc.today.isoformat()
        if t.method in ('school_plan','task_after_school','prepare_lesson'):
            from app.domain import workflows
            factory=self.diary if callable(self.diary) else None
            if t.method=='prepare_lesson': return await workflows.prepare_lesson(svc,self.tutor,**parsed,provider_factory=factory)
            return await getattr(workflows,t.method)(svc,**parsed,provider_factory=factory)
        if t.method=='events':
            if callable(self.diary): return await self.calendar_events(svc,**parsed)
        if t.method in ('diary_schedule','diary'):
            if callable(self.diary): return await getattr(svc,t.method)(**parsed,provider_factory=self.diary)
            from datetime import date,timedelta
            result=[]; provider=self.diary_for(svc)
            for i in range(parsed['days']):
                day=date.fromisoformat(parsed['day'])+timedelta(days=i)
                result.extend(await (provider.schedule(day) if t.method=='diary_schedule' else provider.homework(day,parsed['subject'])))
            return result
        if t.method=='weather':
            from datetime import date,timedelta
            day=date.fromisoformat(parsed['day'])
            if not svc.today<=day<=svc.today+timedelta(days=6): raise DomainError('Прогноз доступен на ближайшие семь дней.')
            forecast=await weather(svc.f.city,parsed['day'])
            if forecast is None:
                raise DomainError('Не получается получить прогноз. Загляните в раздел «Погода» чуть позже.')
            return forecast
        if t.method=='create_invitation': return await svc.create_invitation(**parsed,settings=self.settings)
        if t.method=='event_change' and self.settings is not None: return await svc.event_change(**parsed,approval_hours=self.settings.approval_hours)
        if t.group=='tutor': return await getattr(self.tutor,t.method)(svc,**parsed)
        return await getattr(svc,t.method)(**parsed)

# Only these methods are safe to run concurrently in independent DB sessions.
# Control is handled by the graph, never by a domain service.
TOOLS['request_clarification']=tool('request_clarification','control','Остановить действие и уточнить отсутствующий или неоднозначный параметр. target — разрешенный инструмент; arguments — ВСЕ уже известные параметры из исходного запроса и подтвержденных чтений (включая описание, дату, получателя, напоминание), а не только уточняемое поле; field — имя уточняемого поля. Не выдумывай данные.', 'clarify', target=(str,Field(min_length=1,max_length=80)), arguments=(dict,Field(default_factory=dict)), field=(str,Field(min_length=1,max_length=40)), query=(str,Field('',max_length=200)))

READ_ONLY = frozenset({'get_transferable_tasks','get_invitations','get_school_plan','get_parents','get_children','get_family_members','get_shopping_list','get_calendar_events',
    'get_recurring_reminders','get_diary_schedule','get_homework','get_weather',
    'get_reports','get_pending_questions','get_pending_calendar_changes'})
READ_GOALS = READ_ONLY | {'get_tasks'}
