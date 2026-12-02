"""Remember selected child and version task completion attempts."""
from alembic import op
import sqlalchemy as sa

revision = '0010'
down_revision = '0009'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('users', sa.Column('selected_child', sa.String(32), nullable=True))
    op.add_column('task_occurrences', sa.Column('attempt', sa.Integer(), server_default='0', nullable=False))


def downgrade():
    op.drop_column('task_occurrences', 'attempt')
    op.drop_column('users', 'selected_child')
