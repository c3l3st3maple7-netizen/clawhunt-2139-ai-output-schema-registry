"""Registry API.

    POST /api/gw/schemas                                    new revision (validated, draft)
    POST /api/gw/schemas/{schema_id}/versions/{v}/activate  activate, retire the old one
    GET  /api/gw/schemas?org_id=&schema_id=                 list revisions
    POST /api/gw/calls                                      resolve the active revision for a call
    GET  /api/gw/calls/{gw_request_id}                      the call log row
    POST /api/gw/calls/{gw_request_id}/drafts               store the draft, pinned to that call
    GET  /api/gw/calls/{gw_request_id}/drafts               drafts of one call
    GET  /api/gw/drafts/{draft_id}                          one draft

Writes need a credential issued with an admin role (S2-IAM stand-in, see README);
reads need any gateway service credential.
"""

import uuid
from datetime import timezone
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from . import gateway, registry
from .config import ServiceCredential, Settings
from .db import build_engine, session_factory
from .models import GwDraft, GwOutputSchema


class Unauthenticated(Exception):
    status = 401


class Forbidden(Exception):
    status = 403


class SchemaBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    org_id: uuid.UUID
    site_id: uuid.UUID
    schema_id: str = Field(min_length=1, max_length=64)
    version: int | None = Field(default=None, ge=1)
    # `Any`, not `dict`: a document that is not an object must reach the registry so it
    # is refused with 400 and a location, not swallowed by request validation as 422.
    json_schema: Any
    changelog: str | None = Field(default=None, max_length=2000)


class CallBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    org_id: uuid.UUID
    site_id: uuid.UUID
    feature_code: str = Field(min_length=1, max_length=64)
    schema_id: str = Field(min_length=1, max_length=64)
    gw_request_id: str = Field(min_length=1, max_length=64)


class DraftBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    payload: Any
    note: str | None = Field(default=None, max_length=1000)


def _error(status: int, code: str, message: str, details: dict | None = None) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message, "details": details or {}}})


def _iso(value) -> str | None:
    """One timestamp shape across SQLite (naive) and PostgreSQL (aware)."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def schema_view(row: GwOutputSchema) -> dict:
    document = row.json_schema if isinstance(row.json_schema, dict) else {}
    return {
        "schema_id": row.schema_id,
        "version": row.version,
        "status": row.status,
        "changelog": row.changelog,
        "required": sorted(document.get("required") or []),
        "properties": sorted((document.get("properties") or {}).keys()),
        "created_at": _iso(row.created_at),
        "created_by": row.created_by,
        "activated_at": _iso(row.activated_at),
    }


def draft_view(row: GwDraft) -> dict:
    return {
        "draft_id": str(row.id),
        "gw_request_id": row.gw_request_id,
        "schema_id": row.schema_id,
        "schema_version": row.schema_version,
        "status": row.status,
        "errors": row.errors or [],
        "payload": row.payload,
        "created_at": _iso(row.created_at),
        "created_by": row.created_by,
    }


def create_app(*, settings: Settings | None = None, database_url: str | None = None, engine=None) -> FastAPI:
    settings = settings or Settings.from_env()
    engine = engine if engine is not None else build_engine(database_url or settings.database_url)
    SessionLocal = session_factory(engine)

    app = FastAPI(
        title="Gateway output schema registry (S5-GW-021 PoC)",
        version="1.1.0",
        description=(
            "Versioned JSON Schema registry for AI output: draft 2020-12 meta-schema validation, "
            "one active revision per schema, required-field diff on activation, and a call log / "
            "draft pair that pins the revision each model call actually used."
        ),
    )
    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = SessionLocal

    def get_session():
        session = SessionLocal()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def require_service(
        x_service_name: Annotated[str | None, Header()] = None,
        x_service_token: Annotated[str | None, Header()] = None,
    ) -> ServiceCredential:
        credential = settings.authenticate(x_service_name, x_service_token)
        if credential is None:
            raise Unauthenticated("service credential rejected")
        return credential

    def require_admin(
        credential: Annotated[ServiceCredential, Depends(require_service)],
        x_actor_id: Annotated[str | None, Header()] = None,
    ) -> str:
        if not credential.has_any_role(settings.admin_roles):
            raise Forbidden(f"credential {credential.name!r} was not issued a role that may write schemas")
        return (x_actor_id or credential.name)[:64]

    @app.exception_handler(Unauthenticated)
    async def _unauth(_request: Request, exc: Unauthenticated):
        return _error(401, "UNAUTHENTICATED", str(exc))

    @app.exception_handler(Forbidden)
    async def _forbidden(_request: Request, exc: Forbidden):
        return _error(403, "FORBIDDEN", str(exc))

    @app.exception_handler(registry.RegistryError)
    async def _registry(_request: Request, exc: registry.RegistryError):
        return _error(exc.status, exc.code, exc.message, exc.details)

    @app.exception_handler(RequestValidationError)
    async def _request_invalid(_request: Request, exc: RequestValidationError):
        return _error(
            400,
            "REQUEST_INVALID",
            "the request body or query is not valid",
            {"errors": [{"path": "/" + "/".join(str(p) for p in err.get("loc", ())), "message": err.get("msg", "")} for err in exc.errors()]},
        )

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    @app.post("/api/gw/schemas", status_code=201)
    def create_schema(
        body: SchemaBody,
        actor: Annotated[str, Depends(require_admin)],
        session: Annotated[Session, Depends(get_session)],
    ):
        row, diff = registry.create_version(
            session,
            org_id=body.org_id,
            site_id=body.site_id,
            schema_id=body.schema_id,
            json_schema=body.json_schema,
            version=body.version,
            changelog=body.changelog,
            actor=actor,
        )
        return {"schema": schema_view(row), "diff": diff.as_dict()}

    @app.post("/api/gw/schemas/{schema_id}/versions/{version}/activate")
    def activate_version(
        schema_id: str,
        version: int,
        org_id: uuid.UUID,
        actor: Annotated[str, Depends(require_admin)],
        session: Annotated[Session, Depends(get_session)],
    ):
        return registry.activate(session, org_id=org_id, schema_id=schema_id, version=version, actor=actor)

    @app.get("/api/gw/schemas")
    def list_schemas(
        _service: Annotated[ServiceCredential, Depends(require_service)],
        session: Annotated[Session, Depends(get_session)],
        org_id: uuid.UUID | None = None,
        schema_id: str | None = None,
        status: str | None = Query(default=None, pattern="^(draft|active|retired)$"),
    ):
        if org_id is None:
            # Service-level listing across tenants; a tenant-scoped call passes org_id.
            rows = registry.list_versions_all(session, schema_id=schema_id, status=status)
        else:
            rows = registry.list_versions(session, org_id=org_id, schema_id=schema_id, status=status)
        return {"items": [schema_view(row) for row in rows]}

    @app.post("/api/gw/calls")
    def resolve_call(
        body: CallBody,
        credential: Annotated[ServiceCredential, Depends(require_service)],
        session: Annotated[Session, Depends(get_session)],
    ):
        resolution = gateway.resolve_for_call(
            session,
            org_id=body.org_id,
            site_id=body.site_id,
            feature_code=body.feature_code,
            schema_id=body.schema_id,
            gw_request_id=body.gw_request_id,
            actor=credential.name,
        )
        return {**resolution.as_dict(), "json_schema": resolution.json_schema}

    @app.get("/api/gw/calls/{gw_request_id}")
    def read_call(
        gw_request_id: str,
        _service: Annotated[ServiceCredential, Depends(require_service)],
        session: Annotated[Session, Depends(get_session)],
        org_id: uuid.UUID | None = None,
    ):
        row = gateway.call_log_for(session, gw_request_id, org_id=org_id)
        if row is None:
            return _error(404, "CALL_NOT_FOUND", "no call log for this request id")
        return {
            "gw_request_id": row.gw_request_id,
            "org_id": str(row.org_id),
            "feature_code": row.feature_code,
            "schema_id": row.schema_id,
            "schema_version": row.schema_version,
            "outcome": row.outcome,
        }

    @app.post("/api/gw/calls/{gw_request_id}/drafts", status_code=201)
    def create_draft(
        gw_request_id: str,
        body: DraftBody,
        credential: Annotated[ServiceCredential, Depends(require_service)],
        session: Annotated[Session, Depends(get_session)],
    ):
        draft, errors = gateway.create_draft(
            session,
            gw_request_id=gw_request_id,
            payload=body.payload,
            note=body.note,
            actor=credential.name,
        )
        if errors:
            return JSONResponse(
                status_code=422,
                content={
                    "error": {
                        "code": "DRAFT_SCHEMA_VIOLATION",
                        "message": f"the draft does not satisfy {draft.schema_id} v{draft.schema_version}",
                        "details": {
                            "draft_id": str(draft.id),
                            "schema_id": draft.schema_id,
                            "schema_version": draft.schema_version,
                            "errors": errors,
                        },
                    },
                    "draft": draft_view(draft),
                },
            )
        return draft_view(draft)

    @app.get("/api/gw/calls/{gw_request_id}/drafts")
    def list_drafts(
        gw_request_id: str,
        _service: Annotated[ServiceCredential, Depends(require_service)],
        session: Annotated[Session, Depends(get_session)],
        org_id: uuid.UUID | None = None,
    ):
        rows = gateway.drafts_for_call(session, gw_request_id, org_id=org_id)
        return {"items": [draft_view(row) for row in rows]}

    @app.get("/api/gw/drafts/{draft_id}")
    def read_draft(
        draft_id: uuid.UUID,
        _service: Annotated[ServiceCredential, Depends(require_service)],
        session: Annotated[Session, Depends(get_session)],
        org_id: uuid.UUID | None = None,
    ):
        return draft_view(gateway.draft_for(session, draft_id, org_id=org_id))

    return app


app = create_app()
