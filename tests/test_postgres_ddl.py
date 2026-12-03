"""The migration rendered for PostgreSQL 16, and `alembic check`."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
URL = "postgresql+psycopg://user:pass@localhost:5432/poc"


def _render(*args: str) -> str:
    env = dict(os.environ)
    env.pop("DATABASE_URL", None)
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args], cwd=ROOT, env=env, capture_output=True, text=True, timeout=180
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_upgrade_renders_the_postgres_shape():
    ddl = _render("-x", f"url={URL}", "upgrade", "head", "--sql")
    assert "CREATE TABLE gw_output_schemas" in ddl
    assert "CREATE TABLE gw_call_log" in ddl
    assert "CREATE TABLE gw_drafts" in ddl
    assert "UUID" in ddl and "JSONB" in ddl
    assert "uq_gw_output_schemas_schema_version" in ddl
    assert "ck_gw_output_schemas_status" in ddl
    assert "uq_gw_call_log_gw_request_id" in ddl
    assert "fk_gw_drafts_gw_request_id" in ddl
    assert "TIMESTAMP WITH TIME ZONE" in ddl


def test_the_one_active_index_is_partial_in_postgres():
    ddl = _render("-x", f"url={URL}", "upgrade", "head", "--sql")
    line = [row for row in ddl.splitlines() if "uq_gw_output_schemas_one_active" in row][0]
    assert "UNIQUE INDEX" in line and "WHERE" in line and "active" in line


def test_the_catalog_key_and_the_active_index_use_the_specified_columns():
    """The ticket says unique (schema_id, version) and one active per schema_id."""
    ddl = _render("-x", f"url={URL}", "upgrade", "head", "--sql")
    assert "CONSTRAINT uq_gw_output_schemas_schema_version UNIQUE (schema_id, version)" in ddl
    line = [row for row in ddl.splitlines() if "uq_gw_output_schemas_one_active" in row][0]
    assert "(schema_id)" in line and "org_id" not in line


def test_unified_columns_exist():
    ddl = _render("-x", f"url={URL}", "upgrade", "head", "--sql")
    for table in ("gw_output_schemas", "gw_call_log", "gw_drafts"):
        block = ddl.split(f"CREATE TABLE {table} (", 1)[1].split(");", 1)[0]
        for column in ("id", "org_id", "site_id", "created_at", "created_by", "updated_at", "deleted_at"):
            assert f"{column} " in block, (table, column)


def test_downgrade_drops_both_tables():
    ddl = _render("-x", f"url={URL}", "downgrade", "head:base", "--sql")
    assert "DROP TABLE gw_drafts" in ddl
    assert "DROP TABLE gw_call_log" in ddl
    assert "DROP TABLE gw_output_schemas" in ddl


def test_migration_matches_the_models():
    with tempfile.TemporaryDirectory() as tmp:
        url = f"sqlite:///{tmp}/poc.db"
        _render("-x", f"url={url}", "upgrade", "head")
        result = subprocess.run(
            [sys.executable, "-m", "alembic", "-x", f"url={url}", "check"],
            cwd=ROOT, env=dict(os.environ), capture_output=True, text=True, timeout=180,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "No new upgrade operations" in (result.stdout + result.stderr)
