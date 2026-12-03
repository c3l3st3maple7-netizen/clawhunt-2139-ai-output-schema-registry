# AI output schema registry — versions, activation and feature binding

A feature route points at a `schema_id`, never at a version. The registry keeps every
revision, allows exactly one to be active per tenant and schema, and the gateway resolves
the active revision at call time. The version a call actually used is pinned on the call
log, and the draft produced from that call inherits the same version — even if a newer
revision is activated while the draft is still in review.

* Python 3.11+ / FastAPI / SQLAlchemy 2 / Alembic / PostgreSQL 16 (SQLite for a laptop run).
* Validation is `jsonschema` draft 2020-12: the schema document against the meta-schema
  **before** it is stored, and, downstream, the model output against the schema.
* Configuration and credentials come from environment variables only; no outbound
  third-party SDK, no real personal or company data, no client name anywhere.

## Quick start

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt

export DATABASE_URL='sqlite:///./local.db'
export GATEWAY_SERVICE_CREDENTIALS='gateway:dev-token,console:admin-token:gateway_admin'
.venv/bin/python -m alembic upgrade head
.venv/bin/python -m uvicorn app.api:app --port 8002
# interactive contract: http://127.0.0.1:8002/docs
```

The first credential (`gateway`) is read-only; the second is issued the `gateway_admin`
role and is the only one that can write. A credential with no role suffix keeps the
read-only `gateway_service` role.

```bash
H='-H X-Service-Name:console -H X-Service-Token:admin-token -H Content-Type:application/json'
curl -s $H localhost:8002/api/gw/schemas -d '{
  "org_id":"55555555-5555-4555-8555-555555555555",
  "site_id":"66666666-6666-4666-8666-666666666666",
  "schema_id":"ops.event_plan",
  "json_schema":{"type":"object","additionalProperties":false,
                 "required":["title","agenda"],
                 "properties":{"title":{"type":"string","minLength":2},
                               "agenda":{"type":"array","items":{"type":"string"}}}},
  "changelog":"first revision"}'
# 201 {"schema":{"schema_id":"ops.event_plan","version":1,"status":"draft",...},"diff":{...}}
```

## How a revision moves

```
draft --activate--> active      (the previously active revision becomes retired)
```

`POST /api/gw/schemas` validates the document against the draft 2020-12 meta-schema and
stores it as `draft`. A malformed *schema document* is `400` with a location; a request
that is missing a field is `400 REQUEST_INVALID` with the field path. `POST /api/gw/schemas/{schema_id}/versions/{version}/activate`
retires the current active revision and activates the target **in one transaction**, then
returns the difference in required fields against the previous revision:

```json
{"schema_id": "ops.event_plan", "version": 2, "status": "active", "retired_version": 1,
 "diff": {"base_version": 1,
          "required_added": ["start_date", "venue"],
          "required_removed": ["agenda"],
          "required_unchanged": ["title"],
          "properties_added": ["start_date", "venue"],
          "properties_removed": ["agenda"],
          "required_added_nested": [],
          "required_removed_nested": ["address.city"]}}
```

`schema_id` is the platform-wide catalog key: `(schema_id, version)` is unique across the
whole table, exactly as the ticket specifies, and the row's `org_id` records which tenant
owns the key. Another tenant cannot add a revision to it (`409`) or activate it (`404`).

"One active revision per schema" is enforced by the database, not only by this code: a
partial unique index `uq_gw_output_schemas_one_active ON (schema_id) WHERE
status = 'active'` makes a second active row impossible. The service flushes the
retirement before the activation so the index is never momentarily violated; on
PostgreSQL a transaction-scoped advisory lock (`pg_advisory_xact_lock(hashtext(org_id || ':' ||
schema_id))`) serialises concurrent activations of the same schema, and a unique-index
collision is retried and then reported as `409 ACTIVATION_CONFLICT`, never a 500.

## A bad schema is refused where it is wrong

```
POST /api/gw/schemas  {"json_schema": {"type": "object",
                                       "properties": {"x": {"type": "not-a-type"}}}}
→ 400 SCHEMA_DEFINITION_INVALID
  {"errors": [{"path": "/properties/x/type", "pointer": "$.properties.x.type",
               "validator": "anyOf", "message": "'not-a-type' is not valid under any of the given schemas"}]}
```

Nothing is stored on a refusal. A document that is not a JSON object (a list, a number)
is refused the same way with `path: "/"`; a broken `required` names `/required`. The
request field is typed loosely on purpose so these documents reach the validator instead
of being turned into a schema-free parse error by request parsing.

## The call log and the draft

A feature route holds a `schema_id`. `POST /api/gw/calls {org_id, site_id, feature_code,
schema_id, gw_request_id}` resolves the active revision, writes `gw_call_log` with
`schema_id` + `schema_version`, and returns the schema so the caller can validate the
model's output. A feature therefore picks up an activation on its next call, with no
deploy.

`POST /api/gw/calls/{gw_request_id}/drafts {payload}` stores the draft that call produced,
with `schema_version` copied from the call log — **not** re-resolved from the current
active revision — and validates the payload against that exact revision:

```json
{"draft_id":"…","gw_request_id":"gw-req-41","schema_id":"ops.event_plan",
 "schema_version":1,"status":"invalid",
 "errors":[{"path":"/agenda","pointer":"$.agenda","validator":"type",
            "message":"'not-a-list' is not a JSON array"}]}
```

A violating draft is stored as `invalid` (the review queue needs to see it) and answered
with `422 DRAFT_SCHEMA_VIOLATION` carrying every error location.

| Method | Path | Who |
|---|---|---|
| POST | `/api/gw/schemas` | credential issued an admin role (`gateway_admin`) |
| POST | `/api/gw/schemas/{schema_id}/versions/{version}/activate?org_id=` | admin role |
| GET | `/api/gw/schemas?org_id=&schema_id=&status=` | any gateway service credential |
| POST | `/api/gw/calls` | any gateway service credential |
| GET | `/api/gw/calls/{gw_request_id}?org_id=` | any gateway service credential |
| POST | `/api/gw/calls/{gw_request_id}/drafts` | any gateway service credential |
| GET | `/api/gw/calls/{gw_request_id}/drafts` | any gateway service credential |
| GET | `/api/gw/drafts/{draft_id}` | any gateway service credential |

`GET /api/gw/schemas` without `org_id` is the service-level view across tenants (the
gateway console); with `org_id` it is tenant-scoped.

The diff reports top-level `required` changes in `required_added` / `required_removed`, and
required fields inside object properties as dotted paths in `required_added_nested` /
`required_removed_nested` (for example `address.city`), so a change buried in an object is
not invisible in the activation summary. Arrays of objects are not traversed: a path into
an array item is not a field of the instance. Error bodies are one shape:
`{"error": {"code", "message", "details"}}` with `400`, `401`, `403`, `404`, `409`, `422`.

## Tables

`gw_output_schemas`: `schema_id`, `version` (>= 1), `json_schema` (JSONB), `status`
(`draft` / `active` / `retired`), `changelog`, `activated_at`, the seven unified columns
(`id` UUID, `org_id`, `site_id`, `created_at`, `created_by`, `updated_at`, `deleted_at`),
unique `(schema_id, version)`, unique active partial index on `(schema_id)`.

`gw_call_log`: `gw_request_id` (unique), `feature_code`, `schema_id`, `schema_version`,
`outcome`, the seven unified columns.

`gw_drafts`: `gw_request_id` (FK → `gw_call_log.gw_request_id`), `schema_id`,
`schema_version`, `payload` (JSONB), `status` (`valid` / `invalid`), `errors` (JSONB), the
seven unified columns.

### Migrations

```
213900a1b2c3  gw_output_schemas + gw_call_log (submitted registry)
213900a1b2c4  gw_drafts (draft pinned to the call's revision)
```

`alembic upgrade head`, `alembic downgrade base` and `alembic check` are all exercised in
the test suite and in CI. The PostgreSQL DDL is rendered offline and asserted too:
`UUID`, `JSONB`, `TIMESTAMP WITH TIME ZONE`, the unique constraints and the partial
active index.

## Acceptance criteria → where each is checked

| # | Criterion | Test |
|---|---|---|
| 1 | A schema that fails the draft 2020-12 meta-schema is `400` with the error location | `tests/test_metaschema.py::test_an_illegal_type_keyword_is_400_with_its_location`, `::test_a_broken_required_is_400_with_its_location`, `::test_a_schema_document_that_is_not_an_object_is_400_not_422`, `::test_a_scalar_schema_document_is_400_with_a_location` |
| 2 | After activation the old revision is `retired`; only one `active` per `schema_id` (database assertion) | `tests/test_activation.py::test_activation_retires_the_previous_revision` (reads the rows back), `::test_only_one_active_revision_can_exist_in_the_database` (the partial index refuses two), `::test_two_concurrent_activations_leave_one_active_revision` (real PG16, two threads) |
| 3 | The activation response lists required fields added and removed versus the previous revision | `tests/test_activation.py::test_activation_reports_added_and_removed_required_fields`, `::test_first_activation_has_an_empty_diff` |
| 4 | The call log records the `schema_version` used (integration test) | `tests/test_call_log.py::test_a_call_resolves_the_active_revision_and_logs_it`, `::test_the_next_call_after_activation_uses_the_new_revision`, `tests/test_drafts.py::test_a_draft_keeps_the_revision_of_its_own_call_after_an_activation` |

## Verification results

* Clean virtualenv (`python3 -m venv`, only `requirements-dev.txt`):
  **86 passed, 4 skipped** (`docs/test-results.txt`). The four skips are the
  PostgreSQL-only concurrency tests, which require `TEST_DATABASE_URL`.
* Real **PostgreSQL 16.2** (server started locally, `TEST_DATABASE_URL` pointing at it):
  `alembic upgrade head` → `alembic check` → `alembic downgrade base` → `alembic upgrade
  head`, then **90 passed, 0 failed** — including the concurrent activation test
  (`docs/pg16-test-results.txt`).
* CI definition in `docs/ci.yml`: SQLite on Python 3.11/3.12, plus a `pgvector/pgvector:pg16`
  service container running the same Alembic round-trip and pytest. Copy it to
  `.github/workflows/ci.yml` in the deployment repository to enable it.
* An adversarial pass (`tests/test_adversarial.py`) covers deeply nested invalid `$defs`,
  wrong `type`, broken `required`, non-object roots, empty bodies, nested-required diffs,
  re-activation and idempotency, soft-deleted revisions (calls, activation, drafts,
  catalog key), RBAC with a configurable admin role, tenant isolation, and 5-thread
  concurrent activation/creation on PostgreSQL 16 (no 500, exactly one active).
* `docs/openapi.json` is byte-for-byte the document the service serves
  (`tests/test_openapi.py`); regenerate with `python3 scripts/export_openapi.py`.

## Environment variables

| Name | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | `sqlite:///./poc.db` | PostgreSQL 16 in the customer account |
| `GATEWAY_SERVICE_CREDENTIALS` | *(empty)* | `name:token[:role;role]` entries; empty means every call is `401` |
| `GATEWAY_ADMIN_ROLES` | `gateway_admin` | roles allowed to create and activate revisions |

There is no secret, token or password in the repository, and nothing about the deployment
is read from a file. `pgvector` is a platform convention; this ticket stores no vectors,
so the schema needs no extension — it runs on a plain PostgreSQL 16.

## Integration points owned by other tickets

* **S2-IAM** owns identities and roles. `require_admin` in `app/api.py` and
  `Settings.authenticate` in `app/config.py` are the seam: replace them with
  `iam.check(actor, "gateway.schema.write", org_id)`. The role is carried by the
  credential, not by a caller-supplied header, so a client cannot promote itself.
* **S5-GW-005 (feature routes)** owns `feature_code → schema_id`; the call body carries
  both today so this ticket can be integrated before that table exists.
* **S5-GW-027 (draft enqueue)** takes `schema_id` / `schema_version` from the same
  resolution (`app/gateway.resolve_for_call`).
* **The admin console** is another ticket; the API above is its contract.

## Design decisions and limits

* A registry entry must be a JSON object. JSON Schema also allows boolean schemas
  (`true` / `false`); they are refused here with `400` and a location, because the
  registry's own contract (identity, changelog, required-field diff) only makes sense for
  object documents.
* Activating a `retired` revision is allowed and is how a rollback is expressed; the diff
  is always computed against the previous *numbered* revision.
* Deletion is soft (`deleted_at`); no endpoint deletes a revision in this ticket.
* Payload validation is structural (types, required, formats where declared). Business
  rules such as "the date must be in the future" belong to the feature that owns the
  schema.

## Security and reproducibility notes

* The repository is public **because the delivery requires it** (public repository, anonymous
  read). It contains only fictional data (`ops.event_plan`, `Hall B`, `alice@example.test`) and
  no real personal or company data, no client name and no credential; the contract test scans
  every text file for platform tokens, GitHub tokens, cloud keys and real mailbox domains.
* Production secrets are environment-only and never written to the repository, the image or a
  log. The sample tokens in Quick start are local-only: a deployment token must be a
  high-entropy secret (32+ random bytes) and rotated like any other credential. The service
  makes no outbound network call.
* The delivered commit is immutable; the `main` head can move if review fixes are pushed, so
  review the pinned commit hash named in the delivery.
* SQLite is a laptop convenience: the partial index needs SQLite >= 3.8 (Python 3.11+ ships a
  newer one). The acceptance evidence is the PostgreSQL 16 run.
* `requirements.txt` lists minimum versions; `requirements-lock.txt` pins the exact versions of
  the clean-room run for a reproducible install, and `pyproject.toml` declares the package
  (`pip install .` works too).

## Not in scope

No model call, no prompt work, no UI, no schema editor, no cross-org sharing of schemas.
