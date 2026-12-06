"""add scan_metrics column to dast_scans

Revision ID: z9z9z9z9z9zc
Revises: z9z9z9z9z9zb
Create Date: 2026-12-05 17:10:00.000000

"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'z9z9z9z9z9zc'
down_revision = 'z9z9z9z9z9zb'
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table('dast_scans'):
        return
    existing_cols = {col['name'] for col in inspector.get_columns('dast_scans')}
    if 'scan_metrics' not in existing_cols:
        op.add_column('dast_scans', sa.Column('scan_metrics', sa.JSON(), nullable=True))


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table('dast_scans'):
        return
    existing_cols = {col['name'] for col in inspector.get_columns('dast_scans')}
    if 'scan_metrics' in existing_cols:
        op.drop_column('dast_scans', 'scan_metrics')
