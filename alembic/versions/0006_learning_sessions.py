"""Persist the learning workflow without discarding existing results."""
from alembic import op
import sqlalchemy as sa

revision = '0006'
down_revision = '0005'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('homework_sessions', sa.Column('subject', sa.String(100), nullable=False, server_default=''))
    op.add_column('homework_sessions', sa.Column('status', sa.String(16), nullable=False, server_default='CREATED'))
    op.add_column('homework_sessions', sa.Column('explanation', sa.Text()))
    op.add_column('homework_sessions', sa.Column('sources', sa.JSON(), nullable=False, server_default=sa.text("'[]'")))
    op.add_column('homework_sessions', sa.Column('completed_at', sa.DateTime(timezone=True)))
    # Old rows never recorded completion time. Do not invent it.
    op.execute("UPDATE homework_sessions SET status=CASE WHEN result IS NOT NULL AND CAST(result AS text) <> 'null' THEN 'COMPLETED' ELSE 'EXPLAINING' END")


def downgrade():
    # Preserve completed results. The old implementation cannot represent partial answers.
    op.execute("UPDATE homework_sessions SET answers=NULL WHERE status <> 'COMPLETED'")
    for name in ('completed_at', 'sources', 'explanation', 'status', 'subject'):
        op.drop_column('homework_sessions', name)
