"""The gateway's side of the contract.

A feature route holds a `schema_id`, not a version. At call time the gateway resolves
the active revision (so an activation takes effect on the next call, without a deploy),
pins that version on the call log, and the draft produced from that call inherits the
pinned version — never the revision that happens to be active when the draft is stored.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import GwCallLog, GwDraft
from .registry import RegistryError, resolve_active, validate_instance, version_row


class DuplicateCall(RegistryError):
    code = "CALL_ALREADY_LOGGED"
    status = 409


class CallNotFound(RegistryError):
    code = "CALL_NOT_FOUND"
    status = 404


class DraftNotFound(RegistryError):
    code = "DRAFT_NOT_FOUND"
    status = 404


class DraftViolatesSchema(RegistryError):
    code = "DRAFT_SCHEMA_VIOLATION"
    status = 422


@dataclass(frozen=True)
class CallResolution:
    schema_id: str
    schema_version: int
    feature_code: str
    gw_request_id: str
    json_schema: dict
    call_log_id: str

    def as_dict(self) -> dict:
        return {
            "schema_id": self.schema_id,
            "schema_version": self.schema_version,
            "feature_code": self.feature_code,
            "gw_request_id": self.gw_request_id,
            "call_log_id": self.call_log_id,
        }


def resolve_for_call(
    session: Session,
    *,
    org_id: uuid.UUID,
    site_id: uuid.UUID,
    feature_code: str,
    schema_id: str,
    gw_request_id: str,
    actor: str = "gateway",
) -> CallResolution:
    existing = session.scalar(select(GwCallLog).where(GwCallLog.gw_request_id == gw_request_id))
    if existing is not None:
        raise DuplicateCall(
            "this gateway request id already resolved a schema",
            details={"gw_request_id": gw_request_id, "schema_version": existing.schema_version},
        )
    row = resolve_active(session, org_id=org_id, schema_id=schema_id)
    log = GwCallLog(
        org_id=org_id,
        site_id=site_id,
        gw_request_id=gw_request_id,
        feature_code=feature_code,
        schema_id=schema_id,
        schema_version=row.version,
        outcome="accepted",
        created_by=actor,
    )
    session.add(log)
    session.flush()
    return CallResolution(
        schema_id=schema_id,
        schema_version=row.version,
        feature_code=feature_code,
        gw_request_id=gw_request_id,
        json_schema=row.json_schema,
        call_log_id=str(log.id),
    )


def call_log_for(session: Session, gw_request_id: str, *, org_id: uuid.UUID | None = None) -> GwCallLog | None:
    row = session.scalar(select(GwCallLog).where(GwCallLog.gw_request_id == gw_request_id))
    if row is not None and org_id is not None and row.org_id != org_id:
        return None
    return row


def create_draft(
    session: Session,
    *,
    gw_request_id: str,
    payload: Any,
    note: str | None = None,
    actor: str = "gateway",
) -> tuple[GwDraft, list[dict]]:
    """Store the draft for a logged call, judged by the revision that call pinned."""
    call = call_log_for(session, gw_request_id)
    if call is None:
        raise CallNotFound("no call log for this request id", details={"gw_request_id": gw_request_id})
    schema_row = version_row(session, org_id=call.org_id, schema_id=call.schema_id, version=call.schema_version)
    errors = validate_instance(payload, schema_row.json_schema)
    draft = GwDraft(
        org_id=call.org_id,
        site_id=call.site_id,
        gw_request_id=call.gw_request_id,
        schema_id=call.schema_id,
        schema_version=call.schema_version,
        payload=payload,
        status="invalid" if errors else "valid",
        errors=errors or None,
        note=note,
        created_by=actor,
    )
    session.add(draft)
    session.flush()
    return draft, errors


def draft_for(session: Session, draft_id: uuid.UUID, *, org_id: uuid.UUID | None = None) -> GwDraft:
    row = session.get(GwDraft, draft_id)
    if row is None or row.deleted_at is not None or (org_id is not None and row.org_id != org_id):
        raise DraftNotFound("no such draft", details={"draft_id": str(draft_id)})
    return row


def drafts_for_call(session: Session, gw_request_id: str, *, org_id: uuid.UUID | None = None) -> list[GwDraft]:
    stmt = select(GwDraft).where(GwDraft.gw_request_id == gw_request_id, GwDraft.deleted_at.is_(None))
    if org_id is not None:
        stmt = stmt.where(GwDraft.org_id == org_id)
    return list(session.scalars(stmt.order_by(GwDraft.created_at)).all())
