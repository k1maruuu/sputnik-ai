"""Child-specific parent aliases and optional shopping attribution."""
from alembic import op
import sqlalchemy as sa

revision = '0011'
down_revision = '0010'
branch_labels = None
depends_on = None

def upgrade():
    op.add_column('parent_child_links', sa.Column('parent_alias', sa.String(40), nullable=True))
    op.add_column('shopping_items', sa.Column('creator_id', sa.BigInteger(), nullable=True))
    op.create_foreign_key('fk_shopping_creator', 'shopping_items', 'users', ['creator_id'], ['id'], ondelete='SET NULL')

def downgrade():
    op.drop_constraint('fk_shopping_creator', 'shopping_items', type_='foreignkey')
    op.drop_column('shopping_items', 'creator_id')
    op.drop_column('parent_child_links', 'parent_alias')
