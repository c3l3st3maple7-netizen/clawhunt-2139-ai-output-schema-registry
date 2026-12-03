"""Shared conventions: GUID type, tenant fields, timestamps.

Platform conventions honoured here:
  * business tables carry id(UUID), org_id, site_id, created_at, created_by,
    updated_at, deleted_at (soft delete);
  * JSON payloads use JSONB on PostgreSQL and JSON on SQLite, so the reviewer can
    run everything without a database server;
  * no secret ever comes from code - the service credentials and the schema
    registry path are read from environment variables only.
"""

from __future__ import annotations

import uuid

from sqlalchemy import JSON, DateTime, String, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import TypeDecorator

JSONVariant = JSON().with_variant(JSONB, "postgresql")


class GUID(TypeDecorator):
    """Native UUID on PostgreSQL, 36-character text on SQLite; uuid.UUID in Python."""

    impl = String(36)
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name == "postgresql":
            return dialect.type_descriptor(PGUUID(as_uuid=True))
        return dialect.type_descriptor(String(36))

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        return value if dialect.name == "postgresql" else str(value)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


UUIDType = GUID()

SCHEMA_STATUSES = ("draft", "active", "retired")


class Base(DeclarativeBase):
    pass


def utcnow():
    """Timezone-aware UTC now; SQLite hands back naive values, callers use this."""
    from datetime import datetime, timezone

    return datetime.now(timezone.utc)


class TenantMixin:
    """The seven columns every business table carries."""

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(UUIDType, index=True)
    site_id: Mapped[uuid.UUID] = mapped_column(UUIDType)
    created_at: Mapped[object] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now()
    )
    created_by: Mapped[str] = mapped_column(String(64), server_default=text("'system'"))
    updated_at: Mapped[object] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now(), onupdate=utcnow
    )
    deleted_at: Mapped[object | None] = mapped_column(DateTime(timezone=True), nullable=True)

    UNIFIED_FIELDS = ("id", "org_id", "site_id", "created_at", "created_by", "updated_at", "deleted_at")
