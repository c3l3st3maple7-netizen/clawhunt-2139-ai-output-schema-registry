"""Adversarial pass: malformed documents, diff corners, soft delete, RBAC, concurrency."""

from __future__ import annotations

import threading
import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from app.api import create_app
from app.config import ServiceCredential, Settings
from app.models import GwDraft, GwOutputSchema
from tests.conftest import (
    ADMIN_HEADERS,
    ADMIN_NAME,
    ADMIN_TOKEN,
    HEADERS,
    ORG,
    OTHER_ORG,
    SERVICE_NAME,
    SERVICE_TOKEN,
    SITE,
    TEST_DATABASE_URL,
    V1,
    V1_PAYLOAD,
    V2,
    activate,
    body,
    call,
    create,
)


# ---------------------------------------------------------------- malformed schemas
@pytest.mark.parametrize(
    "document, path_fragment",
    [
        ({"$defs": {"Address": {"type": "not-a-type"}}}, "/$defs/Address/type"),
        ({"type": "object", "properties": []}, "/properties"),
        ({"type": "object", "required": ["ok", 7]}, "required"),
        ({"type": ["string", 5]}, "/type"),
        ({"type": "object", "properties": {"a": {"required": "b"}}}, "/properties/a/required"),
        ({"$defs": {"A": {"$defs": {"B": {"type": 12}}}}}, "/$defs/A/$defs/B/type"),
    ],
)
def test_a_deeply_invalid_schema_is_400_with_a_location(client, session, document, path_fragment):
    response = client.post("/api/gw/schemas", json=body(json_schema=document), headers=ADMIN_HEADERS)
    assert response.status_code == 400, response.text
    error = response.json()["error"]
    assert error["code"] == "SCHEMA_DEFINITION_INVALID"
    paths = [item["path"] for item in error["details"]["errors"]]
    assert any(path_fragment in path for path in paths), (path_fragment, paths)
    session.expire_all()
    assert session.scalars(select(GwOutputSchema)).all() == []


@pytest.mark.parametrize("document", [None, "not-a-schema", 42, [1, 2, 3], True])
def test_a_non_object_root_is_400_not_a_500(client, document):
    response = client.post("/api/gw/schemas", json=body(json_schema=document), headers=ADMIN_HEADERS)
    assert response.status_code == 400, response.text
    assert response.json()["error"]["details"]["errors"][0]["path"] == "/"


def test_an_empty_body_is_400_with_the_missing_field(client):
    response = client.post("/api/gw/schemas", json={}, headers=ADMIN_HEADERS)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "REQUEST_INVALID"
    paths = [item["path"] for item in response.json()["error"]["details"]["errors"]]
    assert any(path.endswith("/org_id") for path in paths), paths


def test_a_missing_schema_document_is_400_with_its_field(client):
    payload = body()
    payload.pop("json_schema")
    response = client.post("/api/gw/schemas", json=payload, headers=ADMIN_HEADERS)
    assert response.status_code == 400
    assert any(
        item["path"].endswith("/json_schema") for item in response.json()["error"]["details"]["errors"]
    )


# ---------------------------------------------------------------- diff corners
NESTED_V3 = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "required": ["title", "venue", "start_date"],
    "properties": {
        "title": {"type": "string"},
        "venue": {"type": "string"},
        "start_date": {"type": "string", "format": "date"},
        "address": {
            "type": "object",
            "required": ["city", "postcode"],
            "properties": {"city": {"type": "string"}, "postcode": {"type": "string"}},
        },
    },
}


def test_nested_required_fields_are_reported_separately(client):
    create(client, V2)                     # v1: title, venue, start_date
    create(client, NESTED_V3)              # v2: adds address.city / address.postcode
    diff = activate(client, 2).json()["diff"]
    assert diff["required_added"] == []                     # top level unchanged
    assert diff["required_added_nested"] == ["address.city", "address.postcode"]
    assert "address" in diff["properties_added"]


def test_removing_a_nested_required_field_is_reported(client):
    create(client, NESTED_V3)              # v1
    create(client, V2)                     # v2 drops the address object entirely
    diff = activate(client, 2).json()["diff"]
    assert diff["required_removed"] == []
    assert diff["required_removed_nested"] == ["address.city", "address.postcode"]


def test_the_diff_compares_against_the_previous_number_not_the_previous_active(client):
    create(client, V1)                     # v1
    create(client, NESTED_V3)              # v2
    create(client, V2)                     # v3
    assert activate(client, 1).status_code == 200
    assert activate(client, 3).status_code == 200
    diff = activate(client, 2).json()["diff"]
    assert diff["base_version"] == 1
    assert diff["required_added_nested"] == ["address.city", "address.postcode"]


# ---------------------------------------------------------------- soft delete
def test_a_soft_deleted_active_revision_is_invisible_to_calls_and_activation(client, session):
    create(client, V1)
    assert activate(client, 1).status_code == 200
    session.execute(
        update(GwOutputSchema)
        .where(GwOutputSchema.schema_id == "ops.event_plan", GwOutputSchema.status == "active")
        .values(deleted_at=datetime.now(timezone.utc))
    )
    session.commit()

    answer = call(client, gw_request_id="gw-req-deleted")
    assert answer.status_code == 404
    assert answer.json()["error"]["code"] == "NO_ACTIVE_SCHEMA"

    again = activate(client, 1)
    assert again.status_code == 404
    assert again.json()["error"]["code"] == "SCHEMA_NOT_FOUND"

    listing = client.get(
        "/api/gw/schemas", params={"org_id": str(ORG)}, headers=HEADERS
    ).json()["items"]
    assert listing == []


def test_a_soft_deleted_revision_still_occupies_the_catalog_key(client, session):
    create(client, V1)
    session.execute(
        update(GwOutputSchema).where(GwOutputSchema.schema_id == "ops.event_plan").values(
            deleted_at=datetime.now(timezone.utc)
        )
    )
    session.commit()
    duplicate = client.post("/api/gw/schemas",  json=body(version=1), headers=ADMIN_HEADERS)
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "SCHEMA_VERSION_EXISTS"


def test_activation_after_the_active_revision_was_soft_deleted(client, session):
    """A soft-deleted active row must not block the next activation."""
    create(client, V1)
    create(client, V2)
    assert activate(client, 1).status_code == 200
    session.execute(
        update(GwOutputSchema)
        .where(GwOutputSchema.schema_id == "ops.event_plan", GwOutputSchema.status == "active")
        .values(deleted_at=datetime.now(timezone.utc))
    )
    session.commit()

    promoted = activate(client, 2)
    assert promoted.status_code == 200, promoted.text
    assert promoted.json()["retired_version"] is None      # the hidden row is not reported
    session.expire_all()
    rows = {row.version: row.status for row in session.scalars(select(GwOutputSchema)).all()}
    assert rows == {1: "retired", 2: "active"}
    assert call(client, gw_request_id="gw-req-after-soft").json()["schema_version"] == 2


def test_a_draft_for_a_soft_deleted_revision_is_404(client, session):
    create(client, V1)
    assert activate(client, 1).status_code == 200
    assert call(client, gw_request_id="gw-req-soft").status_code == 200
    session.execute(
        update(GwOutputSchema).where(GwOutputSchema.schema_id == "ops.event_plan").values(
            deleted_at=datetime.now(timezone.utc)
        )
    )
    session.commit()
    response = client.post(
        "/api/gw/calls/gw-req-soft/drafts", json={"payload": V1_PAYLOAD}, headers=HEADERS
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "SCHEMA_NOT_FOUND"


# ---------------------------------------------------------------- RBAC / tenancy
def test_a_credential_with_another_admin_role_does_not_write(app_factory):
    settings = Settings(
        database_url="sqlite://",
        service_credentials={
            ADMIN_NAME: ServiceCredential(ADMIN_NAME, ADMIN_TOKEN, ("gateway_admin",)),
            "platform": ServiceCredential("platform", "platform-token", ("platform_admin",)),
        },
        admin_roles=("platform_admin",),
    )
    app = create_app(settings=settings, engine=app_factory(settings))
    with TestClient(app) as c:
        denied = c.post("/api/gw/schemas", json=body(), headers=ADMIN_HEADERS)
        assert denied.status_code == 403
        allowed = c.post(
            "/api/gw/schemas",
            json=body(),
            headers={"X-Service-Name": "platform", "X-Service-Token": "platform-token"},
        )
        assert allowed.status_code == 201, allowed.text


def test_missing_or_wrong_credentials_never_500(client):
    assert client.get("/api/gw/schemas").status_code == 401
    assert client.post("/api/gw/schemas", json=body()).status_code == 401
    assert client.post(
        "/api/gw/schemas", json=body(), headers={"X-Service-Name": "nobody", "X-Service-Token": "x"}
    ).status_code == 401


def test_tenant_listing_and_reads_do_not_leak(client, session):
    create(client, V1, schema_id="ops.event_plan")
    other = create(client, V1, schema_id="crm.outreach", org_id=OTHER_ORG)
    assert other["schema"]["version"] == 1

    mine = client.get("/api/gw/schemas", params={"org_id": str(ORG)}, headers=HEADERS).json()["items"]
    theirs = client.get("/api/gw/schemas", params={"org_id": str(OTHER_ORG)}, headers=HEADERS).json()["items"]
    assert {row["schema_id"] for row in mine} == {"ops.event_plan"}
    assert {row["schema_id"] for row in theirs} == {"crm.outreach"}

    assert activate(client, 1, schema_id="crm.outreach", org_id=OTHER_ORG).status_code == 200
    assert call(client, gw_request_id="gw-req-tenant", schema_id="crm.outreach", org_id=OTHER_ORG).status_code == 200
    assert client.get("/api/gw/calls/gw-req-tenant", params={"org_id": str(ORG)}, headers=HEADERS).status_code == 404

    draft = client.post(
        "/api/gw/calls/gw-req-tenant/drafts", json={"payload": V1_PAYLOAD}, headers=HEADERS
    ).json()
    assert client.get(f"/api/gw/drafts/{draft['draft_id']}", params={"org_id": str(ORG)}, headers=HEADERS).status_code == 404
    assert client.get(f"/api/gw/drafts/{draft['draft_id']}", headers=HEADERS).status_code == 200


@pytest.fixture()
def app_factory(engine):
    def build(settings):
        return engine

    return build


def test_garbage_inputs_never_produce_a_500(client):
    """Every malformed call is a clean 4xx, whatever combination of fields it sends."""
    base = body()
    cases = [
        ("post", "/api/gw/schemas", {"org_id": "not-a-uuid", **{k: v for k, v in base.items() if k != "org_id"}}),
        ("post", "/api/gw/schemas", {**base, "version": -1}),
        ("post", "/api/gw/schemas", {**base, "version": "x"}),
        ("post", "/api/gw/schemas", {**base, "schema_id": ""}),
        ("post", "/api/gw/schemas", {**base, "schema_id": "a" * 200}),
        ("post", "/api/gw/schemas", {**base, "json_schema": {"type": "object", "required": [None]}}),
        ("post", "/api/gw/schemas", {**base, "json_schema": {"$defs": {"x": {"minLength": -1}}}}),
        ("post", f"/api/gw/schemas/ops.event_plan/versions/abc/activate?org_id={ORG}", None),
        ("post", f"/api/gw/schemas/ops.event_plan/versions/0/activate?org_id={ORG}", None),
        ("post", "/api/gw/calls", {"org_id": None}),
        ("post", "/api/gw/calls", {"org_id": str(ORG), "site_id": "x", "feature_code": "", "schema_id": "s", "gw_request_id": "r"}),
        ("post", "/api/gw/calls/gw-nope/drafts", {"payload": {"a": [[[[[[{"b": 1}]]]]]]}}),
        ("get", "/api/gw/drafts/not-a-uuid", None),
        ("get", "/api/gw/schemas?org_id=not-a-uuid", None),
        ("get", "/api/gw/schemas?status=gone", None),
        ("put", "/api/gw/schemas", {}),
    ]
    for method, path, payload in cases:
        response = client.request(method, path, json=payload, headers=ADMIN_HEADERS)
        assert 400 <= response.status_code < 500, (method, path, payload, response.status_code, response.text)


# ---------------------------------------------------------------- concurrency (PG only)
pytestmark_pg = pytest.mark.skipif(
    not TEST_DATABASE_URL, reason="needs a real server for concurrent transactions"
)


def _app(engine) -> TestClient:
    settings = Settings(
        database_url=TEST_DATABASE_URL or "sqlite://",
        service_credentials={
            ADMIN_NAME: ServiceCredential(ADMIN_NAME, ADMIN_TOKEN, ("gateway_admin",)),
            SERVICE_NAME: ServiceCredential(SERVICE_NAME, SERVICE_TOKEN, ("gateway_service",)),
        },
        admin_roles=("gateway_admin",),
    )
    return TestClient(create_app(settings=settings, engine=engine))


@pytestmark_pg
def test_five_concurrent_activations_of_different_versions_all_land_on_one_active(client, engine):
    for _ in range(6):
        create(client, V1)
    assert activate(client, 1).status_code == 200

    statuses: list[int] = []
    lock = threading.Lock()

    def hit(version: int) -> None:
        with _app(engine) as c:
            response = c.post(
                f"/api/gw/schemas/ops.event_plan/versions/{version}/activate",
                params={"org_id": str(ORG)},
                headers=ADMIN_HEADERS,
            )
        with lock:
            statuses.append(response.status_code)

    threads = [threading.Thread(target=hit, args=(v,)) for v in range(2, 7)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert len(statuses) == 5, statuses
    assert all(code in (200, 409) for code in statuses), statuses
    assert 500 not in statuses
    items = client.get("/api/gw/schemas", params={"org_id": str(ORG)}, headers=HEADERS).json()["items"]
    active = [row for row in items if row["status"] == "active"]
    assert len(active) == 1, items
    assert len([row for row in items if row["status"] != "active"]) == 5


@pytestmark_pg
def test_three_concurrent_activations_of_the_same_version(client, engine):
    for _ in range(2):
        create(client, V1)
    assert activate(client, 1).status_code == 200
    statuses: list[int] = []
    lock = threading.Lock()

    def hit() -> None:
        with _app(engine) as c:
            response = c.post(
                "/api/gw/schemas/ops.event_plan/versions/2/activate",
                params={"org_id": str(ORG)},
                headers=ADMIN_HEADERS,
            )
        with lock:
            statuses.append(response.status_code)

    threads = [threading.Thread(target=hit) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert statuses and all(code == 200 for code in statuses), statuses
    items = client.get("/api/gw/schemas", params={"org_id": str(ORG)}, headers=HEADERS).json()["items"]
    assert [row["version"] for row in items if row["status"] == "active"] == [2]


@pytestmark_pg
def test_five_concurrent_creates_get_five_distinct_versions(client, engine):
    statuses: list[int] = []
    versions: list[int] = []
    lock = threading.Lock()

    def hit() -> None:
        with _app(engine) as c:
            response = c.post("/api/gw/schemas", json=body(), headers=ADMIN_HEADERS)
        with lock:
            statuses.append(response.status_code)
            if response.status_code == 201:
                versions.append(response.json()["schema"]["version"])

    threads = [threading.Thread(target=hit) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert statuses == [201] * 5, statuses
    assert sorted(versions) == [1, 2, 3, 4, 5]
