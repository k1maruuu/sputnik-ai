"""Stage 7: compose existing domain operations, keeping dependent writes in one transaction."""
import asyncio
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
from sqlalchemy import select, or_
from sqlalchemy.exc import SQLAlchemyError
from app.domain.models import Task, TaskOccurrence, now
from app.domain.services import DomainError, require, matches, local_dt
from app.integrations.weather import weather


async def planned_tasks(svc, day, child_id=None):
    cid = await svc.target(child_id)
    target = date.fromisoformat(day)
    tasks = (await svc.s.scalars(select(Task).where(Task.family_id==svc.f.id,
        Task.child_id==cid, Task.active.is_(True)).order_by(Task.id))).all()
    ids = [t.id for t in tasks]
    once_ids=[t.id for t in tasks if t.recurrence=='once']
    occurrences = (await svc.s.scalars(select(TaskOccurrence).where(
        TaskOccurrence.task_id.in_(ids), TaskOccurrence.day<=target,
        or_(TaskOccurrence.day==target,TaskOccurrence.task_id.in_(once_ids), (TaskOccurrence.attempt>0)&(TaskOccurrence.status=='active'))))).all() if ids else []
    existing = {(o.task_id,o.day):o for o in occurrences}
    result = []
    for task in tasks:
        d = task.start_date if task.recurrence=='once' else target
        # Preserve today's materialized occurrence when a series rule changes tomorrow.
        o = existing.get((task.id,d))
        if d>target or (not o and not matches(task,d)): continue
        # Include today's/tomorrow's occurrences and overdue unfinished one-offs only.
        if o and o.status!='active': continue
        due = datetime.combine(d,time.fromisoformat(task.local_time),ZoneInfo(svc.f.timezone))
        if o:
            stamp=o.due_at
            due=(stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)).astimezone(ZoneInfo(svc.f.timezone))
        overdue=due.astimezone(timezone.utc)<now()
        if task.recurrence=='once' and d<target and not overdue: continue
        result.append({'description':task.description,'due':due.isoformat(),'overdue':overdue})
    # Explicitly returned past recurring occurrences remain actionable until resubmitted.
    by_id={t.id:t for t in tasks}
    for o in occurrences:
        if o.day>=target or o.status!='active' or not o.attempt: continue
        task=by_id[o.task_id]
        if task.recurrence=='once': continue
        stamp=o.due_at; due=(stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)).astimezone(ZoneInfo(svc.f.timezone))
        result.append({'description':task.description,'due':due.isoformat(),'overdue':due.astimezone(timezone.utc)<now()})
    return sorted(result,key=lambda x:x['due'])


async def school_plan(svc, day, child_id=None, *, include_homework=True, provider_factory=None):
    # Authorize first. Independent sections have savepoints so a DB error does not
    # poison the other reads. A parent's digest covers only linked children.
    target=date.fromisoformat(day)
    require(svc.today<=target<=svc.today+timedelta(days=6),'План доступен на ближайшие семь дней.')
    if svc.u.role=='parent':
        if child_id is not None: await svc.target(child_id)
        children=[x for x in await svc.children() if child_id is None or x['id']==child_id]
    else:
        await svc.target(child_id)
        children=[{'id':child_id,'label':svc.u.name or 'Школьник'}]
    result={'day':day,'children':[], 'unavailable':[]}

    async def read(label, action, default):
        try:
            async with svc.s.begin_nested():
                return await action()
        except (DomainError, SQLAlchemyError, OSError, TimeoutError):
            result['unavailable'].append(label)
            return default

    async def forecast(city):
        try:
            value = await weather(city,day)
        except (DomainError,OSError,TimeoutError):
            value = None
        if value is None:
            result['unavailable'].append('Погода')
        return value

    # SQLAlchemy sessions cannot be used concurrently. The independent HTTP request
    # overlaps the sequential database reads, without sharing their transaction.
    async with asyncio.TaskGroup() as group:
        forecast_task=group.create_task(forecast(svc.f.city))
        result['family_events']=await read('Семейный календарь',lambda:svc.events(day,calendar='family'),[])
        for child in children:
            cid,label=child['id'],child['label']
            item={'child':label}
            item['lessons']=await read(label+': расписание',lambda:svc.diary_schedule(day,child_id=cid,provider_factory=provider_factory),[])
            item['events']=await read(label+': личный календарь',lambda:svc.events(day,calendar='school',child_id=cid),[])
            if include_homework:
                item['homework']=await read(label+': домашние задания',lambda:svc.diary(day,child_id=cid,provider_factory=provider_factory),[])
            item['tasks']=await read(label+': поручения',lambda:planned_tasks(svc,day,cid),[])
            result['children'].append(item)
    result['weather']=forecast_task.result()
    return result


def format_plan(plan):
    blocks=['🛰️ План на '+plan['day']]

    def events(rows):
        return [f"• {x['time'][11:16]} — {x['title']} ({x['source']})" for x in sorted(rows,key=lambda x:x['time'])]

    if w:=plan['weather']:
        temps=[str(x) for x in (w.get('min_c'),w.get('max_c')) if x is not None]
        blocks.append('🌤 Погода\n'+('…'.join(temps)+' °C. ' if temps else '')+w.get('clothes',''))
    if plan['unavailable']:
        blocks.append('План неполный. Не удалось проверить: '+', '.join(plan['unavailable'])+'.')
    for child in plan['children']:
        lines=[child['child']+':']
        schedule=events(child['lessons']+child['events'])
        homework=[f"• {x['subject']} — {x['task']}" for x in child.get('homework',[]) if 'task' in x]
        tasks=[f"• {x['due'][:16].replace('T',' ') if x['overdue'] else x['due'][11:16]} — {x['description']}"
               +(' (просрочено)' if x['overdue'] else '') for x in child['tasks']]
        for heading,items in (('Уроки и личные события',schedule),('Домашние задания',homework),('Поручения',tasks)):
            if items:
                lines.extend([heading,*items])
        if not (schedule or homework or tasks):
            lines.append('В доступных данных на этот день пока пусто.')
        elif 'homework' in child and child['lessons']:
            subjects=list(dict.fromkeys(x['title'] for x in child['lessons']))
            lines.append('К урокам пригодятся материалы по предметам: '+', '.join(subjects)+'.')
        blocks.append('\n'.join(lines))
    if plan['family_events']:
        blocks.append('\n'.join(['📅 Семейные события',*events(plan['family_events'])]))
    return '\n\n'.join(blocks)


async def lesson_end(svc, day, child_id, provider_factory=None):
    svc.parent()
    rows=await svc.diary_schedule(day,child_id=child_id,provider_factory=provider_factory)
    if not rows or any(not x.get('end_time') for x in rows): return None
    ends=[local_dt(x['end_time'],svc.f.timezone) for x in rows]
    return max(ends)


async def task_after_school(svc, description, day, offset_minutes, child_id=None,
                            clock=None, reminder=None, provider_factory=None):
    end=await lesson_end(svc,day,child_id,provider_factory)
    if end is None:
        require(clock,'Нет времени окончания уроков. Укажите время поручения.','clarification_required')
        due=local_dt(day+'T'+clock,svc.f.timezone)
    else: due=end+timedelta(minutes=offset_minutes)
    local=due.astimezone(ZoneInfo(svc.f.timezone)).replace(second=0,microsecond=0)
    due=local.astimezone(timezone.utc)
    require(due>now(),'Время поручения уже прошло.')
    minutes=reminder if reminder is not None else (15 if due-now()>=timedelta(minutes=15) else 0)
    result=await svc.create_task(description,str(local.date()),local.strftime('%H:%M'),child_id=child_id,reminder=minutes)
    return {**result,'time':local.isoformat(),'reminder_minutes':minutes}


async def homework_options(svc, day, subject, provider_factory=None):
    svc.child()
    rows=await svc.diary(day,subject,provider_factory=provider_factory)
    return [x for x in rows if x.get('task') and x.get('diary_id')]


async def prepare_lesson(svc,tutor,day,subject,homework_id=None,count=3,provider_factory=None):
    rows=await homework_options(svc,day,subject,provider_factory)
    if homework_id is not None: rows=[x for x in rows if x['diary_id']==homework_id]
    require(rows,'Домашнее задание по этому предмету не найдено.','not_found')
    require(len(rows)==1,'Выберите домашнее задание.','clarification_required')
    item=rows[0]
    # One structured generation extracts the theme and produces the lesson.
    # Retrieval uses the authorized original diary text, not an extra LLM call.
    return await tutor.lesson(svc,item['task'],item['subject'],count,infer_topic=True)
