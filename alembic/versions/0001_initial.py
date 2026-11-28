from alembic import op
revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

def upgrade():
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute('\nCREATE TABLE families (\n\tid SERIAL NOT NULL, \n\tcity VARCHAR(100) NOT NULL, \n\ttimezone VARCHAR(64) NOT NULL, \n\tPRIMARY KEY (id)\n)\n\n')
    op.execute('\nCREATE TABLE invites (\n\tdigest VARCHAR(64) NOT NULL, \n\tfamily_id INTEGER NOT NULL, \n\trole VARCHAR(10) NOT NULL, \n\texpires_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tused BOOLEAN NOT NULL, \n\tPRIMARY KEY (digest), \n\tFOREIGN KEY(family_id) REFERENCES families (id)\n)\n\n')
    op.execute('\nCREATE TABLE shopping_items (\n\tid SERIAL NOT NULL, \n\tfamily_id INTEGER NOT NULL, \n\ttitle VARCHAR(200) NOT NULL, \n\tpurchased BOOLEAN NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(family_id) REFERENCES families (id)\n)\n\n')
    op.execute('CREATE INDEX ix_shopping_items_family_id ON shopping_items (family_id)')
    op.execute('\nCREATE TABLE users (\n\tid BIGINT NOT NULL, \n\tpublic_id VARCHAR(32) NOT NULL, \n\tfamily_id INTEGER NOT NULL, \n\trole VARCHAR(10) NOT NULL, \n\tname VARCHAR(80) NOT NULL, \n\tgrade INTEGER, \n\tvoice_reply BOOLEAN NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (public_id), \n\tFOREIGN KEY(family_id) REFERENCES families (id)\n)\n\n')
    op.execute('CREATE INDEX ix_users_family_id ON users (family_id)')
    op.execute('\nCREATE TABLE events (\n\tid SERIAL NOT NULL, \n\tfamily_id INTEGER NOT NULL, \n\tchild_id BIGINT, \n\tcreator_id BIGINT NOT NULL, \n\tcalendar VARCHAR(10) NOT NULL, \n\ttitle VARCHAR(200) NOT NULL, \n\tstarts_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tcancelled BOOLEAN NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(family_id) REFERENCES families (id), \n\tFOREIGN KEY(child_id) REFERENCES users (id), \n\tFOREIGN KEY(creator_id) REFERENCES users (id)\n)\n\n')
    op.execute('CREATE INDEX ix_events_family_id ON events (family_id)')
    op.execute('\nCREATE TABLE homework_sessions (\n\tid SERIAL NOT NULL, \n\tchild_id BIGINT NOT NULL, \n\ttopic VARCHAR(200) NOT NULL, \n\tquestions JSON NOT NULL, \n\tanswers JSON, \n\tresult JSON, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(child_id) REFERENCES users (id)\n)\n\n')
    op.execute('CREATE INDEX ix_homework_sessions_child_id ON homework_sessions (child_id)')
    op.execute('\nCREATE TABLE notifications (\n\tid SERIAL NOT NULL, \n\trecipient_id BIGINT NOT NULL, \n\ttext TEXT NOT NULL, \n\tdue_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tsent_at TIMESTAMP WITH TIME ZONE, \n\tattempts INTEGER NOT NULL, \n\tdedupe_key VARCHAR(160), \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(recipient_id) REFERENCES users (id), \n\tUNIQUE (dedupe_key)\n)\n\n')
    op.execute('CREATE INDEX ix_notifications_pending ON notifications (sent_at, due_at)')
    op.execute('\nCREATE TABLE parent_child_links (\n\tparent_id BIGINT NOT NULL, \n\tchild_id BIGINT NOT NULL, \n\tPRIMARY KEY (parent_id, child_id), \n\tFOREIGN KEY(parent_id) REFERENCES users (id), \n\tFOREIGN KEY(child_id) REFERENCES users (id)\n)\n\n')
    op.execute('\nCREATE TABLE reminder_rules (\n\tid SERIAL NOT NULL, \n\tuser_id BIGINT NOT NULL, \n\ttitle VARCHAR(400) NOT NULL, \n\tstart_date DATE NOT NULL, \n\tlocal_time VARCHAR(5) NOT NULL, \n\trecurrence VARCHAR(20) NOT NULL, \n\tweekdays JSON NOT NULL, \n\tactive BOOLEAN NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(user_id) REFERENCES users (id)\n)\n\n')
    op.execute('CREATE INDEX ix_reminder_rules_user_id ON reminder_rules (user_id)')
    op.execute('\nCREATE TABLE tasks (\n\tid SERIAL NOT NULL, \n\tfamily_id INTEGER NOT NULL, \n\tcreator_id BIGINT NOT NULL, \n\tchild_id BIGINT NOT NULL, \n\tdescription VARCHAR(400) NOT NULL, \n\tstart_date DATE NOT NULL, \n\trecurrence VARCHAR(20) NOT NULL, \n\tweekdays JSON NOT NULL, \n\tlocal_time VARCHAR(5) NOT NULL, \n\treminder_minutes INTEGER NOT NULL, \n\tactive BOOLEAN NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(family_id) REFERENCES families (id), \n\tFOREIGN KEY(creator_id) REFERENCES users (id), \n\tFOREIGN KEY(child_id) REFERENCES users (id)\n)\n\n')
    op.execute('CREATE INDEX ix_tasks_family_id ON tasks (family_id)')
    op.execute('\nCREATE TABLE event_changes (\n\tid SERIAL NOT NULL, \n\tevent_id INTEGER NOT NULL, \n\trequester_id BIGINT NOT NULL, \n\taction VARCHAR(10) NOT NULL, \n\tnew_time TIMESTAMP WITH TIME ZONE, \n\tstatus VARCHAR(16) NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(event_id) REFERENCES events (id), \n\tFOREIGN KEY(requester_id) REFERENCES users (id)\n)\n\n')
    op.execute('\nCREATE TABLE task_occurrences (\n\tid SERIAL NOT NULL, \n\ttask_id INTEGER NOT NULL, \n\tday DATE NOT NULL, \n\tdue_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tstatus VARCHAR(20) NOT NULL, \n\tcompleted_at TIMESTAMP WITH TIME ZONE, \n\tconfirmed_at TIMESTAMP WITH TIME ZONE, \n\tcomment TEXT, \n\tPRIMARY KEY (id), \n\tUNIQUE (task_id, day), \n\tFOREIGN KEY(task_id) REFERENCES tasks (id)\n)\n\n')
    op.execute('CREATE INDEX ix_task_occurrences_task_id ON task_occurrences (task_id)')
    op.execute("""CREATE TABLE document_chunks (id BIGSERIAL PRIMARY KEY, family_id INTEGER NOT NULL REFERENCES families(id), title TEXT NOT NULL, page INTEGER NOT NULL, content TEXT NOT NULL, model TEXT NOT NULL, embedding vector NOT NULL)""")
    op.execute("CREATE INDEX ix_document_chunks_family ON document_chunks(family_id, model)")

def downgrade():
    op.execute("DROP TABLE document_chunks")
    op.drop_table('task_occurrences')
    op.drop_table('event_changes')
    op.drop_table('tasks')
    op.drop_table('reminder_rules')
    op.drop_table('parent_child_links')
    op.drop_table('notifications')
    op.drop_table('homework_sessions')
    op.drop_table('events')
    op.drop_table('users')
    op.drop_table('shopping_items')
    op.drop_table('invites')
    op.drop_table('families')
