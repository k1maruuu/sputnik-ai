import hashlib
import secrets
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
from sqlalchemy import select, or_, and_
from sqlalchemy.dialects.postgresql import insert
from app.domain.models import *

class DomainError(Exception):
    def __init__(self, message, code='error'):
        super().__init__(message)
        self.code=code

def require(ok, message='Нет доступа к этому действию.', code=None):
    if not ok: raise DomainError(message,code or ('forbidden' if message=='Нет доступа к этому действию.' else 'error'))

def local_dt(value, tz):
    try:
        result = datetime.fromisoformat(value)
        return (result.replace(tzinfo=ZoneInfo(tz)) if result.tzinfo is None else result).astimezone(timezone.utc)
    except (ValueError, TypeError): raise DomainError('Укажите дату и время в ISO-формате.')

def matches(task, day):
    if day < task.start_date: return False
    return {'once': day == task.start_date, 'daily': True, 'weekly': day.weekday() == task.start_date.weekday(), 'weekdays': day.weekday() in task.weekdays}.get(task.recurrence, False)

async def enqueue(s, recipient, message, due=None, key=None):
    if key:
        await s.execute(insert(Notification).values(recipient_id=recipient, text=message, due_at=due or now(), dedupe_key=key, attempts=0).on_conflict_do_nothing(index_elements=['dedupe_key']))
    else: s.add(Notification(recipient_id=recipient,text=message,due_at=due or now()))

async def materialize(s, task, family, day):
    if not task.active or not matches(task,day): return
    due = datetime.combine(day,time.fromisoformat(task.local_time),ZoneInfo(family.timezone)).astimezone(timezone.utc)
    oid = (await s.execute(insert(TaskOccurrence).values(task_id=task.id,day=day,due_at=due,status='active').on_conflict_do_nothing(index_elements=['task_id','day']).returning(TaskOccurrence.id))).scalar_one_or_none()
    if oid and task.reminder_minutes and due > now():
        await enqueue(s,task.child_id,f'🐰 Поручение #{oid}: {task.description}',max(now(),due-timedelta(minutes=task.reminder_minutes)),f'task:{oid}')

async def finish_event_change(s,c,status):
    c.status=status
    labels={'approved':'подтвержден','rejected':'отклонен','expired':'истек','stale':'устарел'}
    await enqueue(s,c.requester_id,f'Запрос №{c.id}: {labels[status]}.',key=f'event-change-result:{c.id}')
    rows=(await s.scalars(select(DialogFlow).where(DialogFlow.event_change_id==c.id,DialogFlow.status=='CONFIRMATION_REQUIRED').with_for_update())).all()
    for row in rows:
        row.status='COMPLETED' if status=='approved' else 'FAILED'; row.active=False
        row.updated_at=now(); row.revision+=1; row.payload={**row.payload,'decision':status}

class Accounts:
    def __init__(self,s): self.s=s
    async def register_parent(self,uid,name,city,tz):
        require(not await self.s.get(User,uid),'Аккаунт уже зарегистрирован.')
        f=Family(city=city,timezone=tz); self.s.add(f); await self.s.flush()
        self.s.add(User(id=uid,family_id=f.id,role='parent',name=name[:80]))
    async def invite(self,uid,role):
        u=await self.s.get(User,uid); require(u and u.role=='parent'); require(role in ('child','parent'))
        token=secrets.token_urlsafe(18)
        self.s.add(Invite(digest=hashlib.sha256(token.encode()).hexdigest(),family_id=u.family_id,role=role,expires_at=now()+timedelta(minutes=30)))
        return token
    async def join(self,uid,name,token,grade=None):
        require(not await self.s.get(User,uid),'Аккаунт уже зарегистрирован.')
        inv=await self.s.get(Invite,hashlib.sha256(token.encode()).hexdigest(),with_for_update=True)
        require(inv and not inv.used and inv.expires_at>now(),'Код недействителен или истек.')
        # serialize family membership changes to guarantee cross-links
        await self.s.get(Family,inv.family_id,with_for_update=True)
        u=User(id=uid,name=name[:80],family_id=inv.family_id,role=inv.role,grade=grade if inv.role=='child' else None)
        self.s.add(u); await self.s.flush(); inv.used=True
        others=(await self.s.scalars(select(User).where(User.family_id==u.family_id,User.role!=u.role))).all()
        for other in others:
            self.s.add(ParentChildLink(parent_id=u.id if u.role=='parent' else other.id,child_id=u.id if u.role=='child' else other.id))
        return u.role

class Services:
    def __init__(self,s,user,family): self.s=s; self.u=user; self.f=family
    @property
    def today(self): return datetime.now(ZoneInfo(self.f.timezone)).date()
    def parent(self): require(self.u.role=='parent')
    def child(self): require(self.u.role=='child')
    async def children(self):
        self.parent()
        rows=(await self.s.scalars(select(User).join(ParentChildLink,ParentChildLink.child_id==User.id).where(ParentChildLink.parent_id==self.u.id,User.family_id==self.f.id))).all()
        return [{'id':x.public_id,'label':f'Школьник {i+1}','grade':x.grade} for i,x in enumerate(sorted(rows,key=lambda item:item.public_id))]
    async def target(self,child_id=None):
        if self.u.role=='child':
            require(child_id is None or str(child_id)==self.u.public_id); return self.u.id
        children=await self.children()
        if child_id is None:
            require(len(children)==1,'Выберите школьника из списка детей.','clarification_required'); child_id=children[0]['id']
        require(str(child_id) in [x['id'] for x in children]); return await self.s.scalar(select(User.id).where(User.public_id==child_id,User.family_id==self.f.id))
    async def parents(self):
        return (await self.s.scalars(select(ParentChildLink.parent_id).where(ParentChildLink.child_id==self.u.id))).all()
    async def tasks(self,child_id=None):
        cid=await self.target(child_id)
        tasks=(await self.s.scalars(select(Task).where(Task.family_id==self.f.id,Task.child_id==cid,Task.active.is_(True)))).all()
        for t in tasks: await materialize(self.s,t,self.f,self.today)
        rows=(await self.s.execute(select(TaskOccurrence,Task).join(Task).where(Task.family_id==self.f.id,Task.child_id==cid,Task.active.is_(True),TaskOccurrence.status=='active',TaskOccurrence.day<=self.today).order_by(TaskOccurrence.due_at))).all()
        return [{'id':o.id,'description':t.description,'task_id':t.id,'due':o.due_at.astimezone(ZoneInfo(self.f.timezone)).isoformat()} for o,t in rows]
    async def create_task(self,description,day,clock,child_id=None,recurrence='once',weekdays=None,reminder=0):
        self.parent(); cid=await self.target(child_id); start=date.fromisoformat(day); require(len(clock)==5,'Время HH:MM.'); time.fromisoformat(clock)
        require(start>=self.today,'Дата не может быть в прошлом.'); require(recurrence in ('once','daily','weekly','weekdays')); require(0<=reminder<=10080)
        require(recurrence!='weekdays' or (weekdays and all(0<=d<=6 for d in weekdays)),'Нужны дни недели 0–6.')
        t=Task(family_id=self.f.id,creator_id=self.u.id,child_id=cid,description=description[:400],start_date=start,recurrence=recurrence,weekdays=weekdays or [],local_time=clock[:5],reminder_minutes=reminder)
        self.s.add(t); await self.s.flush(); await materialize(self.s,t,self.f,start)
        return {'task_id':t.id,'description':t.description}
    async def occurrence(self,oid):
        row=(await self.s.execute(select(TaskOccurrence,Task).join(Task).where(TaskOccurrence.id==oid,Task.family_id==self.f.id).with_for_update(of=TaskOccurrence))).first()
        require(row is not None,'Задание не найдено.','not_found'); o,t=row; await self.target((await self.s.get(User,t.child_id)).public_id); return o,t
    async def done(self,oid):
        self.child(); o,t=await self.occurrence(oid); require(t.active and o.day<=self.today,'Задание недоступно.')
        if o.status=='done' or o.status=='confirmed': return {'id':oid,'status':o.status}
        require(o.status=='active'); o.status='done'; o.completed_at=now()
        for pid in await self.parents(): await enqueue(self.s,pid,f'🐰 Выполнено #{oid}: {t.description}. {o.completed_at.astimezone(ZoneInfo(self.f.timezone)):%H:%M}. /confirm {oid}',key=f'done:{oid}:{pid}')
        return {'id':oid,'status':o.status}
    async def confirm(self,oid,comment=''):
        self.parent(); o,t=await self.occurrence(oid); require(o.status in ('done','confirmed'),'Школьник еще не отметил выполнение.')
        if o.status=='confirmed': return {'id':oid,'status':o.status}
        o.status='confirmed'; o.confirmed_at=now(); o.comment=comment[:500]
        await enqueue(self.s,t.child_id,f'✅ Родитель подтвердил: {t.description}. {o.comment}',key=f'confirm:{oid}')
        return {'id':oid,'status':o.status}
    async def skip(self,oid):
        self.parent(); o,t=await self.occurrence(oid); require(o.status=='active'); o.status='skipped'; return {'id':oid,'status':o.status}
    async def cancel_task(self,task_id):
        self.parent(); t=await self.s.get(Task,task_id,with_for_update=True); require(t and t.family_id==self.f.id); await self.target((await self.s.get(User,t.child_id)).public_id); t.active=False; return {'task_id':task_id,'active':False}
    async def change_recurrence(self,task_id,recurrence,weekdays=None):
        self.parent(); t=await self.s.get(Task,task_id,with_for_update=True); require(t and t.family_id==self.f.id); await self.target((await self.s.get(User,t.child_id)).public_id)
        require(t.active and recurrence in ('daily','weekly','weekdays')); require(recurrence!='weekdays' or (weekdays and all(0<=d<=6 for d in weekdays)))
        t.recurrence=recurrence; t.weekdays=weekdays or []; t.start_date=self.today
        rows=(await self.s.scalars(select(TaskOccurrence).where(TaskOccurrence.task_id==t.id,TaskOccurrence.day>self.today,TaskOccurrence.status=='active'))).all()
        for o in rows:
            if not matches(t,o.day): o.status='skipped'
        return {'task_id':task_id,'recurrence':recurrence,'effective_from':str(self.today)}
    async def shopping(self):
        rows=(await self.s.scalars(select(ShoppingItem).where(ShoppingItem.family_id==self.f.id).order_by(ShoppingItem.id))).all()
        return [{'id':x.id,'title':x.title,'purchased':x.purchased} for x in rows]
    async def add_item(self,title):
        x=ShoppingItem(family_id=self.f.id,title=title[:200]); self.s.add(x); await self.s.flush(); return {'id':x.id,'title':x.title}
    async def change_item(self,item_id,action):
        x=await self.s.get(ShoppingItem,item_id,with_for_update=True); require(x and x.family_id==self.f.id,'Позиция не найдена.','not_found'); require(action in ('buy','delete'))
        if action=='delete': await self.s.delete(x)
        elif not x.purchased:
            x.purchased=True
            if self.u.role=='child':
                for pid in await self.parents(): await enqueue(self.s,pid,f'🛒 Куплено: {x.title}',key=f'shop:{x.id}:{pid}')
        return {'id':item_id,'action':action}
    async def events(self,day,days=1,calendar='both',child_id=None):
        require(1<=days<=7 and calendar in ('both','school','family')); start=local_dt(day+'T00:00',self.f.timezone); end=local_dt((date.fromisoformat(day)+timedelta(days=days)).isoformat()+'T00:00',self.f.timezone)
        cond=[]
        if calendar in ('both','family'): cond.append(Event.calendar=='family')
        if calendar in ('both','school'):
            if self.u.role=='parent' and child_id is None:
                ids=[await self.target(x['id']) for x in await self.children()]
            else: ids=[await self.target(child_id)]
            cond.append(and_(Event.calendar=='school',Event.child_id.in_(ids)))
        rows=(await self.s.scalars(select(Event).where(Event.family_id==self.f.id,Event.cancelled.is_(False),Event.starts_at>=start,Event.starts_at<end,or_(*cond)).order_by(Event.starts_at))).all()
        return [{'id':e.id,'title':e.title,'calendar':e.calendar,'time':e.starts_at.astimezone(ZoneInfo(self.f.timezone)).isoformat()} for e in rows]
    async def create_event(self,title,starts_at,calendar='family',child_id=None):
        require(calendar in ('school','family')); dt=local_dt(starts_at,self.f.timezone); require(dt>now(),'Время уже прошло.')
        e=Event(family_id=self.f.id,creator_id=self.u.id,child_id=await self.target(child_id) if calendar=='school' else None,calendar=calendar,title=title[:200],starts_at=dt)
        self.s.add(e); await self.s.flush(); return {'id':e.id,'title':e.title,'time':dt.astimezone(ZoneInfo(self.f.timezone)).isoformat()}
    async def calendar_target(self,event_id):
        e=await self.s.get(Event,event_id,with_for_update=True); require(e and e.family_id==self.f.id and not e.cancelled,'Событие не найдено.','not_found')
        if e.child_id: await self.target((await self.s.get(User,e.child_id)).public_id)
        return e
    async def event_change(self,event_id,action,new_time=None,*,approval_hours=24):
        e=await self.calendar_target(event_id); require(action in ('move','cancel'))
        dt=local_dt(new_time,self.f.timezone) if action=='move' else None
        require(e.starts_at>now() and (dt is None or dt>now()),'Время уже прошло.','conflict')
        creator=await self.s.get(User,e.creator_id)
        if creator.role=='parent' and creator.id!=self.u.id:
            # Reuse an identical live request rather than send duplicate notifications.
            q=select(EventChange).where(EventChange.event_id==e.id,EventChange.requester_id==self.u.id,
                EventChange.action==action,EventChange.new_time==dt,EventChange.status=='pending',
                EventChange.expected_version==e.version,EventChange.expires_at>now())
            c=await self.s.scalar(q.limit(1))
            if c is None:
                c=EventChange(event_id=e.id,requester_id=self.u.id,action=action,new_time=dt,
                    expected_version=e.version,expires_at=now()+timedelta(hours=approval_hours)); self.s.add(c); await self.s.flush()
                before=e.starts_at.astimezone(ZoneInfo(self.f.timezone)).strftime('%d.%m %H:%M')
                after=dt.astimezone(ZoneInfo(self.f.timezone)).strftime('%d.%m %H:%M') if dt else 'отмена'
                await enqueue(self.s,creator.id,f'Запрос №{c.id}: «{e.title}»\nБыло: {before}\nБудет: {after}\n/approve {c.id} или /reject {c.id}',key=f'event-change:{c.id}')
            return {'pending_approval':c.id,'title':e.title,'expires_at':c.expires_at.isoformat()}
        if action=='cancel': e.cancelled=True
        else: e.starts_at=dt
        e.version+=1
        return {'id':event_id,'action':action}
    async def approve(self,change_id,accept=True):
        self.parent()
        # Lock event before change (same order as creation); re-read after locking.
        first=await self.s.get(EventChange,change_id); require(first,'Запрос не найден.','not_found')
        e=await self.s.get(Event,first.event_id,with_for_update=True)
        require(e and e.family_id==self.f.id and e.creator_id==self.u.id)
        c=await self.s.get(EventChange,change_id,with_for_update=True,populate_existing=True)
        if c.status!='pending': return {'id':change_id,'status':c.status,'already_decided':True}
        requester=await self.s.get(User,c.requester_id)
        linked=True
        if requester and e.child_id:
            if requester.role=='child': linked=requester.id==e.child_id
            elif requester.role=='parent': linked=bool(await self.s.get(ParentChildLink,(requester.id,e.child_id)))
            else: linked=False
        if c.expires_at<=now(): status='expired'
        elif not linked or not requester or requester.family_id!=self.f.id or e.cancelled or e.version!=c.expected_version or e.starts_at<=now() or (c.action=='move' and (not c.new_time or c.new_time<=now())): status='stale'
        elif not accept: status='rejected'
        else:
            if c.action=='cancel': e.cancelled=True
            else: e.starts_at=c.new_time
            e.version+=1; status='approved'
        await finish_event_change(self.s,c,status)
        return {'id':change_id,'status':status}
    async def remind(self,title,when):
        due=local_dt(when,self.f.timezone); require(due>now(),'Время уже прошло.'); await enqueue(self.s,self.u.id,'⏰ '+title[:400],due); return {'scheduled':due.astimezone(ZoneInfo(self.f.timezone)).isoformat()}
    async def recurring_reminder(self,title,day,clock,recurrence='daily',weekdays=None):
        start=date.fromisoformat(day); require(len(clock)==5); time.fromisoformat(clock); require(start>=self.today)
        require(recurrence in ('daily','weekly','weekdays')); require(recurrence!='weekdays' or (weekdays and all(0<=d<=6 for d in weekdays)))
        r=ReminderRule(user_id=self.u.id,title=title[:400],start_date=start,local_time=clock,recurrence=recurrence,weekdays=weekdays or []); self.s.add(r); await self.s.flush()
        return {'id':r.id,'title':r.title,'recurrence':r.recurrence}
    async def reminders(self):
        rows=(await self.s.scalars(select(ReminderRule).where(ReminderRule.user_id==self.u.id,ReminderRule.active.is_(True)))).all()
        return [{'id':r.id,'title':r.title,'time':r.local_time,'recurrence':r.recurrence} for r in rows]
    async def cancel_reminder(self,rule_id):
        r=await self.s.get(ReminderRule,rule_id,with_for_update=True); require(r and r.user_id==self.u.id,'Напоминание не найдено.','not_found'); r.active=False
        return {'id':rule_id,'active':False}
    async def city(self,city):
        self.parent(); self.f.city=city[:100]; return {'city':self.f.city}
    async def reports(self,child_id=None):
        self.parent(); cid=await self.target(child_id)
        rows=(await self.s.execute(select(TaskOccurrence,Task).join(Task).where(Task.child_id==cid,Task.family_id==self.f.id).order_by(TaskOccurrence.id.desc()).limit(20))).all()
        sessions=(await self.s.scalars(select(HomeworkSession).where(HomeworkSession.child_id==cid,HomeworkSession.result.is_not(None)).order_by(HomeworkSession.id.desc()).limit(10))).all()
        return {'tasks':[{'id':o.id,'description':t.description,'status':o.status,'day':str(o.day),'comment':o.comment} for o,t in rows], 'homework':[{'id':x.id,'topic':x.topic,'result':x.result,'date':x.created_at.isoformat()} for x in sessions]}
