"""add dast_scans table

Revision ID: z9z9z9z9z9zb
Revises: z9z9z9z9z9za, m2g3r4a5t6e7
Create Date: 2026-12-05 14:00:00.000000

"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'z9z9z9z9z9zb'
down_revision = ('z9z9z9z9z9za', 'm2g3r4a5t6e7')
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table('dast_scans'):
        return
    op.create_table(
        'dast_scans',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('schedule_id', sa.Integer(), nullable=True),
        sa.Column('company_id', sa.Integer(), nullable=True),
        sa.Column('product_id', sa.Integer(), nullable=True),
        sa.Column('feature_id', sa.Integer(), nullable=True),
        sa.Column('environment_id', sa.Integer(), nullable=True),
        sa.Column('user_id', sa.Integer(), nullable=True),
        sa.Column('mode', sa.String(length=20), server_default='passive', nullable=False),
        sa.Column('status', sa.String(length=30), server_default='pending', nullable=False),
        sa.Column('target_urls', sa.JSON(), nullable=True),
        sa.Column('high_count', sa.Integer(), server_default='0', nullable=False),
        sa.Column('medium_count', sa.Integer(), server_default='0', nullable=False),
        sa.Column('low_count', sa.Integer(), server_default='0', nullable=False),
        sa.Column('info_count', sa.Integer(), server_default='0', nullable=False),
        sa.Column('total_alerts', sa.Integer(), server_default='0', nullable=False),
        sa.Column('alerts', sa.JSON(), nullable=True),
        sa.Column('error_message', sa.Text(), nullable=True),
        sa.Column('started_at', sa.DateTime(), nullable=True),
        sa.Column('completed_at', sa.DateTime(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['company_id'], ['companies.id']),
        sa.ForeignKeyConstraint(['schedule_id'], ['schedules.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_dast_scans_id'), 'dast_scans', ['id'], unique=False)
    op.create_index(op.f('ix_dast_scans_schedule_id'), 'dast_scans', ['schedule_id'], unique=False)
    op.create_index(op.f('ix_dast_scans_company_id'), 'dast_scans', ['company_id'], unique=False)
    op.create_index(op.f('ix_dast_scans_product_id'), 'dast_scans', ['product_id'], unique=False)
    op.create_index(op.f('ix_dast_scans_feature_id'), 'dast_scans', ['feature_id'], unique=False)
    op.create_index(op.f('ix_dast_scans_status'), 'dast_scans', ['status'], unique=False)


def downgrade():
    op.drop_index(op.f('ix_dast_scans_status'), table_name='dast_scans')
    op.drop_index(op.f('ix_dast_scans_feature_id'), table_name='dast_scans')
    op.drop_index(op.f('ix_dast_scans_product_id'), table_name='dast_scans')
    op.drop_index(op.f('ix_dast_scans_company_id'), table_name='dast_scans')
    op.drop_index(op.f('ix_dast_scans_schedule_id'), table_name='dast_scans')
    op.drop_index(op.f('ix_dast_scans_id'), table_name='dast_scans')
    op.drop_table('dast_scans')
