import hashlib
import hmac
import base64
import re
from collections import Counter
import secrets
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
from sqlalchemy import select, or_, and_, func, delete, update
from sqlalchemy.dialects.postgresql import insert
from app.domain.models import *
from app.security import redact_text, valid_city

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

async def enqueue(s, recipient, message, due=None, key=None, *, kind='other', child_id=None):
    values=dict(recipient_id=recipient,text=message,due_at=due or now(),dedupe_key=key,
                attempts=0,kind=kind,subject_child_id=child_id,status='pending')
    if key:
        await s.execute(insert(Notification).values(**values).on_conflict_do_nothing(index_elements=['dedupe_key']))
    else: s.add(Notification(**values))

async def cancel_pending(s,key,*,prefix=False):
    match=Notification.dedupe_key.startswith(key) if prefix else Notification.dedupe_key==key
    await s.execute(update(Notification).where(match,Notification.status.in_(('pending','failed')))
                    .values(status='cancelled',terminal_at=now()))

async def materialize(s, task, family, day):
    if not task.active or not matches(task,day): return
    due = datetime.combine(day,time.fromisoformat(task.local_time),ZoneInfo(family.timezone)).astimezone(timezone.utc)
    oid = (await s.execute(insert(TaskOccurrence).values(task_id=task.id,day=day,due_at=due,status='missed' if task.recurrence!='once' and day<datetime.now(ZoneInfo(family.timezone)).date() else 'active').on_conflict_do_nothing(index_elements=['task_id','day']).returning(TaskOccurrence.id))).scalar_one_or_none()
    if oid and task.reminder_minutes and due > now():
        scheduled=max(now(),due-timedelta(minutes=task.reminder_minutes))
        await enqueue(s,task.child_id,f'🛰️ Пора выполнить: {task.description}',scheduled,f'task:{oid}',kind='task_reminder',child_id=task.child_id)
        return scheduled.astimezone(ZoneInfo(family.timezone))

async def recover_task(s,task,family,today,days):
    if task.recurrence=='once':
        if task.start_date<=today+timedelta(days=1): await materialize(s,task,family,task.start_date)
        return
    # Old active rows become history, even if older than the recovery window.
    from sqlalchemy import update
    await s.execute(update(TaskOccurrence).where(TaskOccurrence.task_id==task.id,
        TaskOccurrence.day<today,TaskOccurrence.status=='active',TaskOccurrence.attempt==0).values(status='missed'))
    start=max(task.start_date,today-timedelta(days=days))
    horizon=today+timedelta(days=max(1,(task.reminder_minutes+1439)//1440))
    existing=set((await s.scalars(select(TaskOccurrence.day).where(TaskOccurrence.task_id==task.id,TaskOccurrence.day>=start,TaskOccurrence.day<=horizon))).all())
    for i in range(max(0,(horizon-start).days+1)):
        day=start+timedelta(days=i)
        if day not in existing: await materialize(s,task,family,day)

async def finish_event_change(s,c,status):
    c.status=status
    labels={'approved':'подтвержден','rejected':'отклонен','expired':'истек','stale':'устарел'}
    await cancel_pending(s,f'event-change:{c.id}')
    requester=await s.get(User,c.requester_id)
    event=await s.get(Event,c.event_id)
    child_id=requester.id if requester and requester.role=='child' else event.child_id if event else None
    await enqueue(s,c.requester_id,f'Изменение события «{event.title if event else "Календарь"}»: {labels[status]}.',key=f'event-change-result:{c.id}',kind='calendar_result',child_id=child_id)
    rows=(await s.scalars(select(DialogFlow).where(DialogFlow.event_change_id==c.id,DialogFlow.status=='CONFIRMATION_REQUIRED').with_for_update())).all()
    for row in rows:
        row.status='COMPLETED' if status=='approved' else 'FAILED'; row.active=False
        row.updated_at=now(); row.revision+=1; row.payload={**row.payload,'decision':status}

def child_name(value):
    name=' '.join(value.split()) if isinstance(value,str) else ''
    require(1<=len(name)<=40 and any(c.isalpha() for c in name) and all(c.isalpha() or c in " -'’" for c in name),
            'Введите имя или короткий псевдоним (до 40 символов, без цифр и личных данных).')
    return name


class Accounts:
    def __init__(self,s,settings=None): self.s=s; self.settings=settings
    async def register_parent(self,uid,name,city,tz,*,demo=False):
        require(not await self.s.get(User,uid),'Аккаунт уже зарегистрирован.')
        require(valid_city(city),'Укажите только название города.')
        ZoneInfo(tz)
        name=child_name(name)
        f=Family(city=city,timezone=tz,is_demo=demo); self.s.add(f); await self.s.flush()
        self.s.add(User(id=uid,family_id=f.id,role='parent',name=name)); await self.s.flush()
        return f.id
    async def parent_family(self,uid):
        u=await self.s.get(User,uid); require(u and u.role=='parent')
        f=await self.s.get(Family,u.family_id,with_for_update=True); require(f)
        u=await self.s.get(User,uid,populate_existing=True); require(u and u.family_id==f.id and u.role=='parent')
        return u,f
    async def invite(self,uid,role,*,token=None):
        u,f=await self.parent_family(uid); require(role in ('child','parent'))
        live=(Invite.family_id==f.id,Invite.used.is_(False),Invite.revoked.is_(False),Invite.expires_at>now())
        count=await self.s.scalar(select(func.count()).select_from(Invite).where(*live))
        require(count<getattr(self.settings,'max_active_invites',10),'Слишком много активных приглашений.')
        if f.is_demo:
            require(self.settings is None or self.settings.demo_mode,'Демо отключено.')
            require(role=='child','В демосемье только один проверяющий-родитель.')
            members=await self.s.scalar(select(func.count()).select_from(User).where(User.family_id==f.id))
            require(members+count<getattr(self.settings,'demo_max_members',2),'Лимит демосемьи достигнут.')
        token=token or secrets.token_urlsafe(18)
        self.s.add(Invite(digest=hashlib.sha256(token.encode()).hexdigest(),family_id=u.family_id,role=role,creator_id=u.id,expires_at=now()+timedelta(minutes=30)))
        return token
    def _agent_invite_token(self,ticket):
        # Only a server-side key can turn a delivery ticket into a bearer code.
        require(isinstance(ticket,str) and re.fullmatch(r'[0-9a-f]{32}',ticket),'Некорректное приглашение.')
        key=self.settings.bot_token.get_secret_value() if self.settings is not None else ''
        require(key,'Создание приглашения временно недоступно.')
        digest=hmac.new(key.encode(),b'sputnik:invite:v1:'+ticket.encode(),hashlib.sha256).digest()[:18]
        return base64.urlsafe_b64encode(digest).decode('ascii')
    async def agent_invite(self,uid,role):
        ticket=secrets.token_hex(16)
        await self.invite(uid,role,token=self._agent_invite_token(ticket))
        return {'delivery_ticket':ticket,'role':role}
    async def deliver_agent_invite(self,uid,ticket):
        u,f=await self.parent_family(uid)
        token=self._agent_invite_token(ticket)
        row=await self.s.get(Invite,hashlib.sha256(token.encode()).hexdigest())
        require(row and row.family_id==f.id and row.creator_id==u.id and not row.used and not row.revoked and row.expires_at>now(),'Приглашение уже недоступно. Создайте новое.','not_found')
        return token,row.role
    async def invitations(self,uid):
        _,f=await self.parent_family(uid)
        rows=(await self.s.scalars(select(Invite).where(Invite.family_id==f.id,Invite.expires_at>now(),Invite.used.is_(False),Invite.revoked.is_(False)).order_by(Invite.created_at.desc()))).all()
        return [{'id':x.digest[:16],'role':x.role,'expires_at':x.expires_at.astimezone(ZoneInfo(f.timezone)).strftime('%d.%m %H:%M')} for x in rows]
    async def revoke(self,uid,ident):
        _,f=await self.parent_family(uid)
        require(len(ident)==16 and all(c in '0123456789abcdef' for c in ident),'Не удалось найти приглашение.')
        rows=(await self.s.scalars(select(Invite).where(Invite.family_id==f.id,Invite.digest.startswith(ident)).with_for_update())).all()
        require(len(rows)==1 and not rows[0].used and not rows[0].revoked and rows[0].expires_at>now(),'Приглашение недоступно.')
        rows[0].revoked=True
    async def invite_role(self,digest):
        inv=await self.s.get(Invite,digest)
        require(inv and not inv.used and not inv.revoked and inv.expires_at>now(),
                'Приглашение уже использовано, отозвано или истекло. Попросите у родителя новую ссылку.')
        return inv.role
    async def join(self,uid,name,token,grade=None):
        require(isinstance(token,str) and 1<=len(token)<=128,'Код недействителен или истек.')
        return await self.join_by_digest(uid,name,hashlib.sha256(token.encode()).hexdigest(),grade)
    async def join_by_digest(self,uid,name,digest,grade=None):
        require(not await self.s.get(User,uid),'Аккаунт уже зарегистрирован.')
        # Lock family before invite, consistent with invite/revoke/delete.
        first=await self.s.get(Invite,digest); require(first,'Код недействителен или истек.')
        f=await self.s.get(Family,first.family_id,with_for_update=True); require(f,'Код недействителен или истек.')
        inv=await self.s.get(Invite,digest,with_for_update=True,populate_existing=True)
        require(inv and not inv.used and not inv.revoked and inv.expires_at>now(),'Код недействителен или истек.')
        require(inv.role in ('child','parent'))
        if f.is_demo:
            require(self.settings is None or self.settings.demo_mode,'Демо отключено.')
            members=await self.s.scalar(select(func.count()).select_from(User).where(User.family_id==f.id))
            require(inv.role=='child' and members<getattr(self.settings,'demo_max_members',2),'Лимит демосемьи достигнут.')
        require(inv.role!='child' or (grade is not None and 1<=grade<=11),'Для школьника: /join КОД КЛАСС ИМЯ (класс от 1 до 11).')
        require(inv.role!='parent' or grade is None,'Для родителя: /join КОД ИМЯ.')
        name=child_name(name)
        u=User(id=uid,name=name,family_id=inv.family_id,role=inv.role,grade=grade if inv.role=='child' else None)
        self.s.add(u); await self.s.flush(); inv.used=True
        others=(await self.s.scalars(select(User).where(User.family_id==u.family_id,User.role!=u.role))).all()
        for other in others:
            self.s.add(ParentChildLink(parent_id=u.id if u.role=='parent' else other.id,child_id=u.id if u.role=='child' else other.id))
        return u.role

class Services:
    def __init__(self,s,user,family,recovery_days=14):
        require(user and family and user.family_id==family.id and user.role in ('parent','child'))
        self.s=s; self.u=user; self.f=family; self.recovery_days=recovery_days
    @property
    def today(self): return datetime.now(ZoneInfo(self.f.timezone)).date()
    def parent(self): require(self.u.role=='parent','С этим может помочь родитель в Спутнике.','forbidden')
    def child(self): require(self.u.role=='child','Это действие выполняет школьник со своего аккаунта.','forbidden')
    async def create_invitation(self,invite_role,settings=None):
        self.parent()
        return await Accounts(self.s,settings).agent_invite(self.u.id,invite_role)
    async def get_invitations(self):
        self.parent()
        return await Accounts(self.s).invitations(self.u.id)
    async def revoke_invitation(self,invitation_id):
        self.parent()
        await Accounts(self.s).revoke(self.u.id,invitation_id)
        return {'status':'revoked'}
    async def children(self):
        self.parent()
        rows=(await self.s.scalars(select(User).join(ParentChildLink,ParentChildLink.child_id==User.id).where(ParentChildLink.parent_id==self.u.id,User.family_id==self.f.id,User.role=='child'))).all()
        rows=sorted(rows,key=lambda x:(x.name.casefold(),x.public_id))
        counts=Counter(x.name.casefold() for x in rows); seen=Counter()
        result=[]
        for x in rows:
            key=x.name.casefold(); seen[key]+=1
            label=x.name if counts[key]==1 else f'{x.name} ({seen[key]})'
            result.append({'id':x.public_id,'label':label,'grade':x.grade})
        return result
    async def rename_child(self,name):
        name=child_name(name)
        cid=await self.target()
        child=await self.s.get(User,cid,with_for_update=True)
        require(child and child.family_id==self.f.id and child.role=='child')
        child.name=name
        return name
    async def selected_child(self):
        if self.u.role!='parent' or not getattr(self.u,'selected_child',None): return None
        return self.u.selected_child if any(x['id']==self.u.selected_child for x in await self.children()) else None
    async def select_child(self,child_id):
        self.parent()
        if child_id is not None: await self.target(child_id)
        self.u.selected_child=child_id
    async def target(self,child_id=None):
        if self.u.role=='child':
            require(child_id is None or str(child_id)==self.u.public_id); return self.u.id
        self.parent()
        children=await self.children()
        if child_id is None:
            selected=getattr(self.u,'selected_child',None)
            child_id=selected if any(x['id']==selected for x in children) else None
            if child_id is None:
                require(len(children)==1,'Выберите школьника из списка детей.','clarification_required'); child_id=children[0]['id']
        require(str(child_id) in [x['id'] for x in children]); cid=await self.s.scalar(select(User.id).where(User.public_id==child_id,User.family_id==self.f.id,User.role=='child')); require(cid is not None); return cid
    async def parents(self):
        self.child()
        return (await self.s.scalars(select(ParentChildLink.parent_id).join(User,User.id==ParentChildLink.parent_id).where(ParentChildLink.child_id==self.u.id,User.family_id==self.f.id,User.role=='parent'))).all()
    async def parent_profiles(self):
        self.child()
        rows=(await self.s.execute(select(User,ParentChildLink).join(ParentChildLink,ParentChildLink.parent_id==User.id)
              .where(ParentChildLink.child_id==self.u.id,User.family_id==self.f.id,User.role=='parent'))).all()
        rows=sorted(rows,key=lambda pair:((pair[1].parent_alias or pair[0].name).casefold(),pair[0].public_id))
        counts=Counter((link.parent_alias or user.name).casefold() for user,link in rows); seen=Counter()
        result=[]
        for user,link in rows:
            label=link.parent_alias or user.name; key=label.casefold(); seen[key]+=1
            if counts[key]>1: label=f'{label} ({seen[key]})'
            result.append({'id':user.public_id,'label':label,'name':user.name,'alias':link.parent_alias})
        return result
    async def family_members(self):
        profile={'label':self.u.name,'role':self.u.role}
        if self.u.role=='child':
            profile['grade']=self.u.grade
            parents=[{'label':x['label'],'role':'parent'} for x in await self.parent_profiles()]
            return {'you':profile,'members':parents,'scope':'linked_parents'}
        children=[{'label':x['label'],'role':'child','grade':x['grade']} for x in await self.children()]
        parents=(await self.s.scalars(select(User.name).where(
            User.family_id==self.f.id,User.role=='parent',User.id!=self.u.id,
        ).order_by(User.name,User.id))).all()
        return {'you':profile,'members':[{'label':name,'role':'parent'} for name in parents]+children,'scope':'family'}
    async def rename_self(self,name):
        name=child_name(name)
        actor=await self.lock_own_profile()
        actor.name=name
        return name
    async def lock_own_profile(self):
        actor=await self.s.get(User,self.u.id,with_for_update=True)
        require(actor and actor.family_id==self.f.id and actor.role==self.u.role)
        return actor
    async def save_profile_note(self,note):
        if note is not None:
            note=' '.join(note.split())
            require(1<=len(note)<=160 and note.isprintable() and redact_text(note)==note,
                    'Подойдёт короткая заметка без контактов, адресов и ссылок. Например, «люблю рисовать».')
        actor=await self.lock_own_profile()
        actor.profile_note=note
    async def set_parent_alias(self,parent_id,alias):
        self.child()
        row=(await self.s.execute(select(User,ParentChildLink).join(ParentChildLink,ParentChildLink.parent_id==User.id)
             .where(ParentChildLink.child_id==self.u.id,User.family_id==self.f.id,User.role=='parent',User.public_id==parent_id)
             .with_for_update())).one_or_none()
        require(row,'Родитель не найден среди ваших связанных родителей.','not_found')
        parent,link=row
        link.parent_alias=child_name(alias) if alias is not None else None
        return {'label':link.parent_alias or parent.name,'name':parent.name}
    async def parent_actor(self,parent_id):
        self.child()
        uid=await self.s.scalar(select(User.id).join(ParentChildLink,ParentChildLink.parent_id==User.id).where(ParentChildLink.child_id==self.u.id,User.family_id==self.f.id,User.role=='parent',User.public_id==parent_id))
        require(uid is not None,'Родитель не найден среди ваших связанных родителей.','not_found')
        return uid
    async def creator_labels(self,ids):
        ids={i for i in ids if i is not None}
        if not ids: return {}
        users=(await self.s.scalars(select(User).where(User.family_id==self.f.id,User.id.in_(ids)))).all()
        labels={u.id:u.name for u in users if self.u.role!='child' or u.role!='parent'}
        if self.u.role=='child':
            by_public={u.public_id:u.id for u in users}
            # Keep the same disambiguated labels as the family screen.
            labels.update({by_public[x['id']]:x['label'] for x in await self.parent_profiles() if x['id'] in by_public})
        return labels
    async def diary_provider(self,child_id=None,provider_factory=None):
        from app.integrations.diary import PostgresDiaryProvider
        cid=await self.target(child_id)
        child=await self.s.get(User,cid)
        require(child and child.family_id==self.f.id and child.role=='child')
        return (provider_factory or PostgresDiaryProvider)(self.s,cid,self.f.timezone,self.f.is_demo,child.grade)
    async def diary_target(self,entry_id):
        self.parent()
        entry=await self.s.get(DiaryEntry,entry_id,with_for_update=True)
        require(entry,'Запись дневника не найдена.','not_found')
        await self.linked_child(entry.child_id)
        return entry
    async def write_diary(self,kind,day,subject,child_id=None,clock=None,end_clock=None,content=None,entry_id=None):
        self.parent(); cid=await self.target(child_id)
        require(kind in ('lesson','homework') and subject.strip() and len(subject)<=100)
        if kind=='lesson':
            require(clock and end_clock and len(clock)==len(end_clock)==5 and time.fromisoformat(clock)<time.fromisoformat(end_clock),'Укажите начало и конец урока.')
            content=None
        else:
            require(content and content.strip() and len(content)<=2000,'Укажите домашнее задание.')
            clock=end_clock=None
        entry=await self.diary_target(entry_id) if entry_id is not None else DiaryEntry(child_id=cid)
        require(entry.child_id==cid and (entry_id is None or entry.kind==kind))
        entry.kind=kind; entry.day=date.fromisoformat(day); entry.subject=subject.strip()
        entry.clock=clock; entry.end_clock=end_clock; entry.content=content
        self.s.add(entry); await self.s.flush()
        return {'id':entry.id,'kind':kind,'subject':entry.subject,'day':day}
    async def save_lesson(self,day,subject,clock,end_clock,child_id=None,entry_id=None):
        return await self.write_diary('lesson',day,subject,child_id,clock,end_clock,entry_id=entry_id)
    async def save_homework(self,day,subject,content,child_id=None,entry_id=None):
        return await self.write_diary('homework',day,subject,child_id,content=content,entry_id=entry_id)
    async def diary_transfer_snapshot(self,entry_id,child_id):
        self.parent(); target=await self.target(child_id)
        entry=await self.diary_target(entry_id)
        require(target!=entry.child_id,'Запись уже у этого школьника.','conflict')
        require(entry.kind in ('lesson','homework') and entry.day>self.today,
                'Перенести можно только будущую запись дневника. Историю и результаты обучения не переносим.','conflict')
        duplicate=await self.s.scalar(select(DiaryEntry.id).where(DiaryEntry.child_id==target,
            DiaryEntry.day==entry.day,DiaryEntry.kind==entry.kind,DiaryEntry.subject==entry.subject,
            DiaryEntry.clock==entry.clock,DiaryEntry.end_clock==entry.end_clock,DiaryEntry.content==entry.content).limit(1))
        require(duplicate is None,'У другого школьника уже есть такая запись.','conflict')
        source=await self.s.get(User,entry.child_id); dest=await self.s.get(User,target)
        snapshot=[entry.id,entry.child_id,target,str(entry.day),entry.kind,entry.subject,entry.clock,entry.end_clock,entry.content,source.name,dest.name]
        return entry,target,source.name,dest.name,snapshot
    async def reassign_diary(self,entry_id,child_id):
        entry,target,source,dest,_=await self.diary_transfer_snapshot(entry_id,child_id)
        entry.child_id=target; await self.s.flush()
        return {'id':entry.id,'description':entry.subject,'from_child':source,'to_child':dest,'day':str(entry.day)}

    async def delete_diary(self,entry_id):
        entry=await self.diary_target(entry_id); await self.s.delete(entry); await self.s.flush()
        return {'id':entry_id,'action':'delete'}
    async def diary_schedule(self,day,days=1,child_id=None,provider_factory=None):
        require(1<=days<=7)
        provider=await self.diary_provider(child_id,provider_factory); start=date.fromisoformat(day)
        rows=[]
        for i in range(days): rows.extend(await provider.schedule(start+timedelta(days=i)))
        return rows
    async def diary(self,day,subject=None,child_id=None,days=1,provider_factory=None):
        require(1<=days<=7)
        provider=await self.diary_provider(child_id,provider_factory); start=date.fromisoformat(day)
        rows=[]
        for i in range(days): rows.extend(await provider.homework(start+timedelta(days=i),subject))
        return rows
    async def tasks(self,child_id=None,parent_id=None):
        cid=await self.target(child_id)
        authors_filter=[] if parent_id is None else [Task.creator_id==await self.parent_actor(parent_id)]
        tasks=(await self.s.scalars(select(Task).where(Task.family_id==self.f.id,Task.child_id==cid,Task.active.is_(True),*authors_filter).order_by(Task.id).with_for_update())).all()
        for t in tasks: await recover_task(self.s,t,self.f,self.today,self.recovery_days)
        rows=(await self.s.execute(select(TaskOccurrence,Task).join(Task).where(Task.family_id==self.f.id,Task.child_id==cid,Task.active.is_(True),*authors_filter,TaskOccurrence.status=='active',TaskOccurrence.day<=self.today,or_(Task.recurrence=='once',TaskOccurrence.day==self.today,TaskOccurrence.attempt>0)).order_by(TaskOccurrence.due_at))).all()
        authors=await self.creator_labels(t.creator_id for _,t in rows)
        return [{'id':o.id,'description':t.description,'task_id':t.id,'attempt':o.attempt,'status':o.status,'due':o.due_at.astimezone(ZoneInfo(self.f.timezone)).isoformat(),'author':authors.get(t.creator_id,'Родитель')} for o,t in rows]
    async def create_task(self,description,day,clock,child_id=None,recurrence='once',weekdays=None,reminder=0):
        self.parent(); cid=await self.target(child_id); start=date.fromisoformat(day); require(len(clock)==5,'Время HH:MM.'); time.fromisoformat(clock)
        require(start>=self.today,'Дата не может быть в прошлом.'); require(recurrence in ('once','daily','weekly','weekdays')); require(0<=reminder<=10080)
        require(recurrence!='weekdays' or (weekdays and all(0<=d<=6 for d in weekdays)),'Нужны дни недели 0–6.')
        t=Task(family_id=self.f.id,creator_id=self.u.id,child_id=cid,description=description[:400],start_date=start,recurrence=recurrence,weekdays=weekdays or [],local_time=clock[:5],reminder_minutes=reminder)
        self.s.add(t); await self.s.flush()
        scheduled=await materialize(self.s,t,self.f,start)
        child=await self.s.get(User,cid)
        return {'task_id':t.id,'description':t.description,'child':child.name if child else None,
                'day':day,'clock':clock,'recurrence':recurrence,'reminder_minutes':reminder,
                'reminder_at':scheduled.isoformat() if scheduled else None}
    async def latest_task_reminder(self):
        self.parent()
        task=await self.s.scalar(select(Task).join(ParentChildLink, ParentChildLink.child_id==Task.child_id).where(
            Task.family_id==self.f.id, Task.creator_id==self.u.id, ParentChildLink.parent_id==self.u.id,
        ).order_by(Task.id.desc()).limit(1))
        if not task:
            return 'У вас пока нет поручения, по которому я могу проверить напоминание.'
        notice=await self.s.scalar(select(Notification).join(TaskOccurrence,
            Notification.dedupe_key==func.concat('task:',TaskOccurrence.id),
        ).where(TaskOccurrence.task_id==task.id, Notification.recipient_id==task.child_id,
                Notification.kind=='task_reminder').order_by(TaskOccurrence.day.desc()).limit(1))
        subject=f'По поручению «{task.description}»'
        if not notice:
            return f'{subject} нет записи об отправке или запланированном напоминании.'
        if notice.status=='sent':
            return f'{subject} напоминание отправлено в Telegram.'
        if notice.status=='pending':
            if notice.due_at<=now():
                return f'{subject} напоминание в очереди на отправку.'
            scheduled=notice.due_at.astimezone(ZoneInfo(self.f.timezone))
            return f'{subject} напоминание запланировано на {scheduled:%d.%m в %H:%M}.'
        if notice.status=='failed':
            return f'{subject} доставить напоминание не удалось.'
        return f'{subject} напоминание отменено.'
    async def linked_child(self,uid):
        child=await self.s.get(User,uid)
        require(child and child.role=='child' and child.family_id==self.f.id)
        return await self.target(child.public_id)
    async def occurrence(self,oid):
        task_id=await self.s.scalar(select(TaskOccurrence.task_id).join(Task).where(TaskOccurrence.id==oid,Task.family_id==self.f.id))
        require(task_id is not None,'Задание не найдено.','not_found')
        t=await self.s.get(Task,task_id,with_for_update=True); require(t and t.family_id==self.f.id)
        await self.linked_child(t.child_id)
        o=await self.s.get(TaskOccurrence,oid,with_for_update=True,populate_existing=True)
        require(o and o.task_id==t.id,'Задание не найдено.','not_found'); return o,t
    async def done(self,oid,attempt=None):
        self.child(); o,t=await self.occurrence(oid); require(attempt is None or o.attempt==attempt,'Кнопка устарела. /tasks'); require(t.active and o.day<=self.today,'Задание недоступно.')
        if o.status=='done' or o.status=='confirmed': return {'id':oid,'status':o.status,'description':t.description}
        require(o.status=='active' and (t.recurrence=='once' or o.day==self.today or o.attempt>0),'Срок регулярного поручения прошел.'); o.status='done'; o.completed_at=now()
        await cancel_pending(self.s,f'task:{oid}')
        for pid in await self.parents(): await enqueue(self.s,pid,f'🛰️ Выполнено: {t.description} — {self.u.name}. {o.completed_at.astimezone(ZoneInfo(self.f.timezone)):%H:%M}.',key=f'done:{oid}:{pid}'+(f':{o.attempt}' if o.attempt else ''),kind='task_done' if t.recurrence=='once' else 'recurring_done',child_id=t.child_id)
        return {'id':oid,'status':o.status,'description':t.description}
    async def confirm(self,oid,comment='',attempt=None):
        self.parent(); o,t=await self.occurrence(oid); require(attempt is None or o.attempt==attempt,'Кнопка устарела. /tasks'); require(o.status in ('done','confirmed'),'Школьник еще не отметил выполнение.')
        if o.status=='confirmed': return {'id':oid,'status':o.status,'description':t.description}
        o.status='confirmed'; o.confirmed_at=now(); o.comment=comment[:500]
        await enqueue(self.s,t.child_id,f'✅ Родитель подтвердил: {t.description}. {o.comment}',key=f'confirm:{oid}',kind='task_confirmed',child_id=t.child_id)
        return {'id':oid,'status':o.status,'description':t.description}
    async def review_tasks(self,child_id=None):
        self.parent(); cid=await self.target(child_id)
        rows=(await self.s.execute(select(TaskOccurrence,Task).join(Task).where(Task.family_id==self.f.id,
            Task.child_id==cid,TaskOccurrence.status=='done').order_by(TaskOccurrence.completed_at.desc()))).all()
        return [{'id':o.id,'description':t.description,'attempt':o.attempt,'status':o.status,
                 'due':o.due_at.astimezone(ZoneInfo(self.f.timezone)).isoformat()} for o,t in rows]
    async def reject_task(self,oid,attempt,comment):
        self.parent(); o,t=await self.occurrence(oid)
        require(t.active and o.status=='done' and o.attempt==attempt,'Поручение уже изменилось. /tasks')
        require(1<=len(comment.strip())<=500,'Причина: от 1 до 500 символов.')
        self.s.add(TaskComment(occurrence_id=oid,parent_id=self.u.id,
            text=f'Возврат на доработку (попытка {attempt+1}, выполнено {o.completed_at}): {comment.strip()}'))
        await cancel_pending(self.s,f'done:{oid}:',prefix=True)
        o.status='active'; o.attempt+=1; o.completed_at=None; o.confirmed_at=None; o.comment=None
        await enqueue(self.s,t.child_id,f'Поручение возвращено на доработку: {t.description}\n{comment.strip()}',
                      key=f'rework:{oid}:{o.attempt}',kind='task_comment',child_id=t.child_id)
        return {'id':oid,'status':'active','description':t.description}
    async def comment_task(self,oid,comment,*,source_message_id=None):
        self.parent(); o,t=await self.occurrence(oid)
        require(isinstance(comment,str) and 1<=len(comment.strip())<=500,'Комментарий: от 1 до 500 символов.')
        if source_message_id is not None:
            existing=await self.s.scalar(select(TaskComment).where(TaskComment.parent_id==self.u.id,
                TaskComment.source_message_id==source_message_id))
            if existing:
                require(existing.occurrence_id==oid and existing.text==comment.strip(),'Повтор команды отличается от исходной.','conflict')
                return {'id':oid,'status':'commented','description':t.description}
        row=TaskComment(occurrence_id=o.id,parent_id=self.u.id,text=comment.strip(),source_message_id=source_message_id)
        self.s.add(row); await self.s.flush()
        await enqueue(self.s,t.child_id,f'💬 Комментарий к поручению «{t.description}»\n{row.text}',
                      key=f'task-comment:{oid}:{row.id}',kind='task_comment',child_id=t.child_id)
        return {'id':oid,'status':'commented','description':t.description}
    async def skip(self,oid):
        self.parent(); o,t=await self.occurrence(oid); require(o.status=='active'); o.status='skipped'; await cancel_pending(self.s,f'task:{oid}')
        return {'id':oid,'status':o.status,'description':t.description}
    async def transferable_tasks(self):
        """List all active family tasks, including future ones; no materialization on read."""
        self.parent()
        children=await self.children()
        ids={await self.target(c['id']):c['label'] for c in children}
        rows=(await self.s.scalars(select(Task).where(Task.family_id==self.f.id,
            Task.child_id.in_(ids),Task.active.is_(True)).order_by(Task.id).limit(100))).all()
        return [{'task_id':t.id,'description':t.description,'child':ids[t.child_id],
                 'day':t.start_date.isoformat(),'clock':t.local_time,'recurrence':t.recurrence} for t in rows]

    async def transfer_snapshot(self,task_id,child_id):
        self.parent()
        target=await self.target(child_id)
        t=await self.s.get(Task,task_id,with_for_update=True,populate_existing=True)
        require(t and t.family_id==self.f.id and t.active,'Поручение недоступно.','not_found')
        await self.linked_child(t.child_id)
        require(t.child_id!=target,'Поручение уже назначено этому школьнику.','conflict')
        rows=(await self.s.scalars(select(TaskOccurrence).where(TaskOccurrence.task_id==t.id)
              .order_by(TaskOccurrence.id).with_for_update())).all()
        # Do not transfer a pending review or an in-progress rework. Parents may
        # finish reviewing it first; historical completed rows stay on the old task.
        require(not any(o.status=='done' or o.status=='active' and o.attempt for o in rows),
                'Сначала завершите проверку или доработку поручения.','conflict')
        active=[o for o in rows if o.status=='active']
        require(t.recurrence in ('once','daily','weekly','weekdays') and (t.recurrence!='weekdays' or t.weekdays and all(0<=d<=6 for d in t.weekdays)), 'Некорректное правило повторения.','conflict')
        if t.recurrence=='once':
            require(not rows or len(rows)==1 and rows[0].status=='active',
                    'Выполненное или закрытое поручение переносить нельзя.','conflict')
            require(t.start_date>=self.today,'Просроченное поручение нельзя переназначить без нового срока.','conflict')
        else:
            require(not any(o.day<self.today for o in active),
                    'Сначала обработайте просроченные экземпляры.','conflict')
        # A future skipped occurrence must not be silently recreated for the new child.
        require(not any(o.day>self.today and o.status!='active' for o in rows),
                'В серии есть измененные будущие экземпляры. Создайте новое поручение явно.','conflict')
        # Start on the next original matching day; never restart the weekly cadence.
        start=max(t.start_date,self.today)
        occupied={o.day for o in rows if o.status!='active'}
        while not matches(t,start) or start in occupied:
            require(t.recurrence!='once','Поручение уже закрыто.','conflict')
            start+=timedelta(days=1)
        if datetime.combine(start,time.fromisoformat(t.local_time),ZoneInfo(self.f.timezone))<=now():
            require(t.recurrence!='once','Срок поручения прошел. Укажите новый срок отдельным запросом.','conflict')
            start+=timedelta(days=1)
            while not matches(t,start) or start in occupied: start+=timedelta(days=1)
        # Don't cancel today's overdue active instance by transferring it to a future day.
        require(not any(o.day<start for o in active),'Сначала закройте текущий экземпляр поручения.','conflict')
        source=await self.s.get(User,t.child_id); dest=await self.s.get(User,target)
        snapshot=[t.id,t.child_id,target,t.description,t.start_date.isoformat(),t.recurrence,t.weekdays,
                  t.local_time,t.reminder_minutes,start.isoformat(),source.name,dest.name,
                  [[o.id,o.day.isoformat(),o.status,o.attempt,o.due_at.isoformat()] for o in rows]]
        return t,active,target,start,source.name,dest.name,snapshot

    async def reassign_task(self,task_id,child_id):
        t,active,target,start,source,dest,_=await self.transfer_snapshot(task_id,child_id)
        # Clone instead of mutating Task.child_id: reports, comments and completed
        # occurrences remain attributable to the original child.
        new=Task(family_id=t.family_id,creator_id=self.u.id,child_id=target,
                 description=t.description,start_date=start,recurrence=t.recurrence,
                 weekdays=list(t.weekdays),local_time=t.local_time,reminder_minutes=t.reminder_minutes)
        self.s.add(new); t.active=False
        for o in active:
            o.status='cancelled'
            await cancel_pending(self.s,f'task:{o.id}')
        await self.s.flush()
        # Materialize the first occurrence and normal future horizon, on the new ID.
        await materialize(self.s,new,self.f,start)
        await recover_task(self.s,new,self.f,self.today,self.recovery_days)
        await enqueue(self.s,t.child_id,f'Поручение «{t.description}» переназначено родителем.',
                      key=f'task-transfer:{t.id}:from',kind='task_comment',child_id=t.child_id)
        await enqueue(self.s,target,f'Новое поручение: {t.description}, с {start:%d.%m.%Y} до {t.local_time}.',
                      key=f'task-transfer:{t.id}:to',kind='task_comment',child_id=target)
        return {'old_task_id':t.id,'task_id':new.id,'description':t.description,
                'from_child':source,'to_child':dest,'effective_from':start.isoformat(),
                'clock':t.local_time,'recurrence':t.recurrence,'reminder_minutes':t.reminder_minutes}

    async def cancel_task(self,task_id):
        self.parent(); t=await self.s.get(Task,task_id,with_for_update=True); require(t and t.family_id==self.f.id); await self.linked_child(t.child_id)
        if t.active: await recover_task(self.s,t,self.f,self.today,self.recovery_days)
        t.active=False
        from sqlalchemy import update
        ids=(await self.s.scalars(update(TaskOccurrence).where(TaskOccurrence.task_id==t.id,TaskOccurrence.status=='active').values(status='cancelled').returning(TaskOccurrence.id))).all()
        if ids:
            await self.s.execute(update(Notification).where(Notification.dedupe_key.in_([f'task:{oid}' for oid in ids]),Notification.status.in_(('pending','failed'))).values(status='cancelled',terminal_at=now()))
        return {'task_id':task_id,'active':False}
    async def change_recurrence(self,task_id,recurrence,weekdays=None):
        self.parent(); t=await self.s.get(Task,task_id,with_for_update=True); require(t and t.family_id==self.f.id); await self.linked_child(t.child_id)
        require(t.active and recurrence in ('daily','weekly','weekdays')); require(recurrence!='weekdays' or (weekdays and all(0<=d<=6 for d in weekdays)))
        require(t.recurrence!='once','Разовое поручение не является серией.')
        effective=max(self.today+timedelta(days=1),t.start_date)
        # Preserve today's occurrence and all finished/skipped history.
        await recover_task(self.s,t,self.f,self.today,self.recovery_days)
        t.recurrence=recurrence; t.weekdays=weekdays or []; t.start_date=effective
        rows=(await self.s.scalars(select(TaskOccurrence).where(TaskOccurrence.task_id==t.id,TaskOccurrence.day>self.today,TaskOccurrence.status=='active'))).all()
        for o in rows:
            if not matches(t,o.day):
                await cancel_pending(self.s,f'task:{o.id}')
                await self.s.delete(o)
        await self.s.flush(); await materialize(self.s,t,self.f,effective)
        return {'task_id':task_id,'recurrence':recurrence,'effective_from':str(effective)}
    async def shopping(self,parent_id=None):
        query=select(ShoppingItem).where(ShoppingItem.family_id==self.f.id)
        if parent_id is not None: query=query.where(ShoppingItem.creator_id==await self.parent_actor(parent_id))
        rows=(await self.s.scalars(query.order_by(ShoppingItem.id))).all()
        authors=await self.creator_labels(x.creator_id for x in rows)
        return [{'id':x.id,'title':x.title,'purchased':x.purchased,'author':authors.get(x.creator_id)} for x in rows]
    @staticmethod
    def shopping_key(title): return ' '.join(title.split()).casefold().replace('ё','е')
    async def lock_shopping(self):
        # Serialize family shopping writes without locking family or user rows.
        from sqlalchemy import text
        await self.s.execute(text('SELECT pg_advisory_xact_lock(401, :fid)'),{'fid':self.f.id})
    async def shopping_duplicates(self,titles):
        await self.lock_shopping()
        keys={self.shopping_key(t) for t in titles}
        return [x for x in await self.shopping() if not x['purchased'] and self.shopping_key(x['title']) in keys]
    async def add_items(self,titles,*,allow_duplicates=False):
        require(1<=len(titles)<=20 and all(t.strip() and len(t)<=200 for t in titles),'Укажите до 20 непустых названий товаров.')
        # Repeated words inside one request are not separate products.
        titles=list({self.shopping_key(t):' '.join(t.split()) for t in titles}.values())
        duplicates=await self.shopping_duplicates(titles)
        require(not duplicates or allow_duplicates,'Такие товары уже есть: '+', '.join(x['title'] for x in duplicates)+'. Подтвердите повторное добавление.','conflict')
        rows=[ShoppingItem(family_id=self.f.id,title=t,creator_id=self.u.id) for t in titles]
        self.s.add_all(rows); await self.s.flush()
        return {'items':[{'id':x.id,'title':x.title} for x in rows]}
    async def add_item(self,title,*,allow_duplicates=False):
        return (await self.add_items([title],allow_duplicates=allow_duplicates))['items'][0]
    async def change_item(self,item_id,action):
        await self.lock_shopping()
        x=await self.s.get(ShoppingItem,item_id,with_for_update=True); require(x and x.family_id==self.f.id,'Позиция не найдена.','not_found'); require(action in ('buy','delete'))
        if action=='delete': await self.s.delete(x)
        elif not x.purchased:
            x.purchased=True
            if self.u.role=='child':
                for pid in await self.parents(): await enqueue(self.s,pid,f'🛒 Куплено: {x.title}',key=f'shop:{x.id}:{pid}',kind='shopping_done',child_id=self.u.id)
        return {'id':item_id,'action':action,'title':x.title}
    async def change_self_name(self, name):
        return {'name': await self.rename_self(name)}

    async def change_child_name(self, name, child_id=None):
        self.parent()
        child = await self.s.get(User, await self.target(child_id), with_for_update=True)
        child.name = child_name(name)
        return {'name': child.name}

    async def set_selected_child(self, child_id=None):
        await self.select_child(child_id)
        return {'selected_child': child_id}

    async def set_voice_reply(self, enabled):
        actor = await self.lock_own_profile()
        actor.voice_reply = enabled
        return {'enabled': enabled}

    async def cancel_pending_action(self):
        rows = (await self.s.scalars(select(DialogFlow).where(DialogFlow.user_id==self.u.id,
            DialogFlow.family_id==self.f.id, DialogFlow.active.is_(True), DialogFlow.event_change_id.is_(None))
            .with_for_update())).all()
        for row in rows:
            row.status='CANCELLED'; row.active=False; row.revision+=1; row.updated_at=now()
        return {'cancelled_count': len(rows)}

    async def shopping_batch(self, action, scope, item_ids=None):
        require(action in ('buy','unbuy','delete'))
        await self.lock_shopping()
        rows = await self.shopping_selection(scope, item_ids)
        changed = [r for r in rows if action == 'delete' or r['purchased'] != (action == 'buy')]
        if changed:
            ids = [r['id'] for r in changed]
            query = ShoppingItem.family_id == self.f.id, ShoppingItem.id.in_(ids)
            if action == 'delete':
                await self.s.execute(delete(ShoppingItem).where(*query))
            else:
                await self.s.execute(update(ShoppingItem).where(*query).values(purchased=action == 'buy'))
                if action == 'buy' and self.u.role == 'child':
                    for pid in await self.parents():
                        for row in changed:
                            await enqueue(self.s,pid,f"🛒 Куплено: {row['title']}",key=f"shop:{row['id']}:{pid}",kind='shopping_done',child_id=self.u.id)
        remaining = await self.shopping()
        return {'action': action, 'affected_count': len(changed), 'matched_count': len(rows),
                'items': [r['title'] for r in changed], 'remaining_count': len(remaining),
                'unpurchased_count': sum(not r['purchased'] for r in remaining)}

    async def shopping_selection(self, scope, item_ids=None):
        require(scope in ('all', 'purchased', 'unpurchased', 'ids'))
        rows = await self.shopping()
        if scope == 'ids':
            require(item_ids and len(set(item_ids)) == len(item_ids), 'Укажите уникальные позиции.')
            selected = [r for r in rows if r['id'] in item_ids]
            require(len(selected) == len(item_ids), 'Некоторые позиции недоступны.', 'not_found')
            return selected
        require(not item_ids, 'ID допустимы только для scope=ids.')
        return rows if scope == 'all' else [r for r in rows if r['purchased'] == (scope == 'purchased')]

    async def message_recipient(self, member_id):
        if self.u.role == 'parent':
            # target() checks the parent-child link and current family.
            uid = await self.target(member_id)
        else:
            uid = await self.parent_actor(member_id)
        recipient = await self.s.get(User, uid)
        require(recipient and recipient.family_id == self.f.id and recipient.id != self.u.id)
        return recipient

    async def send_family_message(self, member_id, message, send_at=None):
        recipient = await self.message_recipient(member_id)
        require(message.strip() and len(message) <= 1500, 'Укажите сообщение до 1500 символов.')
        due = local_dt(send_at,self.f.timezone) if send_at else now()
        require(not send_at or due > now(), 'Время отправки уже прошло.')
        # Transactional outbox: no Telegram API call inside an agent write transaction.
        row = Notification(due_at=due, recipient_id=recipient.id, text=f'🛰️ Сообщение от {self.u.name}:\n{message}',
                           kind='family_message', status='pending',
                           dedupe_key=f'family-message:{self.u.id}:{secrets.token_hex(16)}',
                           subject_child_id=recipient.id if recipient.role == 'child' else self.u.id)
        self.s.add(row)
        await self.s.flush()
        return {'notification_id': row.id, 'recipient': recipient.name, 'status': 'queued', 'message': message, 'due_at': due.astimezone(ZoneInfo(self.f.timezone)).isoformat()}

    async def family_message_status(self, notification_id):
        row = await self.s.get(Notification, notification_id)
        require(row and row.kind == 'family_message' and row.dedupe_key and
                row.dedupe_key.startswith(f'family-message:{self.u.id}:'), 'Сообщение не найдено.', 'not_found')
        recipient = await self.s.get(User, row.recipient_id)
        require(recipient and (await self.message_recipient(recipient.public_id)).id == recipient.id)
        return {'notification_id': row.id, 'recipient': recipient.name, 'status': row.status,
                'sent_at': row.sent_at.isoformat() if row.sent_at else None}

    async def events(self,day,days=1,calendar='both',child_id=None):
        require(1<=days<=7 and calendar in ('both','school','family')); start=local_dt(day+'T00:00',self.f.timezone); end=local_dt((date.fromisoformat(day)+timedelta(days=days)).isoformat()+'T00:00',self.f.timezone)
        cond=[]; labels={}
        if calendar in ('both','family'): cond.append(and_(Event.calendar=='family',Event.child_id.is_(None)))
        if calendar in ('both','school'):
            child_id=child_id or await self.selected_child()
            if self.u.role=='parent':
                if child_id is not None: await self.target(child_id)
                labels={await self.target(x['id']):x['label'] for x in await self.children() if child_id is None or x['id']==child_id}
                ids=list(labels)
            else: ids=[await self.target(child_id)]
            cond.append(and_(Event.calendar=='school',Event.child_id.in_(ids)))
        rows=(await self.s.scalars(select(Event).where(Event.family_id==self.f.id,Event.cancelled.is_(False),Event.starts_at>=start,Event.starts_at<end,or_(*cond)).order_by(Event.starts_at))).all()
        authors=await self.creator_labels(e.creator_id for e in rows)
        return [{'id':e.id,'author':authors.get(e.creator_id),'title':e.title,'calendar':e.calendar,'time':e.starts_at.astimezone(ZoneInfo(self.f.timezone)).isoformat(),'reminder_minutes':e.reminder_minutes,'source':'Личный календарь' if e.calendar=='school' else 'Семейный календарь',**({'child':labels[e.child_id]} if e.child_id in labels else {})} for e in rows]
    async def create_event(self,title,starts_at,calendar='family',child_id=None,reminder_minutes=30):
        require(calendar in ('school','family') and 0<=reminder_minutes<=10080); dt=local_dt(starts_at,self.f.timezone); require(dt>now(),'Время уже прошло.')
        e=Event(family_id=self.f.id,creator_id=self.u.id,child_id=await self.target(child_id) if calendar=='school' else None,calendar=calendar,title=title[:200],starts_at=dt,reminder_minutes=reminder_minutes)
        self.s.add(e); await self.s.flush(); return {'id':e.id,'title':e.title,'time':dt.astimezone(ZoneInfo(self.f.timezone)).isoformat()}
    async def calendar_target(self,event_id):
        e=await self.s.get(Event,event_id,with_for_update=True); require(e and e.family_id==self.f.id and not e.cancelled,'Событие не найдено.','not_found')
        if e.calendar=='school':
            require(e.child_id is not None)
            child=await self.s.get(User,e.child_id); require(child and child.family_id==self.f.id and child.role=='child')
            await self.target(child.public_id)
        else: require(e.calendar=='family' and e.child_id is None)
        return e
    async def event_transfer_snapshot(self,event_id,child_id):
        self.parent(); target=await self.target(child_id)
        e=await self.calendar_target(event_id)
        require(e.calendar=='school' and e.child_id!=target and e.starts_at>now(),
                'Можно перенести только будущее личное событие другому школьнику.','conflict')
        require(e.creator_id==self.u.id,'Переназначить событие может только создавший его родитель.','forbidden')
        pending=await self.s.scalar(select(EventChange.id).where(EventChange.event_id==e.id,EventChange.status=='pending',EventChange.expires_at>now()).limit(1))
        require(pending is None,'Сначала завершите согласование события.','conflict')
        source=await self.s.get(User,e.child_id); dest=await self.s.get(User,target)
        return e,target,source.name,dest.name,[e.id,e.child_id,target,e.version,e.title,e.starts_at.isoformat(),e.reminder_minutes,source.name,dest.name]
    async def reassign_event(self,event_id,child_id):
        e,target,source,dest,_=await self.event_transfer_snapshot(event_id,child_id)
        old=e.child_id; e.child_id=target; e.version+=1
        await cancel_pending(self.s,f'event:{e.id}:',prefix=True)
        await enqueue(self.s,old,f'Событие «{e.title}» переназначено родителем.',key=f'event-transfer:{e.id}:{e.version}:from',kind='calendar_result',child_id=old)
        await enqueue(self.s,target,f'Новое личное событие: {e.title} ({e.starts_at.astimezone(ZoneInfo(self.f.timezone)):%d.%m %H:%M}).',key=f'event-transfer:{e.id}:{e.version}:to',kind='calendar_result',child_id=target)
        return {'id':e.id,'description':e.title,'from_child':source,'to_child':dest,'day':e.starts_at.astimezone(ZoneInfo(self.f.timezone)).strftime('%d.%m.%Y %H:%M')}

    async def pending_event_changes(self):
        rows=(await self.s.execute(select(EventChange,Event).join(Event).where(
            Event.family_id==self.f.id,EventChange.status=='pending',EventChange.expires_at>now(),
            Event.cancelled.is_(False),Event.starts_at>now(),EventChange.expected_version==Event.version,
            or_(Event.creator_id==self.u.id,EventChange.requester_id==self.u.id)))).all()
        allowed=[self.u.id] if self.u.role=='child' else [await self.target(x['id']) for x in await self.children()]
        result=[]
        for c,e in rows:
            if not ((e.calendar=='family' and e.child_id is None) or (e.calendar=='school' and e.child_id in allowed)): continue
            result.append({'id':c.id,'title':e.title,'action':c.action,'new_time':c.new_time.astimezone(ZoneInfo(self.f.timezone)).isoformat() if c.new_time else None,'expires_at':c.expires_at.isoformat()})
        return result
    async def event_reminder(self,event_id,reminder_minutes):
        e=await self.calendar_target(event_id)
        require(e.creator_id==self.u.id and e.starts_at>now(),'Настроить напоминание может создатель будущего события.')
        require(0<=reminder_minutes<=10080)
        if e.reminder_minutes!=reminder_minutes:
            e.reminder_minutes=reminder_minutes; e.version+=1
            await cancel_pending(self.s,f'event:{e.id}:',prefix=True)
        return {'id':e.id,'reminder_minutes':reminder_minutes}
    async def event_change(self,event_id,action,new_time=None,*,approval_hours=24):
        e=await self.calendar_target(event_id); require(action in ('move','cancel'))
        dt=local_dt(new_time,self.f.timezone) if action=='move' else None
        require(e.starts_at>now() and (dt is None or dt>now()),'Время уже прошло.','conflict')
        creator=await self.s.get(User,e.creator_id); require(creator and creator.family_id==self.f.id and creator.role in ('parent','child'))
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
                await enqueue(self.s,creator.id,f'📅 «{e.title}»\nБыло: {before}\nПредложено: {after}\n\nВыберите решение кнопкой.',key=f'event-change:{c.id}',kind='calendar_request',child_id=self.u.id if self.u.role=='child' else e.child_id)
            return {'pending_approval':c.id,'title':e.title,'expires_at':c.expires_at.isoformat()}
        if action=='cancel': e.cancelled=True
        else: e.starts_at=dt
        e.version+=1
        await cancel_pending(self.s,f'event:{e.id}:',prefix=True)
        return {'id':event_id,'action':action,'title':e.title,'time':dt.astimezone(ZoneInfo(self.f.timezone)).isoformat() if dt else None}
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
        if requester and e.calendar=='school':
            child=await self.s.get(User,e.child_id) if e.child_id else None
            linked=bool(child and child.role=='child' and child.family_id==self.f.id and await self.s.get(ParentChildLink,(self.u.id,e.child_id)))
            if requester.role=='child': linked=linked and requester.id==e.child_id
            elif requester.role=='parent': linked=linked and bool(await self.s.get(ParentChildLink,(requester.id,e.child_id)))
            else: linked=False
        if c.expires_at<=now(): status='expired'
        elif e.calendar not in ('school','family') or (e.calendar=='family' and e.child_id is not None) or c.action not in ('move','cancel') or not linked or not requester or requester.role not in ('child','parent') or requester.family_id!=self.f.id or e.cancelled or e.version!=c.expected_version or e.starts_at<=now() or (c.action=='move' and (not c.new_time or c.new_time<=now())): status='stale'
        elif not accept: status='rejected'
        else:
            if c.action=='cancel': e.cancelled=True
            else: e.starts_at=c.new_time
            e.version+=1; status='approved'
            await cancel_pending(self.s,f'event:{e.id}:',prefix=True)
        await finish_event_change(self.s,c,status)
        return {'id':change_id,'status':status}
    async def remind(self,title,when):
        due=local_dt(when,self.f.timezone); require(due>now(),'Время уже прошло.')
        local=due.astimezone(ZoneInfo(self.f.timezone))
        r=ReminderRule(user_id=self.u.id,title=title[:400],start_date=local.date(),local_time=local.strftime('%H:%M'),recurrence='once',weekdays=[],once_at=due)
        self.s.add(r); await self.s.flush()
        await enqueue(self.s,self.u.id,'⏰ '+r.title,due,f'rule:{r.id}:{r.start_date}:{r.version}',kind='personal_reminder',child_id=self.u.id if self.u.role=='child' else None)
        return {'id':r.id,'title':r.title,'scheduled':local.isoformat()}
    async def recurring_reminder(self,title,day,clock,recurrence='daily',weekdays=None):
        start=date.fromisoformat(day); require(len(clock)==5); time.fromisoformat(clock); require(start>=self.today)
        require(recurrence in ('daily','weekly','weekdays')); require(recurrence!='weekdays' or (weekdays and all(0<=d<=6 for d in weekdays)))
        r=ReminderRule(user_id=self.u.id,title=title[:400],start_date=start,local_time=clock,recurrence=recurrence,weekdays=weekdays or []); self.s.add(r); await self.s.flush()
        return {'id':r.id,'title':r.title,'recurrence':r.recurrence}
    async def morning_summary(self,day,clock):
        start=date.fromisoformat(day); require(start>=self.today,'Дата не может быть в прошлом.')
        require(len(clock)==5); time.fromisoformat(clock)
        if start==self.today and local_dt(day+'T'+clock,self.f.timezone)<=now(): start+=timedelta(days=1)
        r=ReminderRule(user_id=self.u.id,title='Утренняя сводка',start_date=start,local_time=clock,recurrence='daily',weekdays=[],morning_summary=True)
        self.s.add(r); await self.s.flush()
        return {'id':r.id,'title':r.title,'day':str(start),'time':clock,'recurrence':'daily'}
    async def reminders(self):
        rows=(await self.s.scalars(select(ReminderRule).where(ReminderRule.user_id==self.u.id,ReminderRule.active.is_(True)).order_by(ReminderRule.id))).all()
        return [{'id':r.id,'title':r.title,'time':r.local_time,'day':str(r.start_date),'recurrence':r.recurrence,'weekdays':r.weekdays,'version':r.version,**({'kind':'morning_summary'} if r.morning_summary else {})} for r in rows]
    async def reminder_target(self,rule_id):
        r=await self.s.get(ReminderRule,rule_id,with_for_update=True)
        require(r and r.user_id==self.u.id and r.active,'Напоминание не найдено.','not_found')
        return r
    async def edit_reminder(self,rule_id,title,day,clock,recurrence='once',weekdays=None):
        r=await self.reminder_target(rule_id)
        start=date.fromisoformat(day); require(len(clock)==5,'Время HH:MM.'); due=local_dt(day+'T'+clock,self.f.timezone)
        require(start>=self.today and (recurrence!='once' or due>now()),'Время уже прошло.')
        require(recurrence in ('once','daily','weekly','weekdays') and (recurrence!='weekdays' or (weekdays and all(0<=d<=6 for d in weekdays))))
        require(not r.morning_summary or recurrence!='once','Утренняя сводка должна повторяться.')
        await cancel_pending(self.s,f'rule:{r.id}:',prefix=True)
        r.title=title[:400]; r.start_date=start; r.local_time=clock; r.recurrence=recurrence; r.weekdays=weekdays or []; r.version+=1
        r.once_at=due if recurrence=='once' else None
        if r.once_at: await enqueue(self.s,self.u.id,'⏰ '+r.title,due,f'rule:{r.id}:{r.start_date}:{r.version}',kind='personal_reminder',child_id=self.u.id if self.u.role=='child' else None)
        return {'id':r.id,'title':r.title,'recurrence':r.recurrence}
    async def cancel_reminder(self,rule_id,version=None):
        r=await self.reminder_target(rule_id); require(version is None or r.version==version,'Напоминание изменилось. /reminders'); r.active=False
        await cancel_pending(self.s,f'rule:{r.id}:',prefix=True)
        return {'id':rule_id,'active':False}
    async def city(self,city):
        self.parent(); require(valid_city(city),'Укажите только название города, без адреса и координат.'); self.f.city=city.strip(); return {'city':self.f.city}
    async def reports(self,child_id=None,start=None,end=None,period='week'):
        self.parent(); cid=await self.target(child_id)
        from app.domain.reporting import build_report
        return await build_report(self,cid,start,end,period)
    async def notifications(self,status=None,page=1):
        from app.domain.reporting import notification_row
        require(status is None or status in ('pending','sent','failed','cancelled'),'Неизвестный статус уведомления.')
        require(1<=page<=1000,'Номер страницы от 1 до 1000.')
        query=select(Notification).where(Notification.recipient_id==self.u.id)
        if status: query=query.where(Notification.status==status)
        rows=(await self.s.scalars(query.order_by(Notification.created_at.desc(),Notification.id.desc()).offset((page-1)*30).limit(30))).all()
        return [notification_row(n,ZoneInfo(self.f.timezone)) for n in rows]
    async def retry_notification(self,notification_id):
        n=await self.s.scalar(select(Notification).where(Notification.id==notification_id,
            Notification.recipient_id==self.u.id).with_for_update())
        require(n,'Уведомление не найдено.','not_found')
        require(n.status=='failed','Повтор доступен только для недоставленного уведомления.','conflict')
        n.status='pending'; n.terminal_at=None; n.retry_base=n.attempts; n.due_at=now()
        return 'Уведомление поставлено в очередь. Актуальность будет проверена перед отправкой.'
