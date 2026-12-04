"""Parent reports use family-local dates; never query another parent's inbox."""
import re
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
from sqlalchemy import select, or_, func
from app.domain.models import Task, TaskOccurrence, TaskComment, HomeworkSession, Notification, now
from app.domain.services import require


def local(value, tz):
    if value is None: return None
    # SQLite test fixtures return naive UTC; production columns are timezone-aware.
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).astimezone(tz).isoformat()


def report_dates(today, start=None, end=None, period='week'):
    require(period in ('day','week','month','custom'),'Период: day, week, month или custom.')
    if start is not None or end is not None or period=='custom':
        require(start and end,'Укажите обе даты YYYY-MM-DD.')
        try: first,last=date.fromisoformat(start),date.fromisoformat(end)
        except (ValueError,TypeError): require(False,'Укажите даты YYYY-MM-DD.')
    else:
        last=today; first=today-timedelta(days={'day':0,'week':6,'month':29}[period])
    require(first<=last<date.max and (last-first).days<366,'Период от 1 до 366 дней.')
    return first,last


def notification_text(text,kind):
    if kind=='task_reminder': return re.sub(r'^(🛰️ Поручение) #\d+:',r'\1:',text)
    if kind in ('task_done','recurring_done'): return re.sub(r'^(🛰️ Выполнено) #\d+:',r'\1:',text)
    if kind=='task_comment':
        return re.sub(r'^(💬 Комментарий к поручению|Поручение) #\d+',r'\1',text)
    if kind=='calendar_result': return re.sub(r'^Запрос №\d+:','Запрос:',text)
    if kind=='calendar_request':
        text=re.sub(r' · запрос №\d+(?=\n)','',text,count=1)
        return re.sub(r'\n\nНапишите «Согласуй запрос №\d+» или «Отклони запрос №\d+»\.$','',text)
    if kind=='homework_report': return re.sub(r'^📚 Сессия №\d+','📚 Итог занятия',text)
    return text


def notification_row(n,tz):
    return {'id':n.id,'kind':n.kind,'status':n.status,'text':notification_text(n.text,n.kind),'attempts':n.attempts,
            'created_at':local(n.created_at,tz),'sent_at':local(n.sent_at,tz),
            'last_attempt_at':local(n.last_attempt_at,tz),'terminal_at':local(n.terminal_at,tz)}


def recurring_stats(rows, instant):
    counts=dict(completed=0,overdue=0,missed=0,skipped=0,active=0)
    for o,t in rows:
        if t.recurrence=='once' or o.status=='cancelled': continue
        if o.status in ('done','confirmed'): counts['completed']+=1
        elif o.status=='missed': counts['missed']+=1
        elif o.status=='skipped': counts['skipped']+=1
        elif o.status=='active':
            due=o.due_at if o.due_at.tzinfo else o.due_at.replace(tzinfo=timezone.utc)
            counts['overdue' if due<=instant else 'active']+=1
    denominator=counts['completed']+counts['overdue']+counts['missed']
    return {**counts,'completion_percent':round(100*counts['completed']/denominator,1) if denominator else None}


async def build_report(svc,cid,start,end,period):
    s=svc.s; tz=ZoneInfo(svc.f.timezone)
    first,last=report_dates(svc.today,start,end,period)
    lo=datetime.combine(first,time.min,tz).astimezone(timezone.utc)
    hi=datetime.combine(last+timedelta(days=1),time.min,tz).astimezone(timezone.utc)
    by_due=TaskOccurrence.day.between(first,last)
    commented=select(TaskComment.occurrence_id).where(TaskComment.created_at>=lo,TaskComment.created_at<hi)
    rows=(await s.execute(select(TaskOccurrence,Task).join(Task).where(Task.child_id==cid,Task.family_id==svc.f.id,
          or_(by_due, (TaskOccurrence.completed_at>=lo)&(TaskOccurrence.completed_at<hi),
              (TaskOccurrence.confirmed_at>=lo)&(TaskOccurrence.confirmed_at<hi),TaskOccurrence.id.in_(commented))).order_by(TaskOccurrence.day.desc(),TaskOccurrence.id.desc()))).all()
    comments={}
    if rows:
        entries=(await s.scalars(select(TaskComment).where(TaskComment.occurrence_id.in_([o.id for o,t in rows]))
                  .order_by(TaskComment.created_at,TaskComment.id))).all()
        for c in entries: comments.setdefault(c.occurrence_id,[]).append({'text':c.text,'date':local(c.created_at,tz),'author':'Вы' if c.parent_id==svc.u.id else 'Другой родитель'})
    completed=func.coalesce(HomeworkSession.completed_at,HomeworkSession.created_at)
    sessions=(await s.scalars(select(HomeworkSession).where(HomeworkSession.child_id==cid,HomeworkSession.status=='COMPLETED',
              HomeworkSession.result.is_not(None),completed>=lo,completed<hi).order_by(completed.desc(),HomeworkSession.id.desc()))).all()
    notes=(await s.scalars(select(Notification).where(Notification.subject_child_id==cid,
           Notification.recipient_id.in_([svc.u.id,cid]),Notification.kind!='personal_reminder',
           or_((Notification.created_at>=lo)&(Notification.created_at<hi),
               (Notification.last_attempt_at>=lo)&(Notification.last_attempt_at<hi),
               (Notification.terminal_at>=lo)&(Notification.terminal_at<hi)))
           .order_by(Notification.created_at.desc(),Notification.id.desc()))).all()
    return {'period':{'start':str(first),'end':str(last)},
            'tasks':[{'id':o.id,'description':t.description,'status':o.status,'day':str(o.day),'comment':o.comment,
                      'comments':comments.get(o.id,[]),'attempt':o.attempt,'completed_at':local(o.completed_at,tz),'confirmed_at':local(o.confirmed_at,tz)} for o,t in rows],
            'homework':[{'id':x.id,'topic':x.topic,'subject':x.subject,'questions':[{'question':q['question']} for q in x.questions],
                         'answers':x.answers or [],'result':x.result,'date':local(x.completed_at or x.created_at,tz),
                         'completion_time_known':x.completed_at is not None} for x in sessions],
            'notifications':[notification_row(n,tz) for n in notes], 'statistics':recurring_stats([(o,t) for o,t in rows if first<=o.day<=last],now())}
