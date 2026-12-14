"""add source_handle to flow_edges

Revision ID: z9z9z9z9z9ze
Revises: z9z9z9z9z9zd
Create Date: 2026-12-14 16:00:00.000000

"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'z9z9z9z9z9ze'
down_revision = 'z9z9z9z9z9zd'
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table('flow_edges'):
        return
    existing_cols = {col['name'] for col in inspector.get_columns('flow_edges')}
    if 'source_handle' not in existing_cols:
        op.add_column(
            'flow_edges',
            sa.Column('source_handle', sa.String(length=50), nullable=True),
        )


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table('flow_edges'):
        return
    existing_cols = {col['name'] for col in inspector.get_columns('flow_edges')}
    if 'source_handle' in existing_cols:
        op.drop_column('flow_edges', 'source_handle')
