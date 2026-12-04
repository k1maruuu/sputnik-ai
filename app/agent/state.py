"""Durable, role-scoped dialogs. Each resume executes a saved tool, not a new plan.

A user row lock serializes state transitions; Redis still serializes bot requests.
A confirmed write, its receipt and the final dialog state share one transaction.
"""
from datetime import timedelta
from zoneinfo import ZoneInfo
from sqlalchemy import select, delete, or_, and_
from pydantic import ValidationError
from app.domain.models import (DialogFlow, EventChange, Event, User, Task, TaskOccurrence,
    ShoppingItem, ReminderRule, HomeworkSession, DiaryEntry, now)
from app.domain.services import DomainError, require, local_dt, finish_event_change
from app.agent.tools import TOOLS,available_tools
from app.security import valid_city, redact_text, model_secrets
from app.agent.clarification import PROMPTS, OBJECT_FIELDS, missing_slot, parse_slot, new_topic, recover_explicit_slots
from app.agent.dialogue import Followup, exact_followup, interpret, can_retarget
from app.agent.operations import stable_id
from app.agent.budget import simple_tutor_context
from app.agent.orchestrator import render
from app import observability as obs

IDLE='IDLE'; CLARIFICATION_REQUIRED='CLARIFICATION_REQUIRED'; CONFIRMATION_REQUIRED='CONFIRMATION_REQUIRED'
EXECUTING='EXECUTING'; COMPLETED='COMPLETED'; FAILED='FAILED'; CANCELLED='CANCELLED'; EXPIRED='EXPIRED'
PENDING=(CLARIFICATION_REQUIRED,CONFIRMATION_REQUIRED)
TERMINAL=(COMPLETED,FAILED,CANCELLED,EXPIRED)


def destructive(name,args):
    return (name in ('reassign_task','reassign_calendar_event','reassign_diary_entry','revoke_invitation','cancel_task_series','cancel_recurring_reminder','confirm_task','skip_occurrence','change_recurrence','set_city','delete_diary_entry') or
            name=='change_calendar_event' and args.get('action')=='cancel' or
            name=='change_shopping_item' and args.get('action')=='delete')


def touch(row):
    row.revision+=1; row.updated_at=now()


def end(row,status):
    row.status=status; row.active=False; touch(row)


def prompt(row):
    p=row.payload
    if row.status==CONFIRMATION_REQUIRED and p.get('mcp'):
        from app.agent.mcp import confirmation_text
        return confirmation_text(row)
    if row.status==CONFIRMATION_REQUIRED:
        return p.get('message','Подтвердите действие.')+'\nОтветьте «да» или «нет».'
    msg=p.get('followup_question') or p.get('question') or PROMPTS[p['field']]
    if p.get('parts') and not p.get('followup_question'):
        msg='Дата или время сохранены. '+('Укажите время ЧЧ:ММ.' if 'day' in p['parts'] else 'Укажите дату.')
    if p.get('choices'):
        msg+='\n'+'\n'.join(f'{i}. {c["label"]}' for i,c in enumerate(p['choices'],1))
        if p.get('truncated'): msg+='\nЕсли нужного варианта нет, отложите эту просьбу и уточните название.'
    return msg


def pending_result(row):
    obs.event('agent.clarification_required' if row.status==CLARIFICATION_REQUIRED else 'agent.confirmation_required')
    return {'flow_status':'clarification_required' if row.status==CLARIFICATION_REQUIRED else 'confirmation_required',
            'flow_id':row.id,'message':prompt(row)}


class Flows:
    def __init__(self,sessions,settings,registry,journal,llm=None):
        self.sessions=sessions; self.settings=settings; self.registry=registry; self.journal=journal; self.llm=llm

    async def lock_user(self,svc):
        actor=await svc.s.get(User,svc.u.id,with_for_update=True,populate_existing=True)
        require(actor and actor.family_id==svc.f.id and actor.role==svc.u.role,'Доступ изменился.','forbidden')

    async def rows(self,svc):
        rows=(await svc.s.scalars(select(DialogFlow).where(DialogFlow.user_id==svc.u.id,
            DialogFlow.family_id==svc.f.id,DialogFlow.status.in_(PENDING),DialogFlow.event_change_id.is_(None))
            .order_by(DialogFlow.updated_at.desc()).with_for_update())).all()
        for row in rows:
            if row.expires_at<=now(): end(row,EXPIRED)
        await svc.s.flush()
        return [r for r in rows if r.status in PENDING]

    async def trim(self,svc):
        rows=await self.rows(svc)
        suspended=[r for r in rows if not r.active]
        for row in suspended[self.settings.max_suspended_flows:]: end(row,CANCELLED)

    async def create(self,svc,status,payload,ttl):
        await self.lock_user(svc)
        for row in await self.rows(svc):
            if row.active: row.active=False; touch(row)
        await svc.s.flush()  # partial unique index: clear previous active before insert
        row=DialogFlow(user_id=svc.u.id,family_id=svc.f.id,status=status,active=True,
            expires_at=now()+ttl,payload=payload)
        svc.s.add(row); await svc.s.flush(); await self.trim(svc)
        return row

    async def child_ids(self,svc):
        if svc.u.role=='child': return [svc.u.id]
        return [await svc.target(c['id']) for c in await svc.children()]

    async def candidates(self,svc,name,field,args,query=''):
        limit=self.settings.flow_choices_limit
        # Query only objects accessible to the current actor. No options supplied by LLM.
        if field=='invitation_id':
            rows=[{'value':x['id'],'label':('Школьник' if x['role']=='child' else 'Родитель')+f' · до {x["expires_at"]} · #{x["id"]}'} for x in await svc.get_invitations()]
        elif field=='parent_id':
            rows=[{'value':x['id'],'label':x['label']+(f" — {x['name']}" if x['alias'] else '')} for x in await svc.parent_profiles()]
        elif field=='child_id':
            rows=[{'value':x['id'],'label':x['label']} for x in await svc.children()]
        elif field in ('oid','task_id'):
            ids=await self.child_ids(svc)
            if field=='oid':
                allowed=['active','done','confirmed','missed','skipped','cancelled'] if name=='comment_task' else ['done','confirmed'] if name=='confirm_task' else ['active']
                q=select(TaskOccurrence,Task).join(Task).where(Task.family_id==svc.f.id,Task.child_id.in_(ids),
                    TaskOccurrence.status.in_(allowed))
                if name not in ('confirm_task','comment_task'): q=q.where(Task.active.is_(True))
                if name=='mark_task_done':
                    await svc.tasks()
                    q=q.where(TaskOccurrence.day<=svc.today,or_(Task.recurrence=='once',TaskOccurrence.day==svc.today,TaskOccurrence.attempt>0))
                data=(await svc.s.execute(q.order_by(TaskOccurrence.due_at,TaskOccurrence.id).limit(101))).all()
                rows=[{'value':o.id,'label':f'{t.description} · {o.day} · #{o.id}','attempt':o.attempt} for o,t in data]
            else:
                data=(await svc.s.scalars(select(Task).where(Task.family_id==svc.f.id,Task.child_id.in_(ids),Task.active.is_(True)).order_by(Task.id).limit(101))).all()
                rows=[{'value':x.id,'label':f'{x.description} · #{x.id}'} for x in data]
                if name=='reassign_task':
                    rows=[{'value':x['task_id'],'label':f"{x['description']} · {x['child']} · #{x['task_id']}"} for x in await svc.transferable_tasks()]
        elif field=='event_id':
            ids=await self.child_ids(svc)
            q=select(Event).where(Event.family_id==svc.f.id,Event.cancelled.is_(False),Event.starts_at>now(),or_(and_(Event.calendar=='family',Event.child_id.is_(None)),and_(Event.calendar=='school',Event.child_id.in_(ids))))
            if name=='reassign_calendar_event': q=q.where(Event.calendar=='school',Event.creator_id==svc.u.id)
            data=(await svc.s.scalars(q.order_by(Event.starts_at,Event.id).limit(101))).all()
            from zoneinfo import ZoneInfo
            rows=[{'value':e.id,'label':f'{e.title} · {e.starts_at.astimezone(ZoneInfo(svc.f.timezone)):%d.%m %H:%M} · #{e.id}'} for e in data]
            if name=='reassign_calendar_event':
                names={await svc.target(c['id']):c['label'] for c in await svc.children()}
                rows=[{**r,'label':r['label']+' · '+names.get(e.child_id,'Школьник')} for r,e in zip(rows,data)]
        elif field=='item_id':
            rows=[{'value':x['id'],'label':f'{x["title"]} · #{x["id"]}'} for x in await svc.shopping()]
        elif field=='rule_id':
            rows=[{'value':x['id'],'label':f'{x["title"]} · {x["time"]} · #{x["id"]}'} for x in await svc.reminders()]
        elif field=='homework_id':
            from app.domain.workflows import homework_options
            diary=getattr(self.registry,'diary',None)
            factory=diary if callable(diary) else None
            data=await homework_options(svc,args['day'],args['subject'],factory)
            rows=[{'value':x['diary_id'],'label':x['task'][:200]} for x in data]
        elif field=='entry_id':
            ids=[await svc.target(args['child_id'])] if args.get('child_id') and name!='reassign_diary_entry' else await self.child_ids(svc)
            q=select(DiaryEntry).where(DiaryEntry.child_id.in_(ids))
            if name=='reassign_diary_entry': q=q.where(DiaryEntry.day>svc.today)
            if name=='save_diary_lesson': q=q.where(DiaryEntry.kind=='lesson')
            if name=='save_diary_homework': q=q.where(DiaryEntry.kind=='homework')
            data=(await svc.s.scalars(q.order_by(DiaryEntry.day.desc(),DiaryEntry.id).limit(101))).all()
            rows=[{'value':e.id,'label':f'{e.subject} · {e.day} · {e.kind} · #{e.id}'} for e in data]
            if name=='reassign_diary_entry':
                names={await svc.target(c['id']):c['label'] for c in await svc.children()}
                rows=[{**r,'label':r['label']+' · '+names.get(e.child_id,'Школьник')+' · '+(e.content or e.clock or '')[:100]} for r,e in zip(rows,data)]
        elif field=='session_id':
            data=(await svc.s.scalars(select(HomeworkSession).where(HomeworkSession.child_id==svc.u.id,HomeworkSession.status.in_(('CREATED','EXPLAINING','QUESTIONING','EVALUATING'))).order_by(HomeworkSession.id.desc()).limit(101))).all()
            rows=[{'value':x.id,'label':f'{x.topic} · #{x.id}'} for x in data]
        elif field=='change_id':
            data=(await svc.s.execute(select(EventChange,Event).join(Event).where(Event.family_id==svc.f.id,Event.creator_id==svc.u.id,EventChange.status=='pending',EventChange.expires_at>now()).order_by(EventChange.id).limit(101))).all()
            rows=[{'value':c.id,'label':f'{e.title} · запрос #{c.id}'} for c,e in data]
        else: return [],False
        if query:
            filtered=[x for x in rows if query.casefold() in x['label'].casefold()]
            if filtered: rows=filtered
        return rows[:limit],len(rows)>limit

    async def snapshot(self,svc,name,args):
        # Ownership is checked before a confirmation is offered, and again on execution.
        if name in ('add_to_shopping_list','add_shopping_items'):
            titles=args.get('titles') or [args['title']]
            duplicates=await svc.shopping_duplicates(titles)
            require(duplicates,'Список покупок изменился.','conflict')
            return stable_id(duplicates,titles),'Уже есть в списке: '+', '.join(x['title'] for x in duplicates)+'. Добавить повторно все запрошенные товары?'
        if name=='revoke_invitation':
            rows=await svc.get_invitations()
            row=next((x for x in rows if x['id']==args['invitation_id']),None)
            require(row,'Приглашение недоступно.','not_found')
            recipient='школьника' if row['role']=='child' else 'родителя'
            return stable_id(row),f'Отозвать приглашение для {recipient} (до {row["expires_at"]})?'
        if name=='reassign_diary_entry':
            e,_,source,dest,snapshot=await svc.diary_transfer_snapshot(args['entry_id'],args['child_id'])
            return stable_id(snapshot),f'Перенести запись дневника «{e.subject}» ({e.day}, {(e.content or e.clock or "")[:150]}) от {source} к {dest}?'
        if name=='reassign_calendar_event':
            e,_,source,dest,snapshot=await svc.event_transfer_snapshot(args['event_id'],args['child_id'])
            return stable_id(snapshot),f'Перенести личное событие «{e.title}» ({e.starts_at.astimezone(ZoneInfo(svc.f.timezone)):%d.%m %H:%M}) от {source} к {dest}?'
        if name=='delete_diary_entry':
            e=await svc.diary_target(args['entry_id'])
            return stable_id(e.id,e.child_id,str(e.day),e.kind,e.subject,e.clock,e.end_clock,e.content),f'Удалить запись дневника «{e.subject}» ({e.day})?'
        if name=='change_calendar_event':
            e=await svc.calendar_target(args['event_id']); require(e.starts_at>now(),'Время события прошло.','conflict')
            return stable_id(e.id,e.version,e.starts_at.isoformat(),e.cancelled),f'Отменить событие «{e.title}»?'
        if name in ('confirm_task','skip_occurrence'):
            svc.parent(); o,t=await svc.occurrence(args['oid'])
            require(o.status in ('done','confirmed') if name=='confirm_task' else o.status=='active','Статус поручения изменился.','conflict')
            label='Подтвердить выполнение' if name=='confirm_task' else 'Пропустить экземпляр'
            if name=='confirm_task' and args.get('comment'): label+=f' с комментарием «{args["comment"]}»'
            return stable_id(o.id,o.status,o.attempt,t.id,t.description,t.active),f'{label}: «{t.description}» ({o.day})?'
        if name=='set_city':
            svc.parent(); require(valid_city(args['city']),'Укажите только название города.')
            return stable_id(svc.f.id,svc.f.city),f'Изменить город семьи с «{svc.f.city}» на «{args["city"]}»?'
        if name=='reassign_task':
            t,_,_,start,source,dest,snapshot=await svc.transfer_snapshot(args['task_id'],args['child_id'])
            return stable_id(snapshot),f'Переназначить «{t.description}» от {source} к {dest} с {start:%d.%m.%Y}? История останется у прежнего школьника.'
        if name in ('cancel_task_series','change_recurrence'):
            svc.parent(); t=await svc.s.get(Task,args['task_id'],with_for_update=True); require(t and t.family_id==svc.f.id and t.active,'Серия не найдена.','not_found')
            await svc.linked_child(t.child_id)
            message=f'Отменить всю серию «{t.description}»?' if name=='cancel_task_series' else f'Изменить повторение «{t.description}» на {args["recurrence"]}, дни {args.get("weekdays") or []} (0=понедельник)?'
            return stable_id(t.id,t.description,t.recurrence,t.weekdays,t.start_date.isoformat(),t.local_time,t.active),message
        if name=='change_shopping_item':
            await svc.lock_shopping()
            x=await svc.s.get(ShoppingItem,args['item_id'],with_for_update=True); require(x and x.family_id==svc.f.id,'Покупка не найдена.','not_found')
            return stable_id(x.id,x.title,x.purchased),f'Удалить «{x.title}» из покупок?'
        r=await svc.s.get(ReminderRule,args['rule_id'],with_for_update=True); require(r and r.user_id==svc.u.id and r.active,'Напоминание не найдено.','not_found')
        return stable_id(r.id,r.title,r.recurrence,r.weekdays,r.start_date.isoformat(),r.local_time,r.active,getattr(r,'version',1)),f'Отменить напоминание «{r.title}»?'

    async def prepare(self,svc,name,args,forced=None,query='',row=None,confirmed=False,small_tutor=False,source=''):
        try:
            return await self._prepare(svc,name,args,forced,query,row,confirmed,small_tutor,source)
        except Exception:
            label=name if name in TOOLS else 'unknown'
            obs.TOOLS.labels(label,'rejected').inc(); obs.ERRORS.labels('tool').inc()
            obs.event('tool.failed', tool=label,status='preflight')
            raise

    async def _prepare(self,svc,name,args,forced=None,query='',row=None,confirmed=False,small_tutor=False,source=''):
        """Return pending state or validated arguments. Existing state is updated in place."""
        t=TOOLS.get(name); require(t in available_tools(svc.u.role),'Это действие выполняется через меню участником с подходящей ролью.','forbidden')
        require(isinstance(args,dict) and set(args)<=set(t.schema.model_fields),'Некорректные параметры.','validation_error')
        field=forced or missing_slot(name,args)
        if field=='homework_id':
            field=missing_slot(name,args) or field
        if forced:
            require(forced in PROMPTS and forced in t.schema.model_fields,'Нельзя уточнить такой параметр.','validation_error')
        # Respect explicit IDs; otherwise use a verified saved selection or the sole child.
        if not field and svc.u.role=='parent' and args.get('child_id') is None and (name in ('create_task','create_task_after_school','get_school_plan','get_tasks','get_reports','get_diary_schedule','get_homework','save_diary_lesson','save_diary_homework') or name=='create_calendar_event' and args.get('calendar','family')=='school'):
            children=await svc.children()
            selected=getattr(svc.u,'selected_child',None)
            if selected and any(x['id']==selected for x in children): args={**args,'child_id':selected}
            elif len(children)!=1: field='child_id'
            else: args={**args,'child_id':children[0]['id']}
        question=None
        if field=='clock' and name=='create_task':
            question='К какому времени школьник должен выполнить поручение? (ЧЧ:ММ)'
            if args.get('reminder'):
                question+=f' Напомню ему за {args["reminder"]} мин. до срока.'
        if not field and name in ('create_task_after_school','prepare_diary_lesson'):
            from app.domain.workflows import lesson_end, homework_options
            diary=getattr(self.registry,'diary',None)
            factory=diary if callable(diary) else None
            if name=='create_task_after_school':
                if await lesson_end(svc,args['day'],args.get('child_id'),factory) is None:
                    if not (row and row.payload.get('field')=='clock' and args.get('clock')):
                        field='clock'; question='В дневнике нет времени окончания уроков. Во сколько назначить поручение? (ЧЧ:ММ)'
            elif name=='prepare_diary_lesson':
                options=await homework_options(svc,args['day'],args['subject'],factory)
                if len(options)>1 and not (row and row.payload.get('field')=='homework_id' and args.get('homework_id')):
                    field='homework_id'; query=''
        if field:
            await self.lock_user(svc)
            args=dict(args); previous=args.pop(field,None); parts={}
            if field in ('starts_at','when','new_time') and isinstance(previous,str):
                parsed,partial=parse_slot(field,previous,svc.today)
                if parsed is None: parts=partial
            choices,truncated=await self.candidates(svc,name,field,args,query)
            if field in OBJECT_FIELDS and not choices: raise DomainError('Нет доступных объектов для выбора.','not_found')
            payload={'tool':name,'args':args,'field':field,'choices':choices,'truncated':truncated,'parts':parts,'question':question,'small_tutor':bool(small_tutor and t.group=='tutor')}
            # Keep the original request as context, not executable instructions.
            # Never replace it with a short answer like '10:30'.
            original=(row.payload.get('source') if row else None) or source
            if original: payload['source']=redact_text(original,model_secrets(self.settings))
            if row is None: row=await self.create(svc,CLARIFICATION_REQUIRED,payload,timedelta(hours=self.settings.clarification_hours))
            else: row.status=CLARIFICATION_REQUIRED; row.payload=payload; touch(row)
            return pending_result(row),None
        try: args=t.schema.model_validate(args).model_dump(mode='json')
        except ValidationError as exc: raise DomainError('Некорректные параметры.','validation_error') from exc
        duplicate=False
        if name in ('add_to_shopping_list','add_shopping_items') and not confirmed:
            await self.lock_user(svc)
            duplicate=bool(await svc.shopping_duplicates(args.get('titles') or [args['title']]))
        if (destructive(name,args) or duplicate) and not confirmed:
            await self.lock_user(svc)
            snapshot,message=await self.snapshot(svc,name,args)
            payload={'tool':name,'args':args,'snapshot':snapshot,'message':message}
            if row is None: row=await self.create(svc,CONFIRMATION_REQUIRED,payload,timedelta(minutes=self.settings.destructive_confirmation_minutes))
            else:
                row.status=CONFIRMATION_REQUIRED; row.payload=payload; row.expires_at=now()+timedelta(minutes=self.settings.destructive_confirmation_minutes); touch(row)
            return pending_result(row),None
        return None,args

    async def waiting_parent(self,svc,name,args,result,row=None):
        obs.event('agent.confirmation_required', tool=name)
        cid=result['pending_approval']; c=await svc.s.get(EventChange,cid)
        if row is None:
            existing=await svc.s.scalar(select(DialogFlow).where(DialogFlow.user_id==svc.u.id,DialogFlow.event_change_id==cid).limit(1))
            if existing: return
            row=DialogFlow(user_id=svc.u.id,family_id=svc.f.id,active=False,status=CONFIRMATION_REQUIRED,
                payload={'tool':name,'args':args,'waiting_parent':True},expires_at=c.expires_at,event_change_id=cid); svc.s.add(row)
        else:
            row.status=CONFIRMATION_REQUIRED; row.active=False; row.event_change_id=cid
            row.expires_at=c.expires_at; row.payload={'tool':name,'args':args,'waiting_parent':True}; touch(row)

    async def active(self,user):
        async with self.sessions() as s:
            return await s.scalar(select(DialogFlow).where(DialogFlow.user_id==user.id,DialogFlow.family_id==user.family_id,
                DialogFlow.active.is_(True),DialogFlow.status.in_(PENDING),DialogFlow.expires_at>now()))

    async def suspended(self,user):
        async with self.sessions() as s:
            return (await s.scalars(select(DialogFlow).where(DialogFlow.user_id==user.id,DialogFlow.family_id==user.family_id,
                DialogFlow.active.is_(False),DialogFlow.event_change_id.is_(None),DialogFlow.status.in_(PENDING),DialogFlow.expires_at>now()).order_by(DialogFlow.updated_at.desc()))).all()

    async def intercept(self,svc,text,rid,action=None):
        cmd=text.strip().casefold()
        if cmd in ('/cancel','/pause','/forget','/new','/resume') or cmd.startswith('/resume ') or action and action[2]=='resume':
            async def control(): return await self._intercept(svc,text,rid,action)
            return await self.journal.mutate(svc.s,rid,'dialog_action',{'command':cmd,'callback':action},control)
        return await self._intercept(svc,text,rid,action)

    async def _intercept(self,svc,text,rid,action=None):
        """Return a durable dialog result or None to route a new request."""
        await self.lock_user(svc); rows=await self.rows(svc)
        active=next((r for r in rows if r.active),None)
        cmd=text.strip().casefold()
        if action:
            ident,rev,choice=action
            row=next((r for r in rows if r.id==ident),None)
            if not row or row.revision!=rev: return {'message':'Кнопка устарела. Напишите «Продолжить», чтобы открыть сохранённые просьбы.','final_status':'failed'}
            if choice=='resume': cmd='/resume '+row.id
            elif not row.active: return {'message':'Эта просьба отложена. Напишите «Продолжить», чтобы вернуться к ней.','final_status':'failed'}
            else: active=row; cmd='/'+choice if choice in ('pause','cancel') else choice
        if cmd=='/new' or cmd.startswith('/new '):
            if active: active.active=False; touch(active); await self.trim(svc)
            return {'message':'Напишите новую просьбу. К отложенной можно вернуться словом «Продолжить».','final_status':'completed'} if cmd=='/new' else None
        if cmd in ('/cancel','/pause','/forget'):
            if cmd=='/forget':
                await svc.s.execute(delete(DialogFlow).where(DialogFlow.user_id==svc.u.id,DialogFlow.family_id==svc.f.id,DialogFlow.status.in_(('PLAN_OPEN','PLAN_DONE','PLAN_CANCELLED'))))
            targets=rows if cmd=='/forget' else ([active] if active else [])
            if not targets and cmd!='/forget': return {'message':'Сейчас нет открытой просьбы.','final_status':'completed'}
            for row in targets:
                if cmd=='/pause': row.active=False; touch(row)
                else: end(row,CANCELLED)
            await self.trim(svc)
            if cmd=='/forget': return {'message':'Историю диалога очистил.','final_status':'completed'}
            return {'message':'Просьба отложена. Напишите «Продолжить», когда захотите к ней вернуться.' if cmd=='/pause' else 'Просьба отменена.','final_status':'completed'}
        if cmd=='/resume' or cmd.startswith('/resume '):
            if cmd=='/resume':
                if active: return {**pending_result(active),'final_status':'waiting'}
                suspended=[r for r in rows if not r.active]
                if len(suspended)!=1: return {'message':'Выберите отложенный сценарий.' if suspended else 'Нет отложенных сценариев.','final_status':'waiting' if suspended else 'completed', 'no_suspended':not suspended}
                target=suspended[0]
            else: target=next((r for r in rows if r.id==cmd.split(' ',1)[1]),None)
            if not target: return {'message':'Сценарий недоступен или истек.','final_status':'failed'}
            if active and active.id!=target.id: active.active=False; touch(active); await svc.s.flush()
            target.active=True; touch(target); await self.trim(svc)
            return {**pending_result(target),'final_status':'waiting'}
        if not active: return None
        p=active.payload
        semantic=None
        if not action and self.llm is not None:
            if active.status==CLARIFICATION_REQUIRED and p.get('source') and ' '.join(cmd.split())==' '.join(p['source'].casefold().split()):
                if p['tool']=='create_task' and p['field']=='description':
                    original_day=active.created_at.astimezone(ZoneInfo(svc.f.timezone)).date() if active.created_at else svc.today
                    recovered=await recover_explicit_slots(self.llm,'create_task',p['args'],'description',p['source'],original_day)
                    if recovered.get('description'):
                        semantic=Followup(intent='answer',value=recovered['description'])
                if semantic is None:
                    return {**pending_result(active),'final_status':'waiting'}
            if cmd in ('отмена','отмени','не надо','передумал','передумала') and active.status==CLARIFICATION_REQUIRED:
                return await self.intercept(svc,'/cancel',rid)
            if active.status==CLARIFICATION_REQUIRED and p['field'] in OBJECT_FIELDS:
                labels=[c['label'].casefold() for c in p.get('choices',[])]
                # Do not let the model break a tie between equally matching names.
                if cmd and not cmd.isdecimal() and labels.count(cmd)!=1 and sum(cmd in label for label in labels)>1:
                    return {'message':'Подходит несколько вариантов. '+prompt(active),'final_status':'waiting'}
            exact=(active.status==CONFIRMATION_REQUIRED and cmd in ('да','нет','подтвердить','отклонить','подтверждаю','отмена')) or (active.status==CLARIFICATION_REQUIRED and exact_followup(p['field'],text,svc.today,p.get('choices',[]),p.get('parts')))
            if not exact and semantic is None:
                children=await svc.children() if active.status==CLARIFICATION_REQUIRED and svc.u.role=='parent' and can_retarget(p['tool'],p['args']) else []
                semantic=await interpret(self.llm,p,active.status,text,svc.today,children)
                if semantic is None:
                    return {'message':'Не удалось уверенно понять ответ. '+prompt(active),'final_status':'waiting'}
                if semantic.next_request and p.get('next_request'):
                    return {'message':'Сначала завершим текущую просьбу и уже сохраненную следующую. '+prompt(active),'final_status':'waiting'}
                if semantic.intent=='clarify':
                    if active.status==CONFIRMATION_REQUIRED:
                        # A later literal yes must refer to the unchanged snapshot,
                        # not a model-generated question with a different meaning.
                        return {'message':'Не понял, подтверждаете ли вы действие. '+prompt(active),'final_status':'waiting'}
                    async def ask_again():
                        active.payload={**p,'followup_question':semantic.question}; touch(active)
                        return {**pending_result(active),'final_status':'waiting'}
                    return await self.journal.mutate(svc.s,rid,'dialog_action',{'flow':active.id,'revision':active.revision},ask_again)
                if semantic.intent=='new':
                    active.active=False; touch(active); await self.trim(svc); return {'route_new':True,'semantic_switch':True}
                if semantic.intent in ('cancel','pause'):
                    # Route through the same durable control path; never confirm via model.
                    return await self.intercept(svc,'/cancel' if semantic.intent=='cancel' else '/pause',rid)
                if active.status==CONFIRMATION_REQUIRED:
                    return {'message':prompt(active),'final_status':'waiting'}
        elif not action and new_topic(text):
            active.active=False; touch(active); await self.trim(svc); return {'route_new':True}
        queued=(semantic.next_request if semantic and semantic.next_request else p.get('next_request'))

        def preserve_queue():
            if queued and active.status in PENDING:
                active.payload={**active.payload,'next_request':queued}
                touch(active)

        async def change():
            if active.status==CONFIRMATION_REQUIRED:
                if cmd in ('нет','отклонить','reject','отмена'):
                    end(active,CANCELLED); return {'message':'Действие отменено.','final_status':'completed'}
                if cmd not in ('да','подтвердить','confirm','подтверждаю'):
                    return {**pending_result(active),'final_status':'waiting'}
                try:
                    current,_=await self.snapshot(svc,p['tool'],p['args'])
                except DomainError:
                    end(active,FAILED); return {'message':'Объект изменился или больше недоступен. Начните новый запрос.','final_status':'failed'}
                if current!=p['snapshot']:
                    end(active,FAILED); return {'message':'Объект изменился. Начните новый запрос.','final_status':'failed'}
                args=p['args']; confirmed=True
            else:
                if action and cmd.isdecimal():
                    choices=p.get('choices',[]); idx=int(cmd)
                    value=choices[idx]['value'] if 0<=idx<len(choices) else None; parts=p.get('parts',{})
                elif action:
                    return {'message':'Кнопка недоступна для этого сценария.','final_status':'failed'}
                else:
                    reply=semantic.value if semantic else text
                    corrected=dict(p['args']); p_choices=p.get('choices',[])
                    if semantic and semantic.intent=='correct':
                        for key,raw in semantic.changes.items():
                            updated,_=parse_slot(key,raw,svc.today)
                            if updated is None:
                                return {'message':PROMPTS.get(key,'Уточните исправление.'),'final_status':'waiting'}
                            corrected[key]=updated
                        if semantic.recipient:
                            if svc.u.role!='parent' or not can_retarget(p['tool'],corrected):
                                return {'message':'Смену получателя здесь нужно начать отдельной просьбой. '+prompt(active),'final_status':'waiting'}
                            matches=[x for x in children if x['label'].strip().casefold()==semantic.recipient.strip().casefold()]
                            if len(matches)==1 and (not matches[0]['label'].endswith(tuple(f' ({n})' for n in range(1,len(children)+1))) or matches[0]['label'].casefold() in text.casefold()):
                                corrected['child_id']=matches[0]['id']
                            else:
                                # Retain any explicitly supplied answer before asking for the actual recipient.
                                corrected.pop('child_id',None)
                                if reply and p['field']!='child_id':
                                    supplied,extra=parse_slot(p['field'],reply,svc.today,p.get('choices',[]),p.get('parts'))
                                    if supplied is not None: corrected[p['field']]=supplied
                                    for key in ('day','clock'):
                                        if key in extra and key in TOOLS[p['tool']].schema.model_fields: corrected[key]=extra[key]
                                pending,_=await self.prepare(svc,p['tool'],corrected,forced='child_id',row=active,small_tutor=p.get('small_tutor',False))
                                return {**pending,'message':'Не удалось однозначно определить школьника. '+pending['message'],'final_status':'waiting'}
                            if p['field']=='child_id':
                                # A new recipient replaces the old selection, not an ordinal in a stale list.
                                # Use a fresh candidate instead of resolving against the old displayed list below.
                                reply='#'+str(corrected['child_id'])
                                p_choices=[{'value':corrected['child_id'],'label':matches[0]['label']}]
                            else: p_choices=p.get('choices',[])
                        else: p_choices=p.get('choices',[])
                        # Keep the same pending tool. All corrected arguments
                        # still pass normal preflight and role checks before execution.
                        if not reply or (p['field'] in OBJECT_FIELDS and not (semantic.recipient and p['field']=='child_id')):
                            # Candidate lists may depend on the corrected fields. Never reuse
                            # an object selection against a changed search context.
                            if p.get('parts') and p['field'] in ('starts_at','when','new_time'):
                                part=p['parts']; corrected[p['field']]=part.get('day') or part.get('clock')
                            pending,_=await self.prepare(svc,p['tool'],corrected,forced=p['field'],row=active,small_tutor=p.get('small_tutor',False))
                            return {**pending,'final_status':'waiting'}
                    value,parts=parse_slot(p['field'],reply or '',svc.today,p_choices,p.get('parts'))
                    if p.get('truncated') and not (semantic and semantic.recipient and p['field']=='child_id') and p['field'] in OBJECT_FIELDS and not (text.strip().isdecimal() or text.strip().startswith('#') or text.strip().casefold() in ('первый','второй','третий','четвертый','четвёртый','пятый') or any(text.strip().casefold()==c['label'].casefold() for c in p.get('choices',[]))): value=None
                if value is None:
                    if not action and corrected!=p['args']:
                        active.payload={**p,'args':corrected,'parts':parts}; touch(active)
                    elif parts!=p.get('parts',{}): active.payload={**p,'parts':parts}; touch(active)
                    return {**pending_result(active),'final_status':'waiting'}
                args={**(corrected if not action else p['args']),p['field']:value}
                if p['field'] in ('day','clock'):
                    for key in ('day','clock'):
                        if key in parts and key in TOOLS[p['tool']].schema.model_fields: args[key]=parts[key]
                confirmed=False
            if active.expires_at<=now():
                end(active,EXPIRED); return {'message':'Срок действия сценария истек. Начните новый запрос.','final_status':'failed'}
            name=p['tool']; active.status=EXECUTING; touch(active)
            try:
                async with svc.s.begin_nested():
                    if self.llm is not None and name=='create_task' and p.get('source') and missing_slot(name,args):
                        original_day=active.created_at.astimezone(ZoneInfo(svc.f.timezone)).date() if active.created_at else svc.today
                        args=await recover_explicit_slots(self.llm,name,args,None,p['source'],original_day)
                    if name=='mark_task_done' and p.get('field')=='oid':
                        selected=next((x for x in p.get('choices',[]) if x['value']==args.get('oid')),None)
                        if selected:
                            occurrence,_=await svc.occurrence(args['oid'])
                            require(occurrence.attempt==selected.get('attempt',0),'Поручение возвращено на доработку. Выберите его заново.','conflict')
                    pending,validated=await self.prepare(svc,name,args,row=active,confirmed=confirmed,small_tutor=p.get('small_tutor',False))
                    if pending: return {**pending,'final_status':'waiting'}
                    token=simple_tutor_context.set(bool(p.get('small_tutor') and TOOLS[name].group=='tutor'))
                    try:
                        if confirmed and name in ('add_to_shopping_list','add_shopping_items'):
                            result=await getattr(svc,TOOLS[name].method)(**validated,allow_duplicates=True)
                        else: result=await self.registry.execute(svc,name,validated)
                    finally: simple_tutor_context.reset(token)
                    require(isinstance(result,(dict,list)) and not (isinstance(result,dict) and 'error' in result),'Операция не подтверждена.')
                    if isinstance(result,dict) and result.get('pending_approval'):
                        await self.waiting_parent(svc,name,validated,result,active)
                        status='waiting'
                    elif isinstance(result,dict) and result.get('status') in ('expired','stale'):
                        end(active,FAILED); status='failed'
                    else:
                        from app.agent.plans import context_data
                        active.payload={**active.payload,'plan_context':context_data([(name,result)],[name],self.settings)}
                        end(active,COMPLETED); status='completed'
                    return {'message':render(name,result),'final_status':status,'tool':name,'result':result,'flow_id':active.id}
            except (DomainError,ValidationError,ValueError,TypeError) as exc:
                # Savepoint rolls back business mutations; state remains available for diagnosis.
                await svc.s.refresh(active); end(active,FAILED)
                return {'message':str(exc) if isinstance(exc,DomainError) else 'Некорректные параметры. Начните новый запрос.','final_status':'failed'}
        async def change_with_queue():
            result=await change()
            if queued:
                if active.status in PENDING and active.active:
                    preserve_queue()
                    result={**result,'message':result['message']+'\nСледующую просьбу сохраню до завершения этой.'}
                elif active.status==COMPLETED and result.get('final_status')=='completed' and result.get('tool'):
                    result={**result,'next_request':queued}
                else:
                    result={**result,'message':result['message']+'\nСледующая просьба не выполнена; при необходимости повторите её.'}
            return result
        return await self.journal.mutate(svc.s,rid,'dialog_action',{'flow':active.id,'revision':active.revision},change_with_queue)


async def purge_flows(sessions,days):
    async with sessions.begin() as s:
        # EventChange decisions use event->change->flow lock order; expiry doesn't touch Event.
        stamp=now()
        changes=(await s.scalars(select(EventChange).join(Event).where(EventChange.status=='pending',or_(
            EventChange.expires_at<=stamp,Event.cancelled.is_(True),Event.version!=EventChange.expected_version,
            Event.starts_at<=stamp,and_(EventChange.action=='move',EventChange.new_time<=stamp)))
            .limit(500).with_for_update(of=EventChange,skip_locked=True))).all()
        for c in changes: await finish_event_change(s,c,'expired' if c.expires_at<=stamp else 'stale')
        stale=(await s.scalars(select(DialogFlow).where(DialogFlow.event_change_id.is_(None),DialogFlow.status.in_(PENDING),DialogFlow.expires_at<=now()).limit(500).with_for_update(skip_locked=True))).all()
        for row in stale: end(row,EXPIRED)
        await s.execute(delete(DialogFlow).where(DialogFlow.status.in_(TERMINAL),DialogFlow.updated_at<now()-timedelta(days=days)))
        await s.execute(delete(DialogFlow).where(DialogFlow.status.in_(("PLAN_OPEN","PLAN_DONE","PLAN_CANCELLED")),DialogFlow.expires_at<=stamp))
