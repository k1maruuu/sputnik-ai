"""Distinguish dynamic daily summaries from ordinary reminders."""
from alembic import op
import sqlalchemy as sa

revision = '0008'
down_revision = '0007'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('reminder_rules', sa.Column('morning_summary', sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade():
    op.drop_column('reminder_rules', 'morning_summary')
