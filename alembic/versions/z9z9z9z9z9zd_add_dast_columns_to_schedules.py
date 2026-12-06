"""add dast_enabled and dast_mode columns to schedules

Revision ID: z9z9z9z9z9zd
Revises: z9z9z9z9z9zc
Create Date: 2026-12-05 19:35:00.000000

"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'z9z9z9z9z9zd'
down_revision = 'z9z9z9z9z9zc'
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table('schedules'):
        return
    existing_cols = {col['name'] for col in inspector.get_columns('schedules')}
    if 'dast_enabled' not in existing_cols:
        op.add_column(
            'schedules',
            sa.Column('dast_enabled', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        )
    if 'dast_mode' not in existing_cols:
        op.add_column(
            'schedules',
            sa.Column('dast_mode', sa.String(length=20), server_default='passive', nullable=True),
        )


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table('schedules'):
        return
    existing_cols = {col['name'] for col in inspector.get_columns('schedules')}
    if 'dast_mode' in existing_cols:
        op.drop_column('schedules', 'dast_mode')
    if 'dast_enabled' in existing_cols:
        op.drop_column('schedules', 'dast_enabled')
