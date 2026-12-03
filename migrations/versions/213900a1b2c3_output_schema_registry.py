"""gw_output_schemas + gw_call_log

Revision ID: 213900a1b2c3
Revises:
Create Date: 2026-12-01 11:40:00.000000
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import Text
from sqlalchemy.dialects import postgresql
from app.models import GUID

revision = '213900a1b2c3'
down_revision = None
branch_labels = None
depends_on = None

JSONV = sa.JSON().with_variant(postgresql.JSONB(astext_type=Text()), 'postgresql')


def _unified():
    return [
        sa.Column('id', GUID(), nullable=False),
        sa.Column('org_id', GUID(), nullable=False),
        sa.Column('site_id', GUID(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('created_by', sa.String(length=64), server_default=sa.text("'system'"), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('deleted_at', sa.DateTime(timezone=True), nullable=True),
    ]


def upgrade() -> None:
    op.create_table(
        'gw_output_schemas',
        *_unified(),
        sa.Column('schema_id', sa.String(length=64), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('json_schema', JSONV, nullable=False),
        sa.Column('status', sa.String(length=16), nullable=False),
        sa.Column('changelog', sa.Text(), nullable=True),
        sa.Column('activated_at', sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('org_id', 'schema_id', 'version', name='uq_gw_output_schemas_schema_version'),
        sa.CheckConstraint("status IN ('draft','active','retired')", name='ck_gw_output_schemas_status'),
        sa.CheckConstraint('version >= 1', name='ck_gw_output_schemas_version'),
    )
    op.create_index('ix_gw_output_schemas_org_id', 'gw_output_schemas', ['org_id'])
    op.create_index('ix_gw_output_schemas_schema_id', 'gw_output_schemas', ['schema_id'])
    # One active revision per schema_id, enforced by the database.
    op.create_index(
        'uq_gw_output_schemas_one_active',
        'gw_output_schemas',
        ['org_id', 'schema_id'],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
        sqlite_where=sa.text("status = 'active'"),
    )

    op.create_table(
        'gw_call_log',
        *_unified(),
        sa.Column('gw_request_id', sa.String(length=64), nullable=False),
        sa.Column('feature_code', sa.String(length=64), nullable=False),
        sa.Column('schema_id', sa.String(length=64), nullable=False),
        sa.Column('schema_version', sa.Integer(), nullable=False),
        sa.Column('outcome', sa.String(length=16), nullable=False),
        sa.Column('note', sa.String(length=200), nullable=True),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('gw_request_id', name='uq_gw_call_log_gw_request_id'),
    )
    op.create_index('ix_gw_call_log_org_id', 'gw_call_log', ['org_id'])
    op.create_index('ix_gw_call_log_feature_code', 'gw_call_log', ['feature_code'])


def downgrade() -> None:
    op.drop_index('ix_gw_call_log_feature_code', table_name='gw_call_log')
    op.drop_index('ix_gw_call_log_org_id', table_name='gw_call_log')
    op.drop_table('gw_call_log')
    op.drop_index('uq_gw_output_schemas_one_active', table_name='gw_output_schemas')
    op.drop_index('ix_gw_output_schemas_schema_id', table_name='gw_output_schemas')
    op.drop_index('ix_gw_output_schemas_org_id', table_name='gw_output_schemas')
    op.drop_table('gw_output_schemas')
