"""The draft the call produced inherits the revision that call pinned, not the newest one."""

from __future__ import annotations

import pytest

from tests.conftest import (
    ADMIN_HEADERS,
    HEADERS,
    ORG,
    V1,
    V1_PAYLOAD,
    V2,
    V2_PAYLOAD,
    activate,
    body,
    call,
)


def _prepare(client):
    client.post("/api/gw/schemas", json=body(), headers=ADMIN_HEADERS)
    client.post("/api/gw/schemas", json=body(json_schema=V2), headers=ADMIN_HEADERS)


def _draft(client, gw_request_id, payload, **extra):
    return client.post(f"/api/gw/calls/{gw_request_id}/drafts", json={"payload": payload, **extra}, headers=HEADERS)


def test_a_valid_draft_is_stored_with_the_logged_version(client):
    _prepare(client)
    assert activate(client, 1).status_code == 200
    assert call(client, gw_request_id="gw-req-d1").status_code == 200

    response = _draft(client, "gw-req-d1", V1_PAYLOAD)
    assert response.status_code == 201, response.text
    draft = response.json()
    assert draft["schema_id"] == "ops.event_plan"
    assert draft["schema_version"] == 1
    assert draft["status"] == "valid"
    assert draft["errors"] == []
    assert draft["payload"] == V1_PAYLOAD


def test_a_draft_keeps_the_revision_of_its_own_call_after_an_activation(client):
    """The early call was made under v1; its draft must be judged by v1, not by v2."""
    _prepare(client)
    assert activate(client, 1).status_code == 200
    assert call(client, gw_request_id="gw-req-early").status_code == 200

    assert activate(client, 2).status_code == 200
    assert call(client, gw_request_id="gw-req-late").status_code == 200

    early = _draft(client, "gw-req-early", V1_PAYLOAD)
    assert early.status_code == 201, early.text
    assert early.json()["schema_version"] == 1

    late_with_old_shape = _draft(client, "gw-req-late", V1_PAYLOAD)
    assert late_with_old_shape.status_code == 422
    assert late_with_old_shape.json()["error"]["details"]["schema_version"] == 2

    late = _draft(client, "gw-req-late", V2_PAYLOAD)
    assert late.status_code == 201, late.text
    assert late.json()["schema_version"] == 2


def test_an_invalid_draft_is_422_with_every_location_and_is_still_stored(client):
    _prepare(client)
    assert activate(client, 1).status_code == 200
    assert call(client, gw_request_id="gw-req-bad").status_code == 200

    response = _draft(client, "gw-req-bad", {"title": "x", "agenda": "not-a-list", "extra": 1})
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "DRAFT_SCHEMA_VIOLATION"
    details = error["details"]
    assert details["schema_version"] == 1
    paths = {item["path"] for item in details["errors"]}
    assert "/title" in paths and "/agenda" in paths
    messages = " ".join(item["message"] for item in details["errors"])
    assert "extra" in messages
    assert response.json()["draft"]["status"] == "invalid"

    stored = client.get(f"/api/gw/drafts/{details['draft_id']}", headers=HEADERS)
    assert stored.status_code == 200
    assert stored.json()["status"] == "invalid"
    assert stored.json()["schema_version"] == 1


def test_a_draft_for_a_v2_call_misses_the_new_required_fields(client):
    _prepare(client)
    assert activate(client, 2).status_code == 200
    assert call(client, gw_request_id="gw-req-v2").status_code == 200

    response = _draft(client, "gw-req-v2", {"title": "Quarterly partner briefing"})
    assert response.status_code == 422
    messages = " ".join(item["message"] for item in response.json()["error"]["details"]["errors"])
    assert "venue" in messages and "start_date" in messages


def test_drafts_can_be_listed_for_a_call(client):
    _prepare(client)
    assert activate(client, 1).status_code == 200
    assert call(client, gw_request_id="gw-req-list").status_code == 200
    assert _draft(client, "gw-req-list", V1_PAYLOAD).status_code == 201
    assert _draft(client, "gw-req-list", {"title": "x"}, note="second pass").status_code == 422

    listing = client.get("/api/gw/calls/gw-req-list/drafts", params={"org_id": str(ORG)}, headers=HEADERS)
    assert listing.status_code == 200
    statuses = [row["status"] for row in listing.json()["items"]]
    assert statuses == ["valid", "invalid"]


def test_a_draft_for_an_unknown_call_is_404(client):
    response = _draft(client, "gw-req-ghost", V1_PAYLOAD)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "CALL_NOT_FOUND"


def test_an_unknown_draft_is_404(client):
    response = client.get("/api/gw/drafts/00000000-0000-4000-8000-000000000000", headers=HEADERS)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "DRAFT_NOT_FOUND"


def test_a_draft_needs_a_service_credential(client):
    response = client.post("/api/gw/calls/gw-req-x/drafts", json={"payload": {}})
    assert response.status_code == 401
