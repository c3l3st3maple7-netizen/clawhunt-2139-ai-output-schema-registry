"""AC2 and AC3: activation retires the previous revision, only one stays active, and
the response lists the required fields that were added or removed.
"""

from __future__ import annotations

import threading

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.config import ServiceCredential, Settings
from app.models import GwOutputSchema
from app.api import create_app
from fastapi.testclient import TestClient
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
    V2,
    activate,
    body,
    create,
)


def _active(session, schema_id="ops.event_plan"):
    return session.scalars(
        select(GwOutputSchema).where(GwOutputSchema.schema_id == schema_id, GwOutputSchema.status == "active")
    ).all()


def test_activation_retires_the_previous_revision(client, session):
    client.post("/api/gw/schemas", json=body(), headers=ADMIN_HEADERS)          # v1
    client.post("/api/gw/schemas", json=body(json_schema=V2), headers=ADMIN_HEADERS)  # v2

    first = activate(client, 1)
    assert first.status_code == 200
    assert first.json()["status"] == "active"
    assert first.json()["retired_version"] is None

    second = activate(client, 2)
    assert second.status_code == 200
    assert second.json()["retired_version"] == 1

    session.expire_all()
    active = _active(session)
    assert len(active) == 1 and active[0].version == 2
    retired = session.scalars(select(GwOutputSchema).where(GwOutputSchema.status == "retired")).all()
    assert [row.version for row in retired] == [1]


def test_only_one_active_revision_can_exist_in_the_database(session):
    """The partial unique index, not just the service code, forbids a second active row."""
    session.add_all(
        [
            GwOutputSchema(org_id=ORG, site_id=SITE, schema_id="ops.event_plan", version=1, json_schema=V1, status="active"),
            GwOutputSchema(org_id=ORG, site_id=SITE, schema_id="ops.event_plan", version=2, json_schema=V2, status="active"),
        ]
    )
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()
    assert int(session.scalar(select(func.count()).select_from(GwOutputSchema)) or 0) == 0


def test_two_drafts_are_allowed_but_only_one_becomes_active(client, session):
    client.post("/api/gw/schemas", json=body(), headers=ADMIN_HEADERS)
    client.post("/api/gw/schemas", json=body(json_schema=V2), headers=ADMIN_HEADERS)
    client.post("/api/gw/schemas", json=body(json_schema=V2), headers=ADMIN_HEADERS)
    assert len(session.scalars(select(GwOutputSchema).where(GwOutputSchema.status == "draft")).all()) == 3

    assert activate(client, 3).status_code == 200
    session.expire_all()
    assert [row.version for row in _active(session)] == [3]


def test_activation_reports_added_and_removed_required_fields(client):
    client.post("/api/gw/schemas", json=body(), headers=ADMIN_HEADERS)                 # v1: title, agenda
    client.post("/api/gw/schemas", json=body(json_schema=V2), headers=ADMIN_HEADERS)   # v2: title, venue, start_date

    diff = activate(client, 2).json()["diff"]
    assert diff["base_version"] == 1
    assert diff["required_added"] == ["start_date", "venue"]
    assert diff["required_removed"] == ["agenda"]
    assert diff["required_unchanged"] == ["title"]
    assert diff["properties_added"] == ["start_date", "venue"]
    assert diff["properties_removed"] == ["agenda"]


def test_first_activation_has_an_empty_diff(client):
    client.post("/api/gw/schemas", json=body(), headers=ADMIN_HEADERS)
    diff = activate(client, 1).json()["diff"]
    assert diff["base_version"] is None
    assert diff["required_added"] == ["agenda", "title"]


def test_activating_the_same_revision_twice_is_idempotent(client, session):
    client.post("/api/gw/schemas", json=body(), headers=ADMIN_HEADERS)
    assert activate(client, 1).status_code == 200
    again = activate(client, 1)
    assert again.status_code == 200
    assert again.json()["retired_version"] is None
    session.expire_all()
    assert len(_active(session)) == 1


def test_activating_an_unknown_revision_is_404(client):
    response = activate(client, 9)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "SCHEMA_NOT_FOUND"


def test_activation_needs_the_admin_role(client):
    client.post("/api/gw/schemas", json=body(), headers=ADMIN_HEADERS)
    response = client.post(
        f"/api/gw/schemas/ops.event_plan/versions/1/activate?org_id={ORG}", headers=HEADERS
    )
    assert response.status_code == 403


def test_a_retired_revision_is_listed_with_its_status(client):
    client.post("/api/gw/schemas", json=body(), headers=ADMIN_HEADERS)
    client.post("/api/gw/schemas", json=body(json_schema=V2), headers=ADMIN_HEADERS)
    assert activate(client, 1).status_code == 200
    assert activate(client, 2).status_code == 200

    listing = client.get("/api/gw/schemas", params={"org_id": str(ORG), "schema_id": "ops.event_plan"}, headers=HEADERS).json()["items"]
    assert [(row["version"], row["status"]) for row in listing] == [(1, "retired"), (2, "active")]


def test_a_retired_revision_can_be_activated_again(client):
    client.post("/api/gw/schemas", json=body(), headers=ADMIN_HEADERS)
    client.post("/api/gw/schemas", json=body(json_schema=V2), headers=ADMIN_HEADERS)
    assert activate(client, 1).status_code == 200
    assert activate(client, 2).status_code == 200
    back = activate(client, 1)
    assert back.status_code == 200
    assert back.json()["retired_version"] == 2
    assert back.json()["diff"]["base_version"] is None


def test_a_catalog_key_can_only_be_created_once_across_orgs(client):
    """(schema_id, version) is unique platform-wide, and the key has one owner."""
    client.post("/api/gw/schemas", json=body(), headers=ADMIN_HEADERS)
    duplicate = client.post("/api/gw/schemas", json=body(version=1, org_id=str(OTHER_ORG)), headers=ADMIN_HEADERS)
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "SCHEMA_OWNED_BY_ANOTHER_ORG"


def test_the_database_refuses_a_duplicate_catalog_key(client, session):
    import pytest as _pytest
    from sqlalchemy.exc import IntegrityError as _IntegrityError

    client.post("/api/gw/schemas", json=body(), headers=ADMIN_HEADERS)
    session.expire_all()
    session.add(
        GwOutputSchema(
            org_id=OTHER_ORG, site_id=SITE, schema_id="ops.event_plan", version=1,
            json_schema=V1, status="draft",
        )
    )
    with _pytest.raises(_IntegrityError):
        session.flush()
    session.rollback()


def test_another_org_cannot_activate_a_schema_it_does_not_own(client, session):
    client.post("/api/gw/schemas", json=body(), headers=ADMIN_HEADERS)
    response = activate(client, 1, org_id=OTHER_ORG)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "SCHEMA_NOT_FOUND"
    session.expire_all()
    assert session.scalars(select(GwOutputSchema).where(GwOutputSchema.status == "active")).all() == []


@pytest.mark.skipif(not TEST_DATABASE_URL, reason="needs a real server for two concurrent transactions")
def test_two_concurrent_activations_leave_one_active_revision(client, engine):
    """Two activations race; both may succeed, neither may 500, one stays active."""
    client.post("/api/gw/schemas", json=body(), headers=ADMIN_HEADERS)
    client.post("/api/gw/schemas", json=body(json_schema=V2), headers=ADMIN_HEADERS)
    client.post("/api/gw/schemas", json=body(json_schema={**V2, "required": ["title"]}), headers=ADMIN_HEADERS)
    assert activate(client, 1).status_code == 200

    settings = Settings(
        database_url=TEST_DATABASE_URL,
        service_credentials={
            ADMIN_NAME: ServiceCredential(ADMIN_NAME, ADMIN_TOKEN, ("gateway_admin",)),
        },
        admin_roles=("gateway_admin",),
    )
    app = create_app(settings=settings, engine=engine)
    statuses: list[int] = []
    lock = threading.Lock()

    def hit(version: int) -> None:
        with TestClient(app) as c:
            response = c.post(
                f"/api/gw/schemas/ops.event_plan/versions/{version}/activate",
                params={"org_id": str(ORG)},
                headers=ADMIN_HEADERS,
            )
            with lock:
                statuses.append(response.status_code)

    threads = [threading.Thread(target=hit, args=(2,)), threading.Thread(target=hit, args=(3,))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert statuses and all(code in (200, 409) for code in statuses), statuses
    items = client.get("/api/gw/schemas", params={"org_id": str(ORG)}, headers=HEADERS).json()["items"]
    active = [row for row in items if row["status"] == "active"]
    assert len(active) == 1, items
    assert len([row for row in items if row["status"] != "active"]) == 2
