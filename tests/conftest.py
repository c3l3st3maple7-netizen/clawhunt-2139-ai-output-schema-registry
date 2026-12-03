from __future__ import annotations

import os
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.api import create_app
from app.config import ServiceCredential, Settings
from app.db import build_engine
from app.models import Base

SERVICE_NAME = "gateway"
SERVICE_TOKEN = "t0ken-for-tests-only"
ADMIN_NAME = "gw-admin"
ADMIN_TOKEN = "t0ken-admin-for-tests-only"
HEADERS = {"X-Service-Name": SERVICE_NAME, "X-Service-Token": SERVICE_TOKEN}
ADMIN_HEADERS = {"X-Service-Name": ADMIN_NAME, "X-Service-Token": ADMIN_TOKEN}
ORG = uuid.UUID("55555555-5555-4555-8555-555555555555")
SITE = uuid.UUID("66666666-6666-4666-8666-666666666666")
OTHER_ORG = uuid.UUID("77777777-7777-4777-8777-777777777777")

#: Set TEST_DATABASE_URL to run the whole suite against a real server, e.g.
#:   TEST_DATABASE_URL=postgresql+psycopg://postgres@127.0.0.1:5432/poc2139
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")

V1 = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "additionalProperties": False,
    "required": ["title", "agenda"],
    "properties": {
        "title": {"type": "string", "minLength": 2},
        "agenda": {"type": "array", "items": {"type": "string"}},
    },
}

V2 = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "additionalProperties": False,
    "required": ["title", "venue", "start_date"],
    "properties": {
        "title": {"type": "string", "minLength": 2},
        "venue": {"type": "string"},
        "start_date": {"type": "string", "format": "date"},
    },
}

V1_PAYLOAD = {"title": "Quarterly partner briefing", "agenda": ["welcome", "roadmap"]}
V2_PAYLOAD = {"title": "Quarterly partner briefing", "venue": "Hall B", "start_date": "2026-03-12"}


@pytest.fixture()
def settings() -> Settings:
    return Settings(
        database_url="sqlite://",
        service_credentials={
            SERVICE_NAME: ServiceCredential(SERVICE_NAME, SERVICE_TOKEN, ("gateway_service",)),
            ADMIN_NAME: ServiceCredential(ADMIN_NAME, ADMIN_TOKEN, ("gateway_admin",)),
        },
        admin_roles=("gateway_admin",),
    )


@pytest.fixture()
def engine(settings):
    if TEST_DATABASE_URL:
        eng = build_engine(TEST_DATABASE_URL)
        Base.metadata.drop_all(eng)
        Base.metadata.create_all(eng)
        yield eng
        Base.metadata.drop_all(eng)
        eng.dispose()
        return
    eng = build_engine("sqlite://")
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture()
def session(engine):
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)
    s = factory()
    yield s
    s.close()


@pytest.fixture()
def client(settings, engine):
    app = create_app(settings=settings, engine=engine)
    with TestClient(app) as c:
        yield c


_UNSET = object()


def body(schema_id="ops.event_plan", json_schema=_UNSET, **overrides):
    payload = {
        "org_id": str(ORG),
        "site_id": str(SITE),
        "schema_id": schema_id,
        "json_schema": V1 if json_schema is _UNSET else json_schema,
        "changelog": "fixture",
    }
    payload.update(
        {
            key: (str(value) if key in ("org_id", "site_id") and value is not None else value)
            for key, value in overrides.items()
        }
    )
    return payload


def create(client, json_schema=None, schema_id="ops.event_plan", **overrides):
    response = client.post("/api/gw/schemas", json=body(schema_id=schema_id, json_schema=json_schema, **overrides), headers=ADMIN_HEADERS)
    assert response.status_code == 201, response.text
    return response.json()


def activate(client, version: int, schema_id="ops.event_plan", org_id=ORG):
    return client.post(
        f"/api/gw/schemas/{schema_id}/versions/{version}/activate",
        params={"org_id": str(org_id)},
        headers=ADMIN_HEADERS,
    )


def call(client, gw_request_id="gw-req-1", schema_id="ops.event_plan", org_id=ORG, headers=None):
    return client.post(
        "/api/gw/calls",
        json={
            "org_id": str(org_id),
            "site_id": str(SITE),
            "feature_code": schema_id,
            "schema_id": schema_id,
            "gw_request_id": gw_request_id,
        },
        headers=headers or HEADERS,
    )
