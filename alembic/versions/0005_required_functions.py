"""Persistent diary, event reminder offset and editable personal reminders."""
from alembic import op
import sqlalchemy as sa

revision = '0005'
down_revision = '0004'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('diary_entries',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('child_id', sa.BigInteger(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('day', sa.Date(), nullable=False),
        sa.Column('kind', sa.String(10), nullable=False),
        sa.Column('subject', sa.String(100), nullable=False),
        sa.Column('clock', sa.String(5)), sa.Column('end_clock', sa.String(5)),
        sa.Column('content', sa.Text()))
    op.create_index('ix_diary_child_day', 'diary_entries', ['child_id','day'])
    op.add_column('events', sa.Column('reminder_minutes', sa.Integer(), nullable=False, server_default='30'))
    op.add_column('reminder_rules', sa.Column('version', sa.Integer(), nullable=False, server_default='1'))
    op.add_column('reminder_rules', sa.Column('once_at', sa.DateTime(timezone=True)))
    # Preserve pending legacy one-off alarms and their original due time / delivery attempts.
    op.execute("""
    DO $$ DECLARE n record; rid integer; BEGIN
      FOR n IN SELECT notifications.*, families.timezone AS tz FROM notifications
        JOIN users ON users.id=recipient_id JOIN families ON families.id=users.family_id
        WHERE dedupe_key IS NULL AND sent_at IS NULL AND attempts<5 AND text LIKE '⏰ %'
      LOOP
        INSERT INTO reminder_rules(user_id,title,start_date,local_time,recurrence,weekdays,active,once_at)
        VALUES(n.recipient_id,left(substring(n.text from 3),400),(n.due_at AT TIME ZONE n.tz)::date,
          to_char(n.due_at AT TIME ZONE n.tz,'HH24:MI'),'once','[]',true,n.due_at)
        RETURNING id INTO rid;
        UPDATE notifications SET dedupe_key='rule:'||rid||':'||(n.due_at AT TIME ZONE n.tz)::date||':'||'1' WHERE id=n.id;
      END LOOP;
    END; $$;
    """)


def downgrade():
    # One-off alarms remain deliverable by the old scheduler as standalone notifications.
    op.execute("""DELETE FROM notifications n USING reminder_rules r
        WHERE split_part(n.dedupe_key,':',1)='rule' AND split_part(n.dedupe_key,':',2)=r.id::text
        AND n.sent_at IS NULL AND (NOT r.active OR COALESCE(NULLIF(split_part(n.dedupe_key,':',4),''),'1')<>r.version::text)""")
    op.execute("UPDATE notifications SET dedupe_key=NULL WHERE dedupe_key LIKE 'rule:%' AND split_part(dedupe_key,':',2) IN (SELECT id::text FROM reminder_rules WHERE recurrence='once')")
    op.execute("DELETE FROM reminder_rules WHERE recurrence='once'")
    op.drop_column('reminder_rules','once_at')
    op.drop_column('reminder_rules','version')
    op.drop_column('events','reminder_minutes')
    op.drop_table('diary_entries')
