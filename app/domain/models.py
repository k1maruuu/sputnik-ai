from uuid import uuid4
from datetime import datetime, date, timezone
from sqlalchemy import BigInteger, String, Text, ForeignKey, DateTime, Date, Integer, Boolean, JSON, UniqueConstraint, Index, CheckConstraint, text, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

def now(): return datetime.now(timezone.utc)
class Base(DeclarativeBase): pass
class Family(Base):
    __tablename__ = 'families'
    id: Mapped[int] = mapped_column(primary_key=True)
    is_demo: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    city: Mapped[str] = mapped_column(String(100))
    timezone: Mapped[str] = mapped_column(String(64))
class User(Base):
    __tablename__ = 'users'
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    public_id: Mapped[str] = mapped_column(String(32), unique=True, default=lambda: uuid4().hex)
    family_id: Mapped[int] = mapped_column(ForeignKey('families.id'), index=True)
    role: Mapped[str] = mapped_column(String(10))
    name: Mapped[str] = mapped_column(String(80))
    profile_note: Mapped[str | None] = mapped_column(String(160), nullable=True)
    grade: Mapped[int | None] = mapped_column(Integer, nullable=True)
    selected_child: Mapped[str | None] = mapped_column(String(32), nullable=True)
    voice_reply: Mapped[bool] = mapped_column(Boolean, default=False)
class ParentChildLink(Base):
    __tablename__ = 'parent_child_links'
    parent_id: Mapped[int] = mapped_column(ForeignKey('users.id'), primary_key=True)
    child_id: Mapped[int] = mapped_column(ForeignKey('users.id'), primary_key=True)
    parent_alias: Mapped[str | None] = mapped_column(String(40), nullable=True)
class Invite(Base):
    __tablename__ = 'invites'
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    family_id: Mapped[int] = mapped_column(ForeignKey('families.id'))
    role: Mapped[str] = mapped_column(String(10))
    creator_id: Mapped[int | None] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used: Mapped[bool] = mapped_column(Boolean, default=False)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, server_default=text("CURRENT_TIMESTAMP"))
class Event(Base):
    __tablename__ = 'events'
    id: Mapped[int] = mapped_column(primary_key=True)
    family_id: Mapped[int] = mapped_column(ForeignKey('families.id'), index=True)
    child_id: Mapped[int | None] = mapped_column(ForeignKey('users.id'), nullable=True)
    creator_id: Mapped[int] = mapped_column(ForeignKey('users.id'))
    calendar: Mapped[str] = mapped_column(String(10))
    title: Mapped[str] = mapped_column(String(200))
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    cancelled: Mapped[bool] = mapped_column(Boolean, default=False)
    version: Mapped[int] = mapped_column(Integer, default=1)
    reminder_minutes: Mapped[int] = mapped_column(Integer, default=30, server_default=text('30'))
class Task(Base):
    __tablename__ = 'tasks'
    id: Mapped[int] = mapped_column(primary_key=True)
    family_id: Mapped[int] = mapped_column(ForeignKey('families.id'), index=True)
    creator_id: Mapped[int] = mapped_column(ForeignKey('users.id'))
    child_id: Mapped[int] = mapped_column(ForeignKey('users.id'))
    description: Mapped[str] = mapped_column(String(400))
    start_date: Mapped[date] = mapped_column(Date)
    recurrence: Mapped[str] = mapped_column(String(20), default='once')
    weekdays: Mapped[list] = mapped_column(JSON, default=list)
    local_time: Mapped[str] = mapped_column(String(5))
    reminder_minutes: Mapped[int] = mapped_column(Integer, default=0)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
class TaskOccurrence(Base):
    __tablename__ = 'task_occurrences'
    __table_args__ = (UniqueConstraint('task_id','day'),)
    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey('tasks.id'), index=True)
    day: Mapped[date] = mapped_column(Date)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(20), default='active')
    attempt: Mapped[int] = mapped_column(Integer, default=0, server_default=text('0'))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
class TaskComment(Base):
    __tablename__ = 'task_comments'
    __table_args__ = (UniqueConstraint('parent_id','source_message_id',name='uq_task_comment_source'),)
    id: Mapped[int] = mapped_column(primary_key=True)
    occurrence_id: Mapped[int] = mapped_column(ForeignKey('task_occurrences.id', ondelete='CASCADE'), index=True)
    parent_id: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'))
    source_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

class ShoppingItem(Base):
    __tablename__ = 'shopping_items'
    id: Mapped[int] = mapped_column(primary_key=True)
    family_id: Mapped[int] = mapped_column(ForeignKey('families.id'), index=True)
    title: Mapped[str] = mapped_column(String(200))
    purchased: Mapped[bool] = mapped_column(Boolean, default=False)
    creator_id: Mapped[int | None] = mapped_column(ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
class HomeworkSession(Base):
    __tablename__ = 'homework_sessions'
    id: Mapped[int] = mapped_column(primary_key=True)
    child_id: Mapped[int] = mapped_column(ForeignKey('users.id'), index=True)
    topic: Mapped[str] = mapped_column(String(200))
    subject: Mapped[str] = mapped_column(String(100), default="", server_default="")
    status: Mapped[str] = mapped_column(String(16), default="CREATED", server_default="CREATED")
    explanation: Mapped[str | None] = mapped_column(Text, nullable=True)
    sources: Mapped[list] = mapped_column(JSON, default=list, server_default=text("'[]'"))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    questions: Mapped[list] = mapped_column(JSON)
    answers: Mapped[list | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    result: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
class Notification(Base):
    __tablename__ = 'notifications'
    __table_args__ = (Index('ix_notifications_status_due','status','due_at'), Index('ix_notifications_subject_created','subject_child_id','created_at'), Index('ix_notifications_terminal','terminal_at'), CheckConstraint("status IN ('pending','sent','failed','cancelled')",name='ck_notification_status'),)
    id: Mapped[int] = mapped_column(primary_key=True)
    recipient_id: Mapped[int] = mapped_column(ForeignKey('users.id'))
    text: Mapped[str] = mapped_column(Text)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    dedupe_key: Mapped[str | None] = mapped_column(String(160), unique=True, nullable=True)
    kind: Mapped[str] = mapped_column(String(32), default='other', server_default='other')
    status: Mapped[str] = mapped_column(String(16), default='pending', server_default='pending')
    subject_child_id: Mapped[int | None] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, server_default=func.now())
    terminal_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    retry_base: Mapped[int] = mapped_column(Integer, default=0, server_default='0')
class EventChange(Base):
    __tablename__ = 'event_changes'
    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey('events.id'))
    requester_id: Mapped[int] = mapped_column(ForeignKey('users.id'))
    action: Mapped[str] = mapped_column(String(10))
    new_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default='pending')
    expected_version: Mapped[int] = mapped_column(Integer)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
class ReminderRule(Base):
    __tablename__ = 'reminder_rules'
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id'), index=True)
    title: Mapped[str] = mapped_column(String(400))
    start_date: Mapped[date] = mapped_column(Date)
    local_time: Mapped[str] = mapped_column(String(5))
    recurrence: Mapped[str] = mapped_column(String(20))
    weekdays: Mapped[list] = mapped_column(JSON, default=list)
    active: Mapped[bool] = mapped_column(Boolean, default=True)

    morning_summary: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text('false'))
    version: Mapped[int] = mapped_column(Integer, default=1, server_default=text('1'))
    once_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

class AgentRequest(Base):
    __tablename__ = 'agent_requests'
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    family_id: Mapped[int] = mapped_column(ForeignKey('families.id', ondelete='CASCADE'))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)
    status: Mapped[str] = mapped_column(String(20), default='running')
    answer: Mapped[str | None] = mapped_column(Text, nullable=True)
    trace: Mapped[dict] = mapped_column(JSON, default=dict)

class AgentOperation(Base):
    __tablename__ = 'agent_operations'
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    request_id: Mapped[str] = mapped_column(ForeignKey('agent_requests.id', ondelete='CASCADE'), index=True)
    tool: Mapped[str] = mapped_column(String(80))
    result: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

class DialogFlow(Base):
    """Compact durable state; Redis history is not authoritative."""
    __tablename__ = 'dialog_flows'
    __table_args__ = (Index('uq_dialog_flows_active_user','user_id',unique=True,postgresql_where=text('active IS TRUE'),sqlite_where=text('active IS TRUE')),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: uuid4().hex)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    family_id: Mapped[int] = mapped_column(ForeignKey('families.id', ondelete='CASCADE'))
    status: Mapped[str] = mapped_column(String(32))
    active: Mapped[bool] = mapped_column(Boolean, default=False)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    event_change_id: Mapped[int | None] = mapped_column(ForeignKey('event_changes.id', ondelete='SET NULL'), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)

class DiaryEntry(Base):
    __tablename__ = 'diary_entries'
    __table_args__ = (Index('ix_diary_child_day','child_id','day'),)
    id: Mapped[int] = mapped_column(primary_key=True)
    child_id: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'))
    day: Mapped[date] = mapped_column(Date)
    kind: Mapped[str] = mapped_column(String(10))
    subject: Mapped[str] = mapped_column(String(100))
    clock: Mapped[str | None] = mapped_column(String(5), nullable=True)
    end_clock: Mapped[str | None] = mapped_column(String(5), nullable=True)
    content: Mapped[str | None] = mapped_column(Text, nullable=True)


class Document(Base):
    __tablename__ = 'documents'
    __table_args__ = (
        UniqueConstraint('family_id', 'sha256', name='uq_documents_family_sha256'),
        CheckConstraint("status IN ('pending','indexing','ready','failed')", name='ck_documents_status'),
        CheckConstraint('grade IS NULL OR grade BETWEEN 1 AND 11', name='ck_documents_grade'),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    family_id: Mapped[int] = mapped_column(ForeignKey('families.id', ondelete='CASCADE'), index=True)
    uploader_id: Mapped[int | None] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), nullable=True)
    title: Mapped[str] = mapped_column(Text)
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    subject: Mapped[str | None] = mapped_column(String(100), nullable=True)
    grade: Mapped[int | None] = mapped_column(Integer, nullable=True)
    model: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(10), default='pending')
    pending_chunks: Mapped[list | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    chunk_count: Mapped[int] = mapped_column(Integer, default=0)
    indexed_count: Mapped[int] = mapped_column(Integer, default=0)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

class ChatMessage(Base):
    __tablename__ = 'chat_messages'
    __table_args__ = (UniqueConstraint('user_id', 'event_key'), Index('ix_chat_messages_user_id_id', 'user_id', 'id'))
    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'))
    family_id: Mapped[int] = mapped_column(ForeignKey('families.id', ondelete='CASCADE'))
    event_key: Mapped[str] = mapped_column(String(100))
    role: Mapped[str] = mapped_column(String(12))
    content: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, server_default=func.now(), index=True)
