"""AC4: the call log pins the schema revision the gateway actually used."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.gateway import call_log_for, resolve_for_call
from app.models import GwCallLog
from app.registry import NoActiveSchema
from tests.conftest import (
    ADMIN_HEADERS,
    HEADERS,
    ORG,
    SITE,
    V1,
    V2,
    activate,
    body,
    call,
)


def _prepare(client, *schemas):
    for index, schema in enumerate(schemas, start=1):
        client.post("/api/gw/schemas", json=body(json_schema=schema), headers=ADMIN_HEADERS)
        assert activate(client, index).status_code == 200


def test_a_call_resolves_the_active_revision_and_logs_it(client, session):
    _prepare(client, V1)
    response = call(client, gw_request_id="gw-req-call-1")
    assert response.status_code == 200, response.text
    assert response.json()["schema_version"] == 1

    session.expire_all()
    log = call_log_for(session, "gw-req-call-1")
    assert log is not None
    assert log.schema_version == 1
    assert log.schema_id == "ops.event_plan"
    assert log.feature_code == "ops.event_plan"


def test_the_next_call_after_activation_uses_the_new_revision(client, session):
    client.post("/api/gw/schemas", json=body(), headers=ADMIN_HEADERS)
    client.post("/api/gw/schemas", json=body(json_schema=V2), headers=ADMIN_HEADERS)
    assert activate(client, 1).status_code == 200

    assert call(client, gw_request_id="gw-req-before").json()["schema_version"] == 1

    assert activate(client, 2).status_code == 200
    assert call(client, gw_request_id="gw-req-after").json()["schema_version"] == 2

    session.expire_all()
    logged = {row.gw_request_id: row.schema_version for row in session.scalars(select(GwCallLog)).all()}
    assert logged == {"gw-req-before": 1, "gw-req-after": 2}


def test_the_call_log_can_be_read_back_through_the_api(client):
    _prepare(client, V1)
    assert call(client, gw_request_id="gw-req-read").status_code == 200
    response = client.get("/api/gw/calls/gw-req-read", params={"org_id": str(ORG)}, headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["schema_version"] == 1
    assert response.json()["org_id"] == str(ORG)


def test_a_call_log_from_another_org_is_not_visible(client):
    _prepare(client, V1)
    assert call(client, gw_request_id="gw-req-org").status_code == 200
    other = "77777777-7777-4777-8777-777777777777"
    assert client.get("/api/gw/calls/gw-req-org", params={"org_id": other}, headers=HEADERS).status_code == 404


def test_a_call_without_an_active_revision_is_refused(client):
    client.post("/api/gw/schemas", json=body(), headers=ADMIN_HEADERS)  # draft only
    response = call(client, gw_request_id="gw-req-none")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NO_ACTIVE_SCHEMA"


def test_one_gateway_request_id_cannot_be_logged_twice(client):
    _prepare(client, V1)
    assert call(client, gw_request_id="gw-req-dup").status_code == 200
    again = call(client, gw_request_id="gw-req-dup")
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "CALL_ALREADY_LOGGED"


def test_resolve_for_call_refuses_an_unknown_schema(session):
    with pytest.raises(NoActiveSchema):
        resolve_for_call(
            session, org_id=ORG, site_id=SITE, feature_code="ops.event_plan",
            schema_id="nope.schema", gw_request_id="gw-req-x",
        )


def test_unknown_call_log_is_404(client):
    assert client.get("/api/gw/calls/nope", headers=HEADERS).status_code == 404
