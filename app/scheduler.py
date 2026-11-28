from datetime import datetime,timedelta,time,timezone
from zoneinfo import ZoneInfo
from sqlalchemy import select, and_, or_
from app.domain.models import Family,Task,TaskOccurrence,Event,Notification,User,ReminderRule,now
from app.domain.services import materialize,enqueue,matches

async def tick(sessions,bot):
    # Separate transactions: durable occurrences, then delivery. One polling instance for MVP.
    async with sessions.begin() as s:
        rows=(await s.execute(select(Task,Family).join(Family,Family.id==Task.family_id).where(Task.active.is_(True)))).all()
        for task,f in rows:
            today=datetime.now(ZoneInfo(f.timezone)).date()
            for day in {today-timedelta(days=1),today,today+timedelta(days=1)}: await materialize(s,task,f,day)
        rules=(await s.execute(select(ReminderRule,Family).join(User,User.id==ReminderRule.user_id).join(Family,Family.id==User.family_id).where(ReminderRule.active.is_(True)))).all()
        for rule,f in rules:
            today=datetime.now(ZoneInfo(f.timezone)).date()
            if matches(rule,today):
                due=datetime.combine(today,time.fromisoformat(rule.local_time),ZoneInfo(f.timezone)).astimezone(timezone.utc)
                # Catch up same-day reminders only; avoid a flood after long downtime.
                await enqueue(s,rule.user_id,'⏰ '+rule.title,due,key=f'rule:{rule.id}:{today}')
        events=(await s.scalars(select(Event).where(Event.cancelled.is_(False),Event.starts_at>now(),Event.starts_at<=now()+timedelta(minutes=30)))).all()
        for e in events:
            users=(await s.scalars(select(User).where(User.family_id==e.family_id))).all()
            for u in users:
                if e.calendar=='family' or u.role=='parent' or u.id==e.child_id:
                    await enqueue(s,u.id,f'📅 Скоро: {e.title}',key=f'event:{e.id}:{int(e.starts_at.timestamp())}:{u.id}')
    for _ in range(25):
        async with sessions.begin() as s:
            n=await s.scalar(select(Notification).where(Notification.sent_at.is_(None),Notification.attempts<5,Notification.due_at<=now()).order_by(Notification.due_at).limit(1).with_for_update(skip_locked=True))
            if not n: break
            # Ignore task reminders when occurrence is no longer active.
            if n.dedupe_key and n.dedupe_key.startswith('task:'):
                o=await s.get(TaskOccurrence,int(n.dedupe_key.split(':')[1])); task=await s.get(Task,o.task_id) if o else None
                if not o or not task or not task.active or o.status!='active': n.sent_at=now(); continue
            if n.dedupe_key and n.dedupe_key.startswith('rule:'):
                rule=await s.get(ReminderRule,int(n.dedupe_key.split(':')[1]));
                if not rule or not rule.active: n.sent_at=now(); continue
            try: await bot.send_message(n.recipient_id,n.text[:3900]); n.sent_at=now()
            except Exception: n.attempts+=1; n.due_at=now()+timedelta(seconds=min(300,15*2**n.attempts))
