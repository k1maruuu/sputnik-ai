"""Durable dialog state and versioned calendar approvals."""
from alembic import op
import sqlalchemy as sa

revision = '0003'
down_revision = '0002'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('events', sa.Column('version', sa.Integer(), server_default='1', nullable=False))
    op.add_column('event_changes', sa.Column('expected_version', sa.Integer(), server_default='0', nullable=False))
    op.add_column('event_changes', sa.Column('expires_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False))
    # Old requests lack a trustworthy snapshot; never approve them automatically.
    op.execute("UPDATE event_changes SET status='stale' WHERE status='pending'")
    op.create_table('dialog_flows',
        sa.Column('id', sa.String(32), primary_key=True),
        sa.Column('user_id', sa.BigInteger(), sa.ForeignKey('users.id',ondelete='CASCADE'), nullable=False),
        sa.Column('family_id', sa.Integer(), sa.ForeignKey('families.id',ondelete='CASCADE'), nullable=False),
        sa.Column('status', sa.String(32), nullable=False), sa.Column('active', sa.Boolean(), nullable=False),
        sa.Column('revision', sa.Integer(), nullable=False), sa.Column('payload', sa.JSON(), nullable=False),
        sa.Column('event_change_id', sa.Integer(), sa.ForeignKey('event_changes.id',ondelete='SET NULL'), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False))
    for col in ('user_id','event_change_id','expires_at'):
        op.create_index('ix_dialog_flows_'+col, 'dialog_flows', [col])
    op.create_index('uq_dialog_flows_active_user','dialog_flows',['user_id'],unique=True,postgresql_where=sa.text('active IS TRUE'))


def downgrade():
    op.drop_table('dialog_flows')
    op.drop_column('event_changes','expires_at')
    op.drop_column('event_changes','expected_version')
    op.drop_column('events','version')
