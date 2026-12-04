"""Explicit, transactional erasure. Never exposed as an LLM tool."""
from sqlalchemy import select, delete, update, or_, and_, func, cast, String
from app.domain.models import (User, Family, Invite, ParentChildLink, Event, EventChange,
    Task, TaskOccurrence, TaskComment, HomeworkSession, Notification, ReminderRule, ShoppingItem, DialogFlow, AgentRequest, Document)
from app.domain.services import require


async def deletion_scope(s, uid, mode):
    require(mode in ('account','family'))
    actor=await s.get(User,uid); require(actor,'Аккаунт не найден.')
    f=await s.get(Family,actor.family_id,with_for_update=True); require(f)
    members=(await s.scalars(select(User).where(User.family_id==f.id).order_by(User.id).with_for_update())).all()
    require(any(u.id==uid and u.role==actor.role for u in members))
    others=[u for u in members if u.id!=uid]
    if mode=='family':
        require(actor.role=='parent')
        require(not any(u.role=='parent' for u in others),'Сначала другие родители должны самостоятельно выйти из семьи.')
    elif actor.role=='parent' and others:
        require(any(u.role=='parent' for u in others),'Если вы последний родитель, можно написать «Удали семью».')
    whole=mode=='family' or not others
    return f.id, [u.id for u in members], [u.id for u in members] if whole else [uid], whole


async def erase(s, uid, mode, expected_family, expected_members):
    fid,members,ids,whole=await deletion_scope(s,uid,mode)
    require(fid==expected_family and members==expected_members,'Состав семьи изменился. Запросите подтверждение заново.')
    task_ids=select(Task.id).where(Task.family_id==fid,or_(Task.creator_id.in_(ids),Task.child_id.in_(ids)))
    occurrence_ids=select(TaskOccurrence.id).where(TaskOccurrence.task_id.in_(task_ids))
    event_ids=select(Event.id).where(Event.family_id==fid,or_(Event.creator_id.in_(ids),Event.child_id.in_(ids)))
    change_ids=select(EventChange.id).where(or_(EventChange.event_id.in_(event_ids),EventChange.requester_id.in_(ids)))
    homework_ids=select(HomeworkSession.id).where(HomeworkSession.child_id.in_(ids))
    if whole:
        await s.execute(delete(DialogFlow).where(DialogFlow.family_id==fid))
        await s.execute(delete(AgentRequest).where(AgentRequest.family_id==fid))
        await s.execute(delete(Notification).where(Notification.recipient_id.in_(members)))
        await s.execute(delete(Invite).where(Invite.family_id==fid))
    else:
        # Do not let a child erase unrelated family reminders, invitations or documents.
        await s.execute(delete(DialogFlow).where(DialogFlow.family_id==fid,or_(DialogFlow.user_id.in_(ids),DialogFlow.event_change_id.in_(change_ids))))
        await s.execute(delete(AgentRequest).where(AgentRequest.user_id.in_(ids)))
        kind=func.split_part(Notification.dedupe_key,':',1)
        ident=func.split_part(Notification.dedupe_key,':',2)
        # PostgreSQL: restrict by recipient family as well as typed dedupe key.
        def related(kinds, subquery):
            return and_(kind.in_(kinds),ident.in_(select(cast(subquery.subquery().c.id,String))))
        await s.execute(delete(Notification).where(Notification.recipient_id.in_(members),or_(
            Notification.recipient_id.in_(ids),Notification.subject_child_id.in_(ids),related(('task','done','confirm','task-comment','rework'),occurrence_ids),
            and_(kind=='task-comment',func.split_part(Notification.dedupe_key,':',3).in_(select(cast(TaskComment.id,String)).where(TaskComment.parent_id.in_(ids)))),
            related(('event',),event_ids),related(('event-change','event-change-result'),change_ids),
            related(('homework',),homework_ids),
            and_(kind=='family-message',func.split_part(Notification.dedupe_key,':',2).in_([str(uid) for uid in ids])))))
        await s.execute(delete(Invite).where(Invite.family_id==fid,Invite.creator_id.in_(ids)))
    await s.execute(delete(TaskOccurrence).where(TaskOccurrence.task_id.in_(task_ids)))
    await s.execute(delete(EventChange).where(EventChange.id.in_(change_ids)))
    await s.execute(delete(Task).where(Task.id.in_(task_ids)))
    await s.execute(delete(Event).where(Event.id.in_(event_ids)))
    await s.execute(delete(HomeworkSession).where(HomeworkSession.child_id.in_(ids)))
    await s.execute(delete(ReminderRule).where(ReminderRule.user_id.in_(ids)))
    await s.execute(delete(ParentChildLink).where(or_(ParentChildLink.parent_id.in_(ids),ParentChildLink.child_id.in_(ids))))
    if whole:
        await s.execute(delete(ShoppingItem).where(ShoppingItem.family_id==fid))
        await s.execute(delete(Document).where(Document.family_id==fid))
    else:
        await s.execute(delete(Document).where(Document.family_id==fid,Document.uploader_id==uid))
    if not whole:
        await s.execute(update(ShoppingItem).where(ShoppingItem.family_id==fid,ShoppingItem.creator_id.in_(ids)).values(creator_id=None))
    removed_public_ids=select(User.public_id).where(User.id.in_(ids))
    await s.execute(update(User).where(User.family_id==fid,User.selected_child.in_(removed_public_ids)).values(selected_child=None))
    await s.execute(delete(User).where(User.id.in_(ids)))
    if whole: await s.execute(delete(Family).where(Family.id==fid))
    return members
