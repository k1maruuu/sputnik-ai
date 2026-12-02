"""Durable textbook indexing and metadata; preserve legacy vectors."""
from alembic import op
import sqlalchemy as sa

revision = '0009'
down_revision = '0008'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('documents',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('family_id', sa.Integer(), sa.ForeignKey('families.id', ondelete='CASCADE'), nullable=False),
        sa.Column('uploader_id', sa.BigInteger(), sa.ForeignKey('users.id', ondelete='CASCADE')),
        sa.Column('title', sa.Text(), nullable=False),
        sa.Column('sha256', sa.String(64)),
        sa.Column('subject', sa.String(100)),
        sa.Column('grade', sa.Integer()),
        sa.Column('model', sa.Text()),
        sa.Column('status', sa.String(10), nullable=False),
        sa.Column('pending_chunks', sa.JSON()),
        sa.Column('chunk_count', sa.Integer(), nullable=False),
        sa.Column('indexed_count', sa.Integer(), nullable=False),
        sa.Column('attempts', sa.Integer(), nullable=False),
        sa.Column('error', sa.Text()),
        sa.Column('next_attempt_at', sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint('family_id', 'sha256', name='uq_documents_family_sha256'),
        sa.CheckConstraint("status IN ('pending','indexing','ready','failed')", name='ck_documents_status'),
        sa.CheckConstraint('grade IS NULL OR grade BETWEEN 1 AND 11', name='ck_documents_grade'))
    op.create_index('ix_documents_family_id', 'documents', ['family_id'])
    op.add_column('document_chunks', sa.Column('document_id', sa.Integer()))
    # Old uploads lack a hash and upload ID. Group by the best available identity.
    op.execute('''INSERT INTO documents (family_id,uploader_id,title,status,chunk_count,indexed_count,attempts,next_attempt_at)
        SELECT family_id,uploader_id,title,'ready',COUNT(*),COUNT(*),0,now()
        FROM document_chunks GROUP BY family_id,uploader_id,title''')
    op.execute('''UPDATE document_chunks AS c SET document_id=d.id FROM documents AS d
        WHERE c.family_id=d.family_id AND c.uploader_id IS NOT DISTINCT FROM d.uploader_id AND c.title=d.title''')
    op.alter_column('document_chunks', 'document_id', nullable=False)
    op.create_foreign_key('fk_document_chunks_document', 'document_chunks', 'documents', ['document_id'], ['id'], ondelete='CASCADE')
    op.create_index('ix_document_chunks_document_id', 'document_chunks', ['document_id'])


def downgrade():
    # Never expose incomplete indexing results to the old retrieval code.
    op.execute("DELETE FROM documents WHERE status <> 'ready'")
    op.drop_index('ix_document_chunks_document_id', table_name='document_chunks')
    op.drop_constraint('fk_document_chunks_document', 'document_chunks', type_='foreignkey')
    op.drop_column('document_chunks', 'document_id')
    op.drop_table('documents')
