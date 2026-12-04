from datetime import datetime,timedelta,time,timezone,date
from zoneinfo import ZoneInfo
from sqlalchemy import select, delete, or_
from app.domain.models import Family,Task,TaskOccurrence,Event,EventChange,Notification,User,ReminderRule,ParentChildLink,now
from app.domain.services import recover_task,enqueue,matches,finish_event_change
from app import observability as obs
from app.domain.reporting import notification_text


async def event_visible(s,e,uid):
    u=await s.get(User,uid)
    if not u or u.family_id!=e.family_id or u.role not in ('parent','child'): return False
    if e.calendar=='family': return e.child_id is None
    if e.calendar!='school' or e.child_id is None: return False
    if u.role=='child': return u.id==e.child_id
    return bool(await s.get(ParentChildLink,(u.id,e.child_id)))


async def schedule_pending(s,recovery_days):
    # Lock domain rows before generating reminders; delivery revalidates the same rows.
    rows=(await s.execute(select(Task,Family).join(Family,Family.id==Task.family_id)
        .where(Task.active.is_(True)).order_by(Task.id).with_for_update(of=Task,skip_locked=True))).all()
    for task,f in rows:
        today=datetime.now(ZoneInfo(f.timezone)).date()
        await recover_task(s,task,f,today,recovery_days)
    rules=(await s.execute(select(ReminderRule,Family).join(User,User.id==ReminderRule.user_id)
        .join(Family,Family.id==User.family_id).where(ReminderRule.active.is_(True))
        .order_by(ReminderRule.id).with_for_update(of=ReminderRule,skip_locked=True))).all()
    for rule,f in rules:
        today=datetime.now(ZoneInfo(f.timezone)).date()
        if rule.recurrence=='once':
            # One-off alarms are inserted transactionally. Once a failed record ages
            # out of retention, retire the rule rather than leave an orphan alarm.
            if rule.once_at and rule.once_at<=now():
                key=f'rule:{rule.id}:{rule.start_date}'
                filters=[Notification.dedupe_key==f'{key}:{rule.version}']
                if rule.version==1: filters.append(Notification.dedupe_key==key)
                if not await s.scalar(select(Notification.id).where(or_(*filters)).limit(1)):
                    rule.active=False
            continue
        if matches(rule,today):
            due=datetime.combine(today,time.fromisoformat(rule.local_time),ZoneInfo(f.timezone)).astimezone(timezone.utc)
            # Preserve deduplication for legacy rules when upgrading.
            old=await s.scalar(select(Notification.id).where(Notification.dedupe_key==f'rule:{rule.id}:{today}')) if rule.version==1 else None
            if not old:
                user=await s.get(User,rule.user_id)
                await enqueue(s,rule.user_id,'⏰ '+rule.title,due,key=f'rule:{rule.id}:{today}:{rule.version}',kind='personal_reminder',child_id=user.id if user and user.role=='child' else None)
    events=(await s.scalars(select(Event).where(Event.cancelled.is_(False),Event.reminder_minutes>0,
        Event.starts_at>now(),Event.starts_at<=now()+timedelta(days=7)).order_by(Event.id)
        .with_for_update(skip_locked=True))).all()
    for e in events:
        due=e.starts_at-timedelta(minutes=e.reminder_minutes)
        if due>now(): continue
        users=(await s.scalars(select(User.id).where(User.family_id==e.family_id))).all()
        for uid in users:
            if not await event_visible(s,e,uid): continue
            prefix=f'event:{e.id}:{int(e.starts_at.timestamp())}:{uid}'
            # A previously delivered reminder for the same start time must not be sent again.
            old=await s.scalar(select(Notification.id).where(Notification.dedupe_key==prefix)) if e.version==1 else None
            sent=await s.scalar(select(Notification.id).where(or_(Notification.dedupe_key==prefix,Notification.dedupe_key.startswith(prefix+':')),Notification.sent_at.is_not(None)).limit(1))
            if not old and not sent:
                user=await s.get(User,uid)
                await enqueue(s,uid,f'📅 Скоро: {e.title}',key=f'{prefix}:{e.version}',kind='calendar_reminder',child_id=e.child_id or (uid if user and user.role=='child' else None))


async def valid_notification(s,n):
    """Called under the domain lock before the notification lock. Return validity and optional rule."""
    if n.subject_child_id is not None:
        child=await s.get(User,n.subject_child_id); recipient=await s.get(User,n.recipient_id)
        if not child or child.role!='child' or not recipient or recipient.family_id!=child.family_id:
            return False,None
        if recipient.id!=child.id and (recipient.role!='parent' or not await s.get(ParentChildLink,(recipient.id,child.id))):
            return False,None
    parts=(n.dedupe_key or '').split(':'); kind=parts[0]
    if kind=='family-message':
        sender=await s.get(User,int(parts[1])); recipient=await s.get(User,n.recipient_id)
        if not sender or not recipient or sender.family_id!=recipient.family_id or sender.role==recipient.role:
            return False,None
        parent,child=(sender,recipient) if sender.role=='parent' else (recipient,sender)
        return bool(await s.get(ParentChildLink,(parent.id,child.id))),None
    if kind=='task':
        first=await s.get(TaskOccurrence,int(parts[1]))
        task=await s.get(Task,first.task_id,with_for_update=True,populate_existing=True) if first else None
        o=await s.get(TaskOccurrence,int(parts[1]),with_for_update=True,populate_existing=True) if task else None
        return bool(o and task.active and task.child_id==n.recipient_id and o.status=='active' and o.due_at>now()),None
    if kind=='done':
        first=await s.get(TaskOccurrence,int(parts[1]))
        task=await s.get(Task,first.task_id,with_for_update=True,populate_existing=True) if first else None
        o=await s.get(TaskOccurrence,int(parts[1]),with_for_update=True,populate_existing=True) if task else None
        attempt=int(parts[3]) if len(parts)==4 else 0
        return bool(o and o.status in ('done','confirmed') and o.attempt==attempt),None
    if kind=='rule':
        rule=await s.get(ReminderRule,int(parts[1]),with_for_update=True,populate_existing=True)
        if not rule or not rule.active or rule.user_id!=n.recipient_id or rule.version!=(int(parts[3]) if len(parts)==4 else 1): return False,None
        if rule.recurrence=='once': return bool(rule.once_at),rule
        u=await s.get(User,rule.user_id); f=await s.get(Family,u.family_id) if u else None
        day=date.fromisoformat(parts[2])
        return bool(f and day==datetime.now(ZoneInfo(f.timezone)).date() and matches(rule,day)),rule
    if kind=='event':
        e=await s.get(Event,int(parts[1]),with_for_update=True,populate_existing=True)
        return bool(e and not e.cancelled and e.reminder_minutes>0 and e.starts_at>now() and
            int(e.starts_at.timestamp())==int(parts[2]) and n.recipient_id==int(parts[3]) and
            (e.version==(int(parts[4]) if len(parts)==5 else 1)) and e.starts_at-timedelta(minutes=e.reminder_minutes)<=now() and
            await event_visible(s,e,n.recipient_id)),None
    if kind=='event-change':
        first=await s.get(EventChange,int(parts[1]))
        e=await s.get(Event,first.event_id,with_for_update=True,populate_existing=True) if first else None
        c=await s.get(EventChange,int(parts[1]),with_for_update=True,populate_existing=True) if e else None
        if not c or c.status!='pending': return False,None
        if c.expires_at<=now():
            await finish_event_change(s,c,'expired'); return False,None
        if e.cancelled or e.version!=c.expected_version or e.starts_at<=now() or e.creator_id!=n.recipient_id:
            await finish_event_change(s,c,'stale'); return False,None
        return bool(await event_visible(s,e,n.recipient_id) and await event_visible(s,e,c.requester_id)),None
    return True,None


async def tick(sessions,bot,recovery_days=14,max_attempts=5):
    async with sessions.begin() as s:
        await schedule_pending(s,recovery_days)
    for _ in range(25):
        async with sessions.begin() as s:
            # Domain-first lock order, consistent with write services. Only one polling instance.
            n=await s.scalar(select(Notification).where(Notification.status=='pending',
                Notification.due_at<=now()).order_by(Notification.due_at,Notification.id).limit(1))
            if not n: break
            valid,rule=await valid_notification(s,n)
            n=await s.get(Notification,n.id,with_for_update=True,populate_existing=True)
            if not n or n.status!='pending' or n.due_at>now(): continue
            if not valid:
                n.status='cancelled'; n.terminal_at=now()
                obs.NOTIFICATIONS.labels('cancelled').inc(); obs.event('notification.cancelled')
                continue
            cycle_attempts=n.attempts-n.retry_base
            if cycle_attempts>=max_attempts:
                n.status='failed'; n.terminal_at=now()
                obs.NOTIFICATIONS.labels('failed').inc(); obs.ERRORS.labels('notification').inc(); obs.event('notification.failed',status='exhausted')
                continue
            n.attempts+=1; n.last_attempt_at=now()
            try:
                if rule and rule.morning_summary:
                    from app.domain.services import Services
                    from app.domain.workflows import school_plan, format_plan
                    user=await s.get(User,rule.user_id)
                    family=await s.get(Family,user.family_id)
                    svc=Services(s,user,family,recovery_days)
                    plan=await school_plan(svc,str(svc.today),include_homework=False)
                    n.text=format_plan(plan)
                    if len(n.text)>3900: n.text=n.text[:3800]+'\n… Сводка сокращена. Полный план можно запросить в боте.'
                if n.dedupe_key and n.dedupe_key.startswith('event-change:'):
                    from app.bot.keyboards import approval_keyboard
                    await bot.send_message(n.recipient_id,notification_text(n.text,n.kind)[:3900],reply_markup=approval_keyboard(int(n.dedupe_key.split(':')[1])))
                elif n.dedupe_key and n.dedupe_key.startswith('done:'):
                    from app.bot.keyboards import task_review_keyboard
                    parts=n.dedupe_key.split(':')
                    await bot.send_message(n.recipient_id,notification_text(n.text,n.kind)[:3900],reply_markup=task_review_keyboard(int(parts[1]),int(parts[3]) if len(parts)==4 else 0))
                else:
                    await bot.send_message(n.recipient_id,notification_text(n.text,n.kind)[:3900])
            except Exception as exc:
                obs.NOTIFICATIONS.labels('attempt_failed').inc(); obs.ERRORS.labels('notification').inc()
                obs.event('notification.failed',status='attempt_failed',attempt=cycle_attempts+1)
                if cycle_attempts+1>=max_attempts:
                    n.status='failed'; n.terminal_at=now()
                    obs.NOTIFICATIONS.labels('failed').inc()
                else:
                    delay=max(min(300,15*2**(cycle_attempts+1)),getattr(exc,'retry_after',0) or 0)
                    n.due_at=now()+timedelta(seconds=delay)
                # Failed one-off rules remain available for explicit retry/cancellation.
            else:
                n.status='sent'; n.sent_at=now(); n.terminal_at=n.sent_at
                obs.NOTIFICATIONS.labels('sent').inc(); obs.event('notification.sent',attempt=cycle_attempts+1)
                if rule and rule.recurrence=='once': rule.active=False


async def purge_notifications(sessions,retention_days=90):
    async with sessions.begin() as s:
        await s.execute(delete(Notification).where(Notification.status.in_(('sent','failed','cancelled')),
                        Notification.terminal_at<now()-timedelta(days=retention_days)))
