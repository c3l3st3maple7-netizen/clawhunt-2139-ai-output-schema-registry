# Verification record — #2139 AI output schema registry

Everything below was executed in this repository; the raw outputs are next to this file.

## Environment

| Item | Value |
|---|---|
| Python | 3.12.16 (also exercised on 3.11 by the CI matrix) |
| FastAPI / SQLAlchemy / Alembic | 0.165.0 / 2.1.9 / 1.20.1 |
| jsonschema | 4.26.0 (draft 2020-12 meta-schema) |
| PostgreSQL (live run) | 16.2, server timezone UTC |
| SQLite | 3.46.1 (laptop / clean-room run) |

## 1. Clean room

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m alembic upgrade head
.venv/bin/python -m alembic check
.venv/bin/python -m alembic downgrade base
.venv/bin/python -m alembic upgrade head
.venv/bin/python -m pytest -v
```

Result: `86 passed, 4 skipped` — the four skips are the PostgreSQL-only concurrency
tests, which need a real server. Full log: `docs/test-results.txt`.

## 2. PostgreSQL 16 live

The suite's `engine` fixture uses `TEST_DATABASE_URL` when it is set, so the same tests run
against a real server. Migrations were applied both ways on that server:

```bash
TEST_DATABASE_URL='postgresql+psycopg://postgres@/<db>?host=<socket dir>' \
  python -m alembic upgrade head
python -m alembic check          # No new upgrade operations detected.
python -m alembic downgrade base
python -m alembic upgrade head
TEST_DATABASE_URL=... python -m pytest -v
```

Result: `90 passed, 0 failed`, including
`tests/test_activation.py::test_two_concurrent_activations_leave_one_active_revision`
(two threads activating v2 and v3 at once: both answered `200`, exactly one `active` row,
the other two `retired`). Full log with `select version()`, the `\d` output of all three
tables and the Alembic transcript: `docs/pg16-test-results.txt`.

The schema stores no vectors, so `pgvector` is not required for this ticket; the CI job
still runs inside `pgvector/pgvector:pg16`, matching the platform convention.

## 2b. Adversarial pass (`tests/test_adversarial.py`)

* Malformed schema documents: nested `$defs` errors, `type` array with a non-string, broken
  `required`, `properties` not an object, non-object roots (`null`, string, number, array,
  boolean) → all `400 SCHEMA_DEFINITION_INVALID` with a path; empty/missing request fields
  → `400 REQUEST_INVALID` with the field path.
* Diff corners: nested required fields reported by dotted path, removal reported, diff
  computed against the previous numbered revision, first activation, re-activating a
  retired revision, idempotent re-activation.
* Soft delete: active revision hidden from calls, activation, listing and drafts; the
  catalog key stays occupied, and activating another revision retires the hidden active row
  instead of colliding with it.
* RBAC with a configurable admin role; tenant-scoped listing, call log and draft reads.
* PostgreSQL 16 concurrency: five simultaneous activations and five simultaneous creates
  (separate clients, real server) → no 500, exactly one active revision, versions 1–5
  unique.

## 3. Running service (uvicorn + curl, migrated SQLite)

```bash
export DATABASE_URL='sqlite:///./smoke.db'
export GATEWAY_SERVICE_CREDENTIALS='gateway:gtok,console:atok:gateway_admin'
python -m alembic upgrade head
python -m uvicorn app.api:app --port 8123
```

Observed:

```
POST /api/gw/schemas (admin credential)
201 {"schema":{"schema_id":"ops.event_plan","version":1,"status":"draft",...},"diff":{...}}

POST /api/gw/schemas (json_schema.properties.x.type = "nope")
400 {"error":{"code":"SCHEMA_DEFINITION_INVALID",
     "details":{"errors":[{"path":"/properties/x/type","pointer":"$.properties.x.type",...}]}}}

POST /api/gw/calls
200 {"schema_id":"ops.event_plan","schema_version":1,"call_log_id":"…","json_schema":{…}}

POST /api/gw/calls/gw-smoke-2/drafts {"payload":{"title":123}}
422 {"error":{"code":"DRAFT_SCHEMA_VIOLATION","details":{"schema_version":1,
     "errors":[{"path":"/title","pointer":"$.title","validator":"type",...}]}},"draft":{…}}

GET /docs → 200
```

## 4. Static evidence

* `docs/openapi.json` — identical to the document served at `/openapi.json`
  (`tests/test_openapi.py`).
* `tests/test_postgres_ddl.py` — renders the migration for PostgreSQL offline and asserts
  `UUID`, `JSONB`, `TIMESTAMP WITH TIME ZONE`, both unique constraints, the partial active
  index and the downgrade.
* `tests/test_delivery_contract.py` — no outbound SDK import, secrets only from the
  environment, no committed token or real mailbox, CI covers PostgreSQL 16.

## Not verified here

* A PostgreSQL 16 server managed by the customer (connection string, backup, TLS) — the
  migration and the code are the same ones exercised above.
* The two external tickets S2-IAM and S5-GW-005/027; they are seams, described in the
  README, with in-process stand-ins used by the tests.
