"""Durable notification status, attribution and task comments."""
from alembic import op
import sqlalchemy as sa

revision = '0007'
down_revision = '0006'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('notifications', sa.Column('kind', sa.String(32), nullable=False, server_default='other'))
    op.add_column('notifications', sa.Column('status', sa.String(16), nullable=False, server_default='pending'))
    op.add_column('notifications', sa.Column('subject_child_id', sa.BigInteger(), sa.ForeignKey('users.id', ondelete='CASCADE')))
    op.add_column('notifications', sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('CURRENT_TIMESTAMP')))
    for name in ('terminal_at','last_attempt_at'):
        op.add_column('notifications', sa.Column(name, sa.DateTime(timezone=True)))
    op.add_column('notifications', sa.Column('retry_base', sa.Integer(), nullable=False, server_default='0'))
    # Legacy rows have no creation/attempt timestamps; due_at is the closest recorded time.
    op.execute("""UPDATE notifications SET created_at=LEAST(due_at, CURRENT_TIMESTAMP),
        status=CASE WHEN sent_at IS NOT NULL THEN 'sent' WHEN attempts>=5 THEN 'failed' ELSE 'pending' END,
        terminal_at=CASE WHEN sent_at IS NOT NULL THEN sent_at WHEN attempts>=5 THEN CURRENT_TIMESTAMP END,
        attempts=attempts+CASE WHEN sent_at IS NOT NULL THEN 1 ELSE 0 END,
        kind=CASE split_part(dedupe_key,':',1)
          WHEN 'task' THEN 'task_reminder' WHEN 'done' THEN 'task_done' WHEN 'confirm' THEN 'task_confirmed'
          WHEN 'shop' THEN 'shopping_done' WHEN 'homework' THEN 'homework_report'
          WHEN 'event-change' THEN 'calendar_request' WHEN 'event-change-result' THEN 'calendar_result'
          WHEN 'event' THEN 'calendar_reminder' WHEN 'rule' THEN 'personal_reminder' ELSE 'other' END""")
    op.execute("""UPDATE notifications n SET subject_child_id=t.child_id,
        kind=CASE WHEN n.kind='task_done' AND t.recurrence<>'once' THEN 'recurring_done' ELSE n.kind END
        FROM task_occurrences o JOIN tasks t ON t.id=o.task_id
        WHERE n.kind IN ('task_reminder','task_done','task_confirmed') AND split_part(n.dedupe_key,':',2)=o.id::text""")
    op.execute("""UPDATE notifications n SET subject_child_id=h.child_id FROM homework_sessions h
        WHERE n.kind='homework_report' AND split_part(n.dedupe_key,':',2)=h.id::text""")
    op.execute("""UPDATE notifications n SET subject_child_id=CASE WHEN u.role='child' THEN u.id ELSE e.child_id END
        FROM event_changes c JOIN events e ON e.id=c.event_id JOIN users u ON u.id=c.requester_id
        WHERE n.kind IN ('calendar_request','calendar_result') AND split_part(n.dedupe_key,':',2)=c.id::text""")
    op.execute("""UPDATE notifications n SET subject_child_id=u.id FROM users u
        WHERE n.kind IN ('personal_reminder','calendar_reminder') AND n.recipient_id=u.id AND u.role='child'""")
    # The former scheduler disabled one-off rules on final failure. Restore only
    # the current failed rule so its recipient can explicitly retry or cancel it.
    op.execute("""UPDATE reminder_rules r SET active=true FROM notifications n
        WHERE n.status='failed' AND n.kind='personal_reminder' AND r.recurrence='once'
          AND r.once_at IS NOT NULL AND r.user_id=n.recipient_id
          AND split_part(n.dedupe_key,':',2)=r.id::text
          AND COALESCE(NULLIF(split_part(n.dedupe_key,':',4),''),'1')=r.version::text""")
    op.create_check_constraint('ck_notification_status','notifications',"status IN ('pending','sent','failed','cancelled')")
    op.drop_index('ix_notifications_pending',table_name='notifications')
    op.create_index('ix_notifications_status_due','notifications',['status','due_at'])
    op.create_index('ix_notifications_subject_created','notifications',['subject_child_id','created_at'])
    op.create_index('ix_notifications_terminal','notifications',['terminal_at'])
    op.create_table('task_comments',
        sa.Column('id',sa.Integer(),primary_key=True),
        sa.Column('occurrence_id',sa.Integer(),sa.ForeignKey('task_occurrences.id',ondelete='CASCADE'),nullable=False),
        sa.Column('parent_id',sa.BigInteger(),sa.ForeignKey('users.id',ondelete='CASCADE'),nullable=False),
        sa.Column('source_message_id',sa.BigInteger()),
        sa.Column('text',sa.Text(),nullable=False),sa.Column('created_at',sa.DateTime(timezone=True),nullable=False),
        sa.UniqueConstraint('parent_id','source_message_id',name='uq_task_comment_source'))
    op.create_index('ix_task_comments_occurrence_id','task_comments',['occurrence_id'])


def downgrade():
    op.drop_table('task_comments')
    op.drop_constraint('ck_notification_status','notifications',type_='check')
    # The old scheduler cannot represent cancelled or manually retried rows.
    op.execute("DELETE FROM notifications WHERE status='cancelled' OR kind='task_comment'")
    op.execute("UPDATE notifications SET attempts=CASE WHEN status='sent' THEN GREATEST(0,attempts-1) WHEN status='failed' THEN 5 ELSE LEAST(4,attempts-retry_base) END")
    for name in ('ix_notifications_terminal','ix_notifications_subject_created','ix_notifications_status_due'):
        op.drop_index(name,table_name='notifications')
    op.create_index('ix_notifications_pending','notifications',['sent_at','due_at'])
    for name in ('retry_base','last_attempt_at','terminal_at','created_at','subject_child_id','status','kind'):
        op.drop_column('notifications',name)
