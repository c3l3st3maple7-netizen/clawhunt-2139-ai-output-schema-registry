"""gw_drafts: the draft a call produced, pinned to the revision that call used

Revision ID: 213900a1b2c4
Revises: 213900a1b2c3
Create Date: 2026-12-03 10:40:00.000000
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import Text
from sqlalchemy.dialects import postgresql
from app.models import GUID

revision = '213900a1b2c4'
down_revision = '213900a1b2c3'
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
        'gw_drafts',
        *_unified(),
        sa.Column('gw_request_id', sa.String(length=64), nullable=False),
        sa.Column('schema_id', sa.String(length=64), nullable=False),
        sa.Column('schema_version', sa.Integer(), nullable=False),
        sa.Column('payload', JSONV, nullable=False),
        sa.Column('status', sa.String(length=16), nullable=False),
        sa.Column('errors', JSONV, nullable=True),
        sa.Column('note', sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint('id'),
        sa.ForeignKeyConstraint(
            ['gw_request_id'], ['gw_call_log.gw_request_id'], name='fk_gw_drafts_gw_request_id', ondelete='RESTRICT'
        ),
        sa.CheckConstraint("status IN ('valid','invalid')", name='ck_gw_drafts_status'),
    )
    op.create_index('ix_gw_drafts_org_id', 'gw_drafts', ['org_id'])
    op.create_index('ix_gw_drafts_gw_request_id', 'gw_drafts', ['gw_request_id'])
    op.create_index('ix_gw_drafts_schema_id', 'gw_drafts', ['schema_id'])


def downgrade() -> None:
    op.drop_index('ix_gw_drafts_schema_id', table_name='gw_drafts')
    op.drop_index('ix_gw_drafts_gw_request_id', table_name='gw_drafts')
    op.drop_index('ix_gw_drafts_org_id', table_name='gw_drafts')
    op.drop_table('gw_drafts')
