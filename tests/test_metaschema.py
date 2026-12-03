"""AC1: a schema is checked against the draft 2020-12 meta-schema before it is stored,
and the refusal says which keyword is wrong.
"""

from __future__ import annotations

from sqlalchemy import func, select

from app.models import GwOutputSchema
from tests.conftest import ADMIN_HEADERS, HEADERS, ORG, SERVICE_NAME, SERVICE_TOKEN, V1, body


def _count(session) -> int:
    return int(session.scalar(select(func.count()).select_from(GwOutputSchema)) or 0)


def test_a_valid_schema_is_stored_as_a_draft(client):
    response = client.post("/api/gw/schemas", json=body(), headers=ADMIN_HEADERS)
    assert response.status_code == 201, response.text
    payload = response.json()
    assert payload["schema"]["version"] == 1
    assert payload["schema"]["status"] == "draft"
    assert payload["schema"]["required"] == ["agenda", "title"]
    assert payload["schema"]["created_by"] == "gw-admin"


def test_an_illegal_type_keyword_is_400_with_its_location(client, session):
    bad = {"type": "object", "properties": {"x": {"type": "not-a-type"}}}
    response = client.post("/api/gw/schemas", json=body(json_schema=bad), headers=ADMIN_HEADERS)
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "SCHEMA_DEFINITION_INVALID"
    first = error["details"]["errors"][0]
    assert first["path"] == "/properties/x/type"
    assert first["pointer"].startswith("$")
    assert first["validator"]  # the meta-schema rejects the `type` keyword itself
    assert "not-a-type" in first["message"]
    assert _count(session) == 0


def test_a_broken_required_is_400_with_its_location(client):
    bad = {"type": "object", "required": "title"}  # must be an array
    response = client.post("/api/gw/schemas", json=body(json_schema=bad), headers=ADMIN_HEADERS)
    assert response.status_code == 400
    first = response.json()["error"]["details"]["errors"][0]
    assert first["path"].endswith("/required")
    assert first["pointer"].startswith("$") and "required" in first["pointer"]


def test_a_schema_document_that_is_not_an_object_is_400_not_422(client, session):
    """A list reaches the registry and is refused there, with a location."""
    response = client.post("/api/gw/schemas", json=body(json_schema=[1, 2, 3]), headers=ADMIN_HEADERS)
    assert response.status_code == 400, response.text
    error = response.json()["error"]
    assert error["code"] == "SCHEMA_DEFINITION_INVALID"
    assert error["details"]["errors"][0]["path"] == "/"
    assert _count(session) == 0


def test_a_scalar_schema_document_is_400_with_a_location(client):
    response = client.post("/api/gw/schemas", json=body(json_schema=42), headers=ADMIN_HEADERS)
    assert response.status_code == 400
    assert response.json()["error"]["details"]["errors"][0]["path"] == "/"


def test_a_schema_with_a_scalar_root_type_is_still_valid_json_schema(client):
    response = client.post("/api/gw/schemas", json=body(json_schema={"type": "string"}), headers=ADMIN_HEADERS)
    assert response.status_code == 201, response.text


def test_an_empty_schema_is_valid_json_schema(client):
    response = client.post("/api/gw/schemas", json=body(json_schema={}), headers=ADMIN_HEADERS)
    assert response.status_code == 201
    assert response.json()["schema"]["required"] == []


def test_duplicate_version_is_409(client):
    client.post("/api/gw/schemas", json=body(version=7), headers=ADMIN_HEADERS)
    again = client.post("/api/gw/schemas", json=body(version=7), headers=ADMIN_HEADERS)
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "SCHEMA_VERSION_EXISTS"


def test_versions_auto_increment(client):
    client.post("/api/gw/schemas", json=body(), headers=ADMIN_HEADERS)
    second = client.post("/api/gw/schemas", json=body(), headers=ADMIN_HEADERS)
    assert second.json()["schema"]["version"] == 2


def test_write_requires_the_admin_role(client):
    response = client.post("/api/gw/schemas", json=body(), headers=HEADERS)
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"


def test_a_role_header_cannot_promote_a_service_credential(client):
    """The role is bound to the credential; X-Actor-Role is not a thing here."""
    response = client.post(
        "/api/gw/schemas",
        json=body(),
        headers={**HEADERS, "X-Actor-Role": "gateway_admin"},
    )
    assert response.status_code == 403


def test_a_wrong_token_is_401(client):
    response = client.post(
        "/api/gw/schemas",
        json=body(),
        headers={"X-Service-Name": SERVICE_NAME, "X-Service-Token": SERVICE_TOKEN + "x"},
    )
    assert response.status_code == 401


def test_missing_credential_is_401(client):
    assert client.get("/api/gw/schemas", params={"org_id": str(ORG)}).status_code == 401


def test_the_actor_id_header_is_recorded(client, session):
    client.post("/api/gw/schemas", json=body(), headers={**ADMIN_HEADERS, "X-Actor-Id": "alice@example.test"})
    session.expire_all()
    row = session.scalars(select(GwOutputSchema)).one()
    assert row.created_by == "alice@example.test"


def test_list_filters_by_schema_id(client):
    client.post("/api/gw/schemas", json=body(schema_id="ops.event_plan"), headers=ADMIN_HEADERS)
    client.post("/api/gw/schemas", json=body(schema_id="crm.outreach"), headers=ADMIN_HEADERS)
    listing = client.get("/api/gw/schemas", params={"org_id": str(ORG)}, headers=HEADERS).json()["items"]
    assert {row["schema_id"] for row in listing} == {"ops.event_plan", "crm.outreach"}

    filtered = client.get(
        "/api/gw/schemas", params={"org_id": str(ORG), "schema_id": "crm.outreach"}, headers=HEADERS
    ).json()["items"]
    assert [row["schema_id"] for row in filtered] == ["crm.outreach"]


def test_list_without_org_is_the_service_level_view(client):
    client.post("/api/gw/schemas", json=body(), headers=ADMIN_HEADERS)
    listing = client.get("/api/gw/schemas", params={"schema_id": "ops.event_plan"}, headers=HEADERS).json()["items"]
    assert [row["schema_id"] for row in listing] == ["ops.event_plan"]


def test_list_filters_by_status(client):
    client.post("/api/gw/schemas", json=body(), headers=ADMIN_HEADERS)
    client.post("/api/gw/schemas/ops.event_plan/versions/1/activate", params={"org_id": str(ORG)}, headers=ADMIN_HEADERS)
    active = client.get(
        "/api/gw/schemas", params={"org_id": str(ORG), "status": "active"}, headers=HEADERS
    ).json()["items"]
    assert [(row["version"], row["status"]) for row in active] == [(1, "active")]
