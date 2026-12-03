"""Durable bounded plans in the existing dialog store.

Each step has a stable request ID and its own journal. No automatic replay
of an interrupted write. Dependencies consume verified, bounded results.
"""
import re
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from sqlalchemy import select, func
from app.agent.operations import stable_id
from app.domain.models import DialogFlow, AgentRequest, User, now
from app.domain.services import require
from app.security import redact_text, redact_data, model_secrets

OPEN='PLAN_OPEN'; DONE='PLAN_DONE'; CANCELLED='PLAN_CANCELLED'
STATUSES=(OPEN,DONE,CANCELLED)
PENDING_FLOW=('CLARIFICATION_REQUIRED','CONFIRMATION_REQUIRED')
TERMINAL_STEP=('completed','skipped')
COMMANDS={'/plans','/plan_resume','/plan_cancel','/plan_skip','/plan_answer'}


def valid_steps(text, steps):
    """The planner may partition, not rewrite or invent user requests."""
    if not 2<=len(steps)<=8: return False
    # Conditional and alternative branches are not an unconditional queue.
    if re.search(r"\b(?:если|иначе|или|либо|вместо|кроме|пока не)\b",text,re.I): return False
    offset=0
    def separators(s):
        return not re.sub(r'\b(?:и|а|затем|потом|также|ещ[её]|после этого)\b|[\s,.;!?:—–-]', '',s,flags=re.I)
    for step in steps:
        part=step.request.strip()
        index=text.find(part,offset)
        if not part or index<0 or not separators(text[offset:index]): return False
        offset=index+len(part)
    return separators(text[offset:])


def step_id(plan_id,index,attempt):
    return stable_id('plan-step',plan_id,index,attempt)


def first_pending(payload):
    return next((i for i,s in enumerate(payload['steps']) if s['status'] not in TERMINAL_STEP),None)


def context_data(outcomes,goals,settings):
    """Store bounded, sanitized tool results, never a model's free-form claim."""
    from app.agent.schemas import result_contract
    records=[{'tool':n,'result':r} for n,r in outcomes if n in goals and result_contract(r).status=='success']
    clean=json.dumps(redact_data(records,model_secrets(settings)),ensure_ascii=False,default=str)
    return json.loads(clean) if len(clean)<=4000 else []


def dependency_context(steps,step):
    records=[]
    for number in step.get('depends_on',[]):
        previous=steps[number-1]
        if previous['status']!='completed' or not previous.get('context'): return None
        records.append({'step':number,'verified_results':previous['context']})
    return records if len(json.dumps(records,ensure_ascii=False,default=str))<=8000 else None


def recovery_status(step, request, flow):
    """Only a durable successful result/flow advances the cursor."""
    if flow:
        if flow.status=='COMPLETED': return 'completed'
        if flow.status in PENDING_FLOW and flow.expires_at>now(): return 'waiting'
        return 'blocked'
    if request and request.status=='completed': return 'completed'
    if request and request.status=='waiting': return 'question'
    return 'blocked'


def summary(row):
    p=row.payload; idx=first_pending(p); steps=p['steps']
    finished=sum(s['status']=='completed' for s in steps)
    skipped=sum(s['status']=='skipped' for s in steps)
    head=f'План: {finished}/{len(steps)} выполнено'+(f', пропущено: {skipped}' if skipped else '')+'.'
    if row.status==DONE: return head+' План завершён.'
    if row.status==CANCELLED: return head+' План отменён.'
    if idx is not None:
        s=steps[idx]; head+=f'\nСледующий шаг: {s["request"]}'
        if s['status']=='waiting' and s.get('parent_approval'):
            head+='\nОжидается решение родителя. После него продолжите план.'
        elif s['status']=='waiting' and s.get('flow_id'):
            head+=f'\nОтветьте на уточнение или /resume {s["flow_id"]}.'
        elif s['status']=='question':
            head+=f'\nОтветьте через /plan_answer {row.id} ваш ответ.'
        elif s['status']=='blocked':
            head+=f'\nШаг не подтверждён. Проверьте результат; /plan_skip {row.id} — пропустить его.'
    return head+f'\n/plan_resume {row.id} — продолжить; /plan_cancel {row.id} — отменить остаток.'


class Plans:
    def __init__(self,sessions,journal,settings):
        self.sessions=sessions; self.journal=journal; self.settings=settings

    async def scoped(self,s,user,family):
        actor=await s.get(User,user.id)
        require(actor and actor.family_id==family.id and actor.role==user.role,'Доступ изменился.','forbidden')

    async def get(self,user,family,pid):
        async with self.sessions.begin() as s:
            await self.scoped(s,user,family)
            row=await s.get(DialogFlow,pid)
            require(row and row.user_id==user.id and row.family_id==family.id and row.status in STATUSES,
                    'План недоступен.','not_found')
            require(row.expires_at>now(),'Срок плана истёк. Создайте новый запрос.','conflict')
            return row

    async def find_initial(self,user,family,rid):
        async with self.sessions.begin() as s:
            row=await s.get(DialogFlow,rid[:32])
            if row and row.user_id==user.id and row.family_id==family.id and row.status in STATUSES and row.expires_at>now(): return row
        return None

    async def list(self,user,family):
        async with self.sessions.begin() as s:
            await self.scoped(s,user,family)
            return (await s.scalars(select(DialogFlow).where(DialogFlow.user_id==user.id,
                DialogFlow.family_id==family.id,DialogFlow.status==OPEN,DialogFlow.expires_at>now())
                .order_by(DialogFlow.updated_at.desc()).limit(10))).all()

    async def create(self,user,family,rid,steps):
        pid=rid[:32]
        async with self.sessions.begin() as s:
            await self.scoped(s,user,family)
            row=await s.get(DialogFlow,pid)
            if row:
                require(row.user_id==user.id and row.family_id==family.id and row.status in STATUSES,'План недоступен.')
                return row
            # Bound unfinished plans per account. The user lock serializes creation.
            await s.get(User,user.id,with_for_update=True)
            count=await s.scalar(select(func.count()).select_from(DialogFlow).where(DialogFlow.user_id==user.id,DialogFlow.family_id==family.id,DialogFlow.status==OPEN,DialogFlow.expires_at>now()))
            require(count<10,'Слишком много сохранённых планов. Завершите или отмените старые через /plans.','conflict')
            stamp=now(); ttl=min(7,self.settings.operation_retention_days,self.settings.flow_retention_days)
            payload={'day':datetime.now(ZoneInfo(family.timezone)).date().isoformat(),'timezone':family.timezone,
                'steps':[{'request':redact_text(x['request'],model_secrets(self.settings)), 'goals':x['goals'],'depends_on':x.get('depends_on',[]),
                          'status':'ready','attempt':0} for x in steps]}
            require(all(x['request']==y['request'] for x,y in zip(payload['steps'],steps)),
                    'Не могу сохранять секреты в плане. Уберите чувствительные данные.','validation_error')
            row=DialogFlow(id=pid,user_id=user.id,family_id=family.id,status=OPEN,active=False,
                payload=payload,expires_at=stamp+timedelta(days=ttl))
            s.add(row); await s.flush(); return row

    async def save(self,user,family,pid,payload,status=OPEN):
        async with self.sessions.begin() as s:
            await self.scoped(s,user,family)
            row=await s.get(DialogFlow,pid,with_for_update=True,populate_existing=True)
            require(row and row.user_id==user.id and row.family_id==family.id and row.status==OPEN,'План больше недоступен.')
            require(row.expires_at>now(),'Срок плана истёк.','conflict')
            row.payload=payload; row.status=status; row.updated_at=now(); row.revision+=1
            await s.flush(); return row

    async def linked_flow(self,user,family,request_id):
        receipts=await self.journal.receipts(request_id)
        flow_id=None; change=None
        for _,r in receipts:
            if isinstance(r,dict):
                flow_id=r.get('flow_id') or flow_id; change=r.get('pending_approval') or change
        async with self.sessions.begin() as s:
            if flow_id:
                row=await s.get(DialogFlow,flow_id)
                if row and row.user_id==user.id and row.family_id==family.id: return row.id
            if change:
                row=await s.scalar(select(DialogFlow).where(DialogFlow.user_id==user.id,
                    DialogFlow.family_id==family.id,DialogFlow.event_change_id==change))
                if row: return row.id
        return None

    async def reconcile(self,user,family,step):
        """Recover from interruption between journal commit and cursor update."""
        rid=step.get('rid')
        if not rid: return
        async with self.sessions.begin() as s:
            request=await s.get(AgentRequest,rid)
            if request and (request.user_id!=user.id or request.family_id!=family.id):
                step['status']='blocked'; return
        flow_id=step.get('flow_id') or await self.linked_flow(user,family,rid)
        flow=None
        if flow_id:
            async with self.sessions.begin() as s:
                flow=await s.get(DialogFlow,flow_id)
                if flow and (flow.user_id!=user.id or flow.family_id!=family.id): flow=None
            step['flow_id']=flow_id
            step['parent_approval']=bool(flow and flow.event_change_id)
        step['status']=recovery_status(step,request,flow)
        if step['status']=='completed':
            if flow:
                resumed=flow.payload.get('plan_context',[])
                if not resumed and flow.event_change_id and flow.payload.get('decision')=='approved':
                    resumed=context_data([(flow.payload['tool'],{'approved':True,**flow.payload.get('args',{})})],step['goals'],self.settings)
                combined=[*(request.trace.get('plan_context',[]) if request else []),*resumed]
                step['context']=combined if len(json.dumps(combined,ensure_ascii=False))<=4000 else []
            elif request: step['context']=request.trace.get('plan_context',[])
        if step['status']=='question' and request:
            step['question']=request.answer
        # A partial step without an intact pending flow must not be replayed.
        if step['status']=='question' and await self.journal.receipts(rid): step['status']='blocked'

    async def for_flow(self,user,family,flow_id):
        for row in await self.list(user,family):
            i=first_pending(row.payload)
            if i is not None and row.payload['steps'][i].get('flow_id')==flow_id: return row.id
        return None

    async def handle(self,user,family,text,lock_session,execute,control_rid=None):
        command,_,rest=text.strip().partition(' '); command=command.casefold()
        if command=='/plans':
            rows=await self.list(user,family)
            return ('\n\n'.join(summary(x) for x in rows) if rows else 'Нет сохранённых планов.'),'completed'
        pid,_,answer=rest.strip().partition(' ')
        if not pid:
            rows=await self.list(user,family)
            if len(rows)!=1: return ('Укажите ID плана из /plans.','waiting')
            pid=rows[0].id
        return await self.advance(user,family,pid,lock_session,execute,command=command,answer=answer,control_rid=control_rid)

    async def advance(self,user,family,pid,lock_session,execute,*,command='/plan_resume',answer='',control_rid=None):
        # Reuse the outer transaction connection for an advisory lock, no extra pool slot.
        require(await self.journal.lock(lock_session,stable_id('plan',pid)), 'Этот план уже обрабатывается.','conflict')
        row=await self.get(user,family,pid)
        if row.status!=OPEN: return summary(row),'completed'
        p={**row.payload,'steps':[dict(x) for x in row.payload['steps']]}; steps=p['steps']
        i=first_pending(p)
        if i is not None and steps[i]['status'] in ('running','waiting','question'):
            await self.reconcile(user,family,steps[i]); i=first_pending(p)
        if command=='/plan_cancel':
            # Cancel the associated local clarification/confirmation too. Parent
            # approval requests are not revoked implicitly; their decision is separate.
            if i is not None and steps[i].get('flow_id'):
                await self.cancel_flow(user,family,steps[i]['flow_id'])
            row=await self.save(user,family,pid,p,CANCELLED)
            note='\nРанее отправленный запрос согласования остаётся отдельным действием.' if i is not None and steps[i].get('parent_approval') else ''
            return summary(row)+note,'completed'
        if control_rid and control_rid in p.get('controls',[]):
            command='/plan_resume'; answer=''
        if command=='/plan_skip':
            require(i is not None and steps[i]['status']=='blocked','Пропустить можно только неподтверждённый шаг.','conflict')
            steps[i]['status']='skipped'; i=first_pending(p)
            if control_rid: p['controls']=[*p.get('controls',[]),control_rid]
        elif command=='/plan_answer':
            require(i is not None and steps[i]['status']=='question' and answer.strip(),'Нет вопроса плана или не указан ответ.','conflict')
            clean=redact_text(answer.strip(),model_secrets(self.settings))
            require(clean==answer.strip() and len(clean)<=1000,'Уточнение слишком длинное или содержит секрет.','validation_error')
            require(steps[i]['attempt']<3,'Слишком много уточнений. Создайте новый запрос.','conflict')
            steps[i].update(status='ready',attempt=steps[i]['attempt']+1,clarification=clean)
            for k in ('rid','question','flow_id'): steps[i].pop(k,None)
            if control_rid: p['controls']=[*p.get('controls',[]),control_rid]
        day=datetime.now(ZoneInfo(family.timezone)).date().isoformat()
        if (p['day']!=day or p['timezone']!=family.timezone) and i is not None:
            if command=='/plan_resume' and answer.casefold()=='today': p.update(day=day,timezone=family.timezone)
            else:
                row=await self.save(user,family,pid,p)
                return f'Дата или часовой пояс изменились. Проверьте сроки оставшихся шагов. /plan_resume {pid} today — продолжить с текущей датой.\n'+summary(row),'waiting'
        row=await self.save(user,family,pid,p,DONE if i is None else OPEN)
        if i is None: return summary(row),'completed'
        messages=[]
        while i is not None:
            if p['day']!=datetime.now(ZoneInfo(family.timezone)).date().isoformat():
                return '\n\n'.join(messages+['Наступил новый день. Проверьте сроки: /plan_resume '+pid+' today',summary(row)]),'waiting'
            step=steps[i]
            if step['status']!='ready':
                if step.get('question') and step['status']=='question': messages.append(step['question'])
                return '\n\n'.join(messages+[summary(row)]),'waiting'
            # Never steal an unrelated active dialog from the user.
            async with self.sessions.begin() as s:
                active=await s.scalar(select(DialogFlow.id).where(DialogFlow.user_id==user.id,
                    DialogFlow.family_id==family.id,DialogFlow.active.is_(True),DialogFlow.status.in_(PENDING_FLOW),DialogFlow.expires_at>now()))
            if active:
                return '\n\n'.join(messages+['Сначала завершите или отложите текущий диалог (/pause).',summary(row)]),'waiting'
            dependencies=dependency_context(steps,step)
            if dependencies is None:
                step['status']='blocked'; row=await self.save(user,family,pid,p)
                return '\n\n'.join(messages+['Нет подтверждённых данных предыдущего шага. Зависимое действие не выполнено.',summary(row)]),'waiting'
            rid=step_id(pid,i,step['attempt']); step.update(status='running',rid=rid)
            row=await self.save(user,family,pid,p)  # persist before any side effect
            record,fresh=await self.journal.start(rid,user)
            if not fresh:
                await self.reconcile(user,family,step)
            else:
                request=step['request']
                if step.get('clarification'): request+='\nУточнение пользователя: '+step['clarification']
                try:
                    response,status,context=await execute(request,rid,step['goals'],dependencies)
                    await self.journal.finish(rid,response,status,{'plan_id':pid,'step':i+1,'plan_context':context})
                    messages.append(f'Шаг {i+1}:\n'+response)
                    await self.reconcile(user,family,step)
                except Exception:
                    # No retry of an uncertain write. Keep RUNNING until explicit resume reconciles journal/flow.
                    return '\n\n'.join(messages+['Связь прервалась. Проверьте результат и продолжите сохранённый план.',summary(row)]),'partial'
            i=first_pending(p)
            row=await self.save(user,family,pid,p,DONE if i is None else OPEN)
            if i is None: return '\n\n'.join(messages+[summary(row)]),'completed'
        return summary(row),'completed'

    async def cancel_flow(self,user,family,flow_id):
        async with self.sessions.begin() as s:
            await self.scoped(s,user,family)
            row=await s.get(DialogFlow,flow_id,with_for_update=True)
            if row and row.user_id==user.id and row.family_id==family.id and row.status in PENDING_FLOW and not row.event_change_id:
                row.status='CANCELLED'; row.active=False; row.updated_at=now(); row.revision+=1
