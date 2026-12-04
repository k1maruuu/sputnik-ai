"""Private profile note."""
from alembic import op
import sqlalchemy as sa

revision = '0012'
down_revision = '0011'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('users', sa.Column('profile_note', sa.String(160), nullable=True))


def downgrade():
    op.drop_column('users', 'profile_note')
