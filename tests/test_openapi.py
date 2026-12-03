"""The OpenAPI document in docs/ is the one the service actually serves."""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_the_checked_in_openapi_document_matches_the_application(client):
    served = client.get("/openapi.json").json()
    checked_in = json.loads((ROOT / "docs" / "openapi.json").read_text(encoding="utf-8"))
    assert checked_in == served, "run python3 scripts/export_openapi.py after changing the API"


def test_every_contract_path_is_published(client):
    paths = client.get("/openapi.json").json()["paths"]
    for path in (
        "/api/gw/schemas",
        "/api/gw/schemas/{schema_id}/versions/{version}/activate",
        "/api/gw/calls",
        "/api/gw/calls/{gw_request_id}",
        "/api/gw/calls/{gw_request_id}/drafts",
        "/api/gw/drafts/{draft_id}",
    ):
        assert path in paths, path
