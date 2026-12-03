"""Durable agent request and operation receipts."""
from alembic import op
import sqlalchemy as sa

revision = '0002'
down_revision = '0001'
branch_labels = None
depends_on = None

def upgrade():
    op.create_table('agent_requests',
        sa.Column('id', sa.String(64), primary_key=True),
        sa.Column('user_id', sa.BigInteger(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('family_id', sa.Integer(), sa.ForeignKey('families.id', ondelete='CASCADE'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('status', sa.String(20), nullable=False),
        sa.Column('answer', sa.Text(), nullable=True),
        sa.Column('trace', sa.JSON(), nullable=False))
    op.create_index('ix_agent_requests_user_id', 'agent_requests', ['user_id'])
    op.create_index('ix_agent_requests_created_at', 'agent_requests', ['created_at'])
    op.create_table('agent_operations',
        sa.Column('id', sa.String(64), primary_key=True),
        sa.Column('request_id', sa.String(64), sa.ForeignKey('agent_requests.id', ondelete='CASCADE'), nullable=False),
        sa.Column('tool', sa.String(80), nullable=False),
        sa.Column('result', sa.JSON(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False))
    op.create_index('ix_agent_operations_request_id', 'agent_operations', ['request_id'])

def downgrade():
    op.drop_table('agent_operations')
    op.drop_table('agent_requests')
