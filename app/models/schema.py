"""gw_output_schemas and the gateway call log."""

from __future__ import annotations

import uuid

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from .base import JSONVariant, TenantMixin, UUIDType, Base


class GwOutputSchema(TenantMixin, Base):
    """One revision of an output schema. Exactly one revision per schema_id is active."""

    __tablename__ = "gw_output_schemas"

    schema_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    json_schema: Mapped[dict] = mapped_column(JSONVariant, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft")
    changelog: Mapped[str | None] = mapped_column(Text, nullable=True)
    activated_at: Mapped[object | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("org_id", "schema_id", "version", name="uq_gw_output_schemas_schema_version"),
        CheckConstraint("status IN ('draft','active','retired')", name="ck_gw_output_schemas_status"),
        CheckConstraint("version >= 1", name="ck_gw_output_schemas_version"),
        # The database, not the service, is what guarantees "one active revision":
        # a second activation cannot slip in through a race.
        Index(
            "uq_gw_output_schemas_one_active",
            "org_id",
            "schema_id",
            unique=True,
            postgresql_where=text("status = 'active'"),
            sqlite_where=text("status = 'active'"),
        ),
    )


class GwCallLog(TenantMixin, Base):
    """What the gateway called with: the active schema revision is pinned here.

    AC4 asks that the schema version used is recorded on the call log; the draft the
    call produced inherits this row's `schema_version`.
    """

    __tablename__ = "gw_call_log"

    gw_request_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    feature_code: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    schema_id: Mapped[str] = mapped_column(String(64), nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False, default="accepted")
    note: Mapped[str | None] = mapped_column(String(200), nullable=True)


class GwDraft(TenantMixin, Base):
    """A draft produced by the call, pinned to the revision the call resolved.

    The version is copied from the call log, never re-resolved here: a draft that
    belongs to a call made before an activation must keep the revision that was in
    force when the model was asked, otherwise the review queue would judge yesterday's
    output with today's schema.
    """

    __tablename__ = "gw_drafts"

    gw_request_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("gw_call_log.gw_request_id", name="fk_gw_drafts_gw_request_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    schema_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    payload: Mapped[dict] = mapped_column(JSONVariant, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="valid")
    errors: Mapped[list | None] = mapped_column(JSONVariant, nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        CheckConstraint("status IN ('valid','invalid')", name="ck_gw_drafts_status"),
    )
