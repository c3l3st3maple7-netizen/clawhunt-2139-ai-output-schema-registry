"""Schema registry: validate, store, activate, diff.

Three rules live here:

  * a schema is validated against the JSON Schema draft 2020-12 meta-schema before it
    is stored, and a rejection names where the schema itself is wrong;
  * `schema_id` is the platform-wide catalog key: `(schema_id, version)` is unique and
    activating a revision retires the previous active one in the same transaction. A
    partial unique index on `schema_id WHERE status = 'active'` makes a second active
    revision impossible at the database level, not only in this code;
  * concurrent activations of the same schema are serialised (a PostgreSQL advisory
    transaction lock, plus a retry for the unique index) instead of racing into a 500.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import jsonschema
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from .models import GwOutputSchema

META_SCHEMA_VERSION = "https://json-schema.org/draft/2020-12/schema"
ACTIVATION_ATTEMPTS = 3


class RegistryError(Exception):
    code = "REGISTRY_ERROR"
    status = 400

    def __init__(self, message: str, *, details: dict | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}


class SchemaDefinitionInvalid(RegistryError):
    """The submitted document is not a valid draft 2020-12 schema."""

    code = "SCHEMA_DEFINITION_INVALID"
    status = 400


class SchemaVersionConflict(RegistryError):
    code = "SCHEMA_VERSION_EXISTS"
    status = 409


class SchemaNotFound(RegistryError):
    code = "SCHEMA_NOT_FOUND"
    status = 404


class NoActiveSchema(RegistryError):
    code = "NO_ACTIVE_SCHEMA"
    status = 404


class ActivationConflict(RegistryError):
    """Two activations raced and the loser could not be serialised."""

    code = "ACTIVATION_CONFLICT"
    status = 409


class SchemaOwnedByAnotherOrg(RegistryError):
    """The catalog key exists and belongs to a different tenant."""

    code = "SCHEMA_OWNED_BY_ANOTHER_ORG"
    status = 409


def _pointer(parts) -> str:
    return "/" + "/".join(str(p) for p in parts) if parts else "/"


def _json_pointer(parts) -> str:
    """RFC 6901 pointer used when jsonschema does not supply its own json_path."""
    return "$" + "".join(f"/{str(p).replace('~', '~0').replace('/', '~1')}" for p in parts)


def validate_schema_document(document: Any) -> None:
    """Raise SchemaDefinitionInvalid with the location of the offending keyword."""
    if not isinstance(document, dict):
        raise SchemaDefinitionInvalid(
            "a schema must be a JSON object",
            details={
                "errors": [
                    {
                        "path": "/",
                        "pointer": "$",
                        "validator": "type",
                        "message": f"a schema document must be an object, got {type(document).__name__}",
                    }
                ]
            },
        )
    try:
        jsonschema.Draft202012Validator.check_schema(document)
    except jsonschema.exceptions.SchemaError as exc:
        path = list(exc.absolute_path)
        raise SchemaDefinitionInvalid(
            "the schema is not valid against the draft 2020-12 meta-schema",
            details={
                "errors": [
                    {
                        "path": _pointer(path),
                        "pointer": exc.json_path or _json_pointer(path),
                        "validator": str(exc.validator),
                        "message": exc.message,
                    }
                ]
            },
        ) from exc


def validate_instance(instance: Any, schema: dict) -> list[dict]:
    """Every way `instance` violates `schema`, each with its location; [] means valid."""
    validator = jsonschema.Draft202012Validator(schema)
    errors = []
    for error in sorted(validator.iter_errors(instance), key=lambda exc: list(exc.absolute_path)):
        path = list(error.absolute_path)
        errors.append(
            {
                "path": _pointer(path),
                "pointer": error.json_path or _json_pointer(path),
                "validator": str(error.validator),
                "message": error.message,
            }
        )
    return errors


def _required_fields(document: dict) -> list[str]:
    required = document.get("required") or []
    return sorted(str(name) for name in required if isinstance(name, str))


def _properties(document: dict) -> list[str]:
    return sorted((document.get("properties") or {}).keys())


def nested_required(document: dict, prefix: str = "") -> set[str]:
    """Required fields inside object properties, as dotted paths (`address.city`).

    Top-level `required` has its own pair of lists in the activation diff; this is the
    part a schema author changes without touching the top level, and it must not be
    invisible in the summary. Arrays of objects are not traversed: a path into an item
    is not a field of the instance.
    """
    found: set[str] = set()
    properties = document.get("properties") or {}
    if not isinstance(properties, dict):
        return found
    for name, child in properties.items():
        if not isinstance(child, dict):
            continue
        path = f"{prefix}{name}"
        for required in child.get("required") or []:
            if isinstance(required, str):
                found.add(f"{path}.{required}")
        found |= nested_required(child, path + ".")
    return found


@dataclass(frozen=True)
class RequiredDiff:
    base_version: int | None
    added: list[str]
    removed: list[str]
    unchanged: list[str]
    properties_added: list[str]
    properties_removed: list[str]
    nested_added: list[str]
    nested_removed: list[str]

    def as_dict(self) -> dict:
        return {
            "base_version": self.base_version,
            "required_added": self.added,
            "required_removed": self.removed,
            "required_unchanged": self.unchanged,
            "properties_added": self.properties_added,
            "properties_removed": self.properties_removed,
            "required_added_nested": self.nested_added,
            "required_removed_nested": self.nested_removed,
        }


def diff_required(new: dict, base: dict | None, *, base_version: int | None) -> RequiredDiff:
    new_required = set(_required_fields(new))
    base_required = set(_required_fields(base or {}))
    return RequiredDiff(
        base_version=base_version,
        added=sorted(new_required - base_required),
        removed=sorted(base_required - new_required),
        unchanged=sorted(new_required & base_required),
        properties_added=sorted(set(_properties(new)) - set(_properties(base or {}))),
        properties_removed=sorted(set(_properties(base or {})) - set(_properties(new))),
        nested_added=sorted(nested_required(new) - nested_required(base or {})),
        nested_removed=sorted(nested_required(base or {}) - nested_required(new)),
    )


def _row(session: Session, schema_id: str, version: int) -> GwOutputSchema | None:
    """One revision by catalog key. `schema_id` is platform-wide, not per tenant."""
    return session.scalar(
        select(GwOutputSchema).where(
            GwOutputSchema.schema_id == schema_id,
            GwOutputSchema.version == version,
            GwOutputSchema.deleted_at.is_(None),
        )
    )


def active_row(session: Session, schema_id: str, *, for_update: bool = False) -> GwOutputSchema | None:
    stmt = select(GwOutputSchema).where(
        GwOutputSchema.schema_id == schema_id,
        GwOutputSchema.status == "active",
        GwOutputSchema.deleted_at.is_(None),
    )
    if for_update:
        stmt = stmt.with_for_update()
    return session.scalar(stmt)


def next_version(session: Session, schema_id: str) -> int:
    highest = session.scalar(
        select(func.max(GwOutputSchema.version)).where(GwOutputSchema.schema_id == schema_id)
    )
    return int(highest or 0) + 1


def previous_version_row(session: Session, schema_id: str, version: int) -> GwOutputSchema | None:
    return session.scalar(
        select(GwOutputSchema)
        .where(
            GwOutputSchema.schema_id == schema_id,
            GwOutputSchema.version < version,
            GwOutputSchema.deleted_at.is_(None),
        )
        .order_by(GwOutputSchema.version.desc())
        .limit(1)
    )


def create_version(
    session: Session,
    *,
    org_id: uuid.UUID,
    site_id: uuid.UUID,
    schema_id: str,
    json_schema: Any,
    version: int | None = None,
    changelog: str | None = None,
    actor: str = "system",
) -> tuple[GwOutputSchema, RequiredDiff]:
    validate_schema_document(json_schema)
    explicit_version = version is not None
    # Version allocation is serialised per schema on PostgreSQL, so concurrent creates
    # cannot both compute the same "next" number and one lose with a spurious 409.
    _lock_schema(session, schema_id)
    owner = session.scalar(
        select(GwOutputSchema.org_id)
        .where(GwOutputSchema.schema_id == schema_id, GwOutputSchema.deleted_at.is_(None))
        .limit(1)
    )
    if owner is not None and owner != org_id:
        raise SchemaOwnedByAnotherOrg(
            f"{schema_id} belongs to another tenant", details={"schema_id": schema_id}
        )

    for attempt in range(2):
        version = version if explicit_version else next_version(session, schema_id)
        existing = _row(session, schema_id, version)
        if existing is not None:
            raise SchemaVersionConflict(
                f"{schema_id} v{version} already exists",
                details={"schema_id": schema_id, "version": version, "owner_org_id": str(existing.org_id)},
            )
        base = previous_version_row(session, schema_id, version)
        diff = diff_required(json_schema, base.json_schema if base else None, base_version=base.version if base else None)
        row = GwOutputSchema(
            org_id=org_id,
            site_id=site_id,
            schema_id=schema_id,
            version=version,
            json_schema=json_schema,
            status="draft",
            changelog=changelog,
            created_by=actor,
        )
        try:
            # A savepoint: losing a race for the number must not throw away the
            # caller's transaction, only this insert.
            with session.begin_nested():
                session.add(row)
                session.flush()
        except IntegrityError:
            if explicit_version or attempt == 1:
                raise SchemaVersionConflict(
                    f"{schema_id} v{version} was created concurrently",
                    details={"schema_id": schema_id, "version": version},
                ) from None
            continue
        return row, diff
    raise SchemaVersionConflict(f"{schema_id} could not allocate a version", details={"schema_id": schema_id})


def _lock_schema(session: Session, schema_id: str) -> None:
    """Serialise activations of one schema on PostgreSQL.

    The advisory lock is held until the surrounding transaction ends, so two
    concurrent activations queue up instead of both retiring the same row and one
    hitting the partial unique index.
    """
    if session.get_bind().dialect.name == "postgresql":
        session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
            {"key": f"gw_output_schemas:{schema_id}"},
        )


def _activate_once(
    session: Session, *, org_id: uuid.UUID, schema_id: str, version: int, actor: str
) -> dict:
    _lock_schema(session, schema_id)
    target = _row(session, schema_id, version)
    # The catalog key is platform-wide but a revision is owned by the org that wrote
    # it: another tenant cannot activate it, and is not told that it exists.
    if target is None or target.org_id != org_id:
        raise SchemaNotFound(
            f"{schema_id} v{version} does not exist", details={"schema_id": schema_id, "version": version}
        )
    # Retire every other active row, including one that was soft-deleted while it was
    # active: such a row still occupies the partial unique index, so leaving it alone
    # would make the next activation collide with a hidden row. The first non-deleted
    # one is what the response reports as `retired_version`.
    others = session.scalars(
        select(GwOutputSchema)
        .where(
            GwOutputSchema.schema_id == schema_id,
            GwOutputSchema.status == "active",
            GwOutputSchema.id != target.id,
        )
        .with_for_update()
    ).all()
    retired = None
    for row in others:
        row.status = "retired"
        if row.deleted_at is None and retired is None:
            retired = row.version
    if others:
        # Flush the retirement before the activation: the partial unique index allows
        # one active row per schema, and the database checks it on every statement.
        session.flush()
    target.status = "active"
    target.activated_at = datetime.now(timezone.utc)
    target.updated_at = datetime.now(timezone.utc)
    target.created_by = target.created_by or actor
    session.flush()

    base = previous_version_row(session, schema_id, version)
    diff = diff_required(target.json_schema, base.json_schema if base else None, base_version=base.version if base else None)
    return {
        "schema_id": schema_id,
        "version": version,
        "status": target.status,
        "retired_version": retired,
        "activated_at": target.activated_at.isoformat(),
        "diff": diff.as_dict(),
    }


def activate(
    session: Session, *, org_id: uuid.UUID, schema_id: str, version: int, actor: str = "system"
) -> dict:
    for attempt in range(ACTIVATION_ATTEMPTS):
        try:
            return _activate_once(session, org_id=org_id, schema_id=schema_id, version=version, actor=actor)
        except IntegrityError as exc:
            # Another activation slipped past the advisory lock (a replica that does
            # not support it, or SQLite): undo this attempt and let the next one see
            # the winner's row. Nothing else was written by this request.
            session.rollback()
            if attempt == ACTIVATION_ATTEMPTS - 1:
                raise ActivationConflict(
                    "another activation of this schema committed first; retry",
                    details={"schema_id": schema_id, "version": version, "reason": str(exc.__class__.__name__)},
                ) from exc
        except OperationalError as exc:
            # Lock/deadlock/serialisation failures are races and worth a retry; a lost
            # connection is not, and must not be disguised as a 409.
            message = str(exc).lower()
            if not any(word in message for word in ("locked", "deadlock", "serializ", "concurrent")):
                raise
            session.rollback()
            if attempt == ACTIVATION_ATTEMPTS - 1:
                raise ActivationConflict(
                    "another activation of this schema committed first; retry",
                    details={"schema_id": schema_id, "version": version, "reason": str(exc.__class__.__name__)},
                ) from exc
    raise ActivationConflict(
        "another activation of this schema committed first; retry",
        details={"schema_id": schema_id, "version": version},
    )


def list_versions(
    session: Session, *, org_id: uuid.UUID, schema_id: str | None = None, status: str | None = None
) -> list[GwOutputSchema]:
    stmt = select(GwOutputSchema).where(
        GwOutputSchema.org_id == org_id, GwOutputSchema.deleted_at.is_(None)
    )
    if schema_id:
        stmt = stmt.where(GwOutputSchema.schema_id == schema_id)
    if status:
        stmt = stmt.where(GwOutputSchema.status == status)
    return list(session.scalars(stmt.order_by(GwOutputSchema.schema_id, GwOutputSchema.version)).all())


def list_versions_all(
    session: Session, *, schema_id: str | None = None, status: str | None = None
) -> list[GwOutputSchema]:
    """Service-level listing used by the gateway console, which spans tenants."""
    stmt = select(GwOutputSchema).where(GwOutputSchema.deleted_at.is_(None))
    if schema_id:
        stmt = stmt.where(GwOutputSchema.schema_id == schema_id)
    if status:
        stmt = stmt.where(GwOutputSchema.status == status)
    return list(
        session.scalars(stmt.order_by(GwOutputSchema.org_id, GwOutputSchema.schema_id, GwOutputSchema.version)).all()
    )


def resolve_active(session: Session, *, schema_id: str) -> GwOutputSchema:
    """The active revision of the catalog key, resolved at call time."""
    row = active_row(session, schema_id)
    if row is None:
        raise NoActiveSchema(
            f"{schema_id} has no active revision", details={"schema_id": schema_id}
        )
    return row


def version_row(session: Session, *, schema_id: str, version: int) -> GwOutputSchema:
    row = _row(session, schema_id, version)
    if row is None:
        raise SchemaNotFound(
            f"{schema_id} v{version} does not exist", details={"schema_id": schema_id, "version": version}
        )
    return row
