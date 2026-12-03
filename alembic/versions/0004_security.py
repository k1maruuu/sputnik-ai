"""Security metadata for invitation revocation and isolated demo families."""
from alembic import op
import sqlalchemy as sa
revision = '0004'
down_revision = '0003'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('families', sa.Column('is_demo', sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column('invites', sa.Column('revoked', sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column('invites', sa.Column('creator_id', sa.BigInteger(), nullable=True))
    op.create_foreign_key('fk_invites_creator', 'invites', 'users', ['creator_id'], ['id'], ondelete='CASCADE')
    op.add_column('invites', sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()))
    op.add_column('document_chunks', sa.Column('uploader_id', sa.BigInteger(), nullable=True))
    op.create_foreign_key('fk_document_chunks_uploader', 'document_chunks', 'users', ['uploader_id'], ['id'], ondelete='CASCADE')


def downgrade():
    op.drop_constraint('fk_document_chunks_uploader','document_chunks',type_='foreignkey')
    op.drop_column('document_chunks','uploader_id')
    op.drop_column('invites','created_at')
    op.drop_constraint('fk_invites_creator','invites',type_='foreignkey')
    op.drop_column('invites','creator_id')
    op.drop_column('invites','revoked')
    op.drop_column('families','is_demo')
