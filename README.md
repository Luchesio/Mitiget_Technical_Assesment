# Mitiget GRC – Audit Finding → Corrective Action Workflow

**Challenge selected: Challenge 4 – Audit finding to corrective action workflow**

A Django REST Framework + PostgreSQL backend for the internal-audit module of a multi-tenant GRC
platform. An auditor raises a finding, management responds with corrective actions, auditors verify
the fix, and every change is recorded in a tamper-evident audit trail that a regulator can trust.

| Requirement from the brief | Where it is implemented | How it is proven |
|---|---|---|
| 1. Model `Finding`, `CorrectiveAction`, append-only `FindingHistory` (who, when, from, to, reason) | `apps/audit/models.py` | `test_database_guards.py` |
| 2. Illegal transitions impossible *regardless of view or admin screen* | Transition table (`state_machine.py`) + model guard + **PostgreSQL trigger** | `test_database_trigger_matches_transition_table` tries all 30 possible state-pair changes in raw SQL |
| 3. API checks transition validity, the user's permission *for that transition*, and records history in the same transaction | `services.transition_finding()` + `POST /findings/{id}/transition/` | `test_state_machine.py`, `test_api.py` |
| 4. Concurrent "verify"/"reopen": exactly one succeeds, the other gets a clear conflict | Row lock + version check → **409 `concurrent_modification`** | `test_concurrency.py` (real threads) and `scripts/race_demo.py` (live HTTP) |
| 5. Overdue query correct across time zones (tenant in Lagos, server in UTC) | `selectors.overdue_corrective_actions()` using `timezone(tenant.tz, now)` in SQL | `test_overdue_timezones.py` (23:00–24:00 UTC edge cases) |

Beyond the brief: tenant isolation enforced down to composite foreign keys, a hash-chained history
with a `verify` endpoint, segregation of duties, `allowed_actions` hints for the UI, an advisory AI
assistant with full audit logging, N+1-free list endpoints with query-count tests, Swagger docs,
Docker and CI. Design reasoning is in **[docs/DESIGN.md](docs/DESIGN.md)**.

---

## Tech stack

Python 3.12+ · Django 5.2 LTS · Django REST Framework · PostgreSQL 16 · drf-spectacular (Swagger) ·
SimpleJWT · django-filter · pytest · Uvicorn (ASGI, any OS) / Gunicorn (WSGI, Linux & Docker)

## Quick start

### Option A – Windows / macOS / Linux, PostgreSQL installed locally

Step-by-step Windows instructions, including installing PostgreSQL: **[docs/SETUP_WINDOWS.md](docs/SETUP_WINDOWS.md)**.

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate      macOS/Linux: source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env                    # Windows: Copy-Item .env.example .env
# create the database (once):  psql -U postgres -c "CREATE USER grc WITH PASSWORD 'grc' CREATEDB;" -c "CREATE DATABASE grc OWNER grc;"
python manage.py migrate
python manage.py seed_demo
uvicorn config.asgi:application --reload           # or: python manage.py runserver
```

### Option B – Docker (PostgreSQL + Gunicorn)

```bash
docker compose up --build
docker compose exec api python manage.py seed_demo
```

Open **http://127.0.0.1:8000/api/docs/** (Swagger UI) · ReDoc at `/api/redoc/` · Django admin at `/admin/`.

## Demo users (`python manage.py seed_demo`)

All passwords are `Passw0rd!` except the platform admin.

| Username | Role | Use it to show |
|---|---|---|
| `auditor.ada`, `auditor.tunde` | Auditor | raise/open/verify/reopen; two auditors for the race |
| `audit.admin` | Audit Admin | send for management response, close |
| `head.payments`, `head.infosec`, `head.claims` | Department heads (finding owners) | add actions, start actions |
| `officer.chioma` | Corrective action owner | complete an action with evidence |
| `apex.superadmin` | Group super admin with **no** audit rights | gets 403 on audit data changes |
| `beta.auditor` | Auditor in another tenant (Beta Bank, London) | gets 404 for every Apex record |
| `admin` / `Admin@12345` | Platform superuser | read-only Django admin |

Seeded findings cover every state, including one with an **overdue** corrective action and one
ready to verify.

## Walkthrough in Swagger

1. `POST /api/v1/auth/token/` with `{"username": "auditor.ada", "password": "Passw0rd!"}` → copy `access`.
2. Click **Authorize**, paste the token.
3. `GET /api/v1/findings/` → pick *"Cash vault dual-control log not maintained"*; note its `version`.
4. `GET /api/v1/findings/{id}/` → `allowed_actions` shows `verify` is enabled for Ada.
5. `POST /api/v1/findings/{id}/transition/` with `{"action": "verify", "version": <version>}` → `verified`.
6. Repeat the same request → **409 `concurrent_modification`** (your version is now stale).
7. `GET /api/v1/findings/{id}/history/` and `/history/verify/` → the audit trail and its hash-chain check.
8. `GET /api/v1/dashboard/` → overdue actions; add `?as_of=2026-12-06T23:30:00Z` to see Lagos-vs-UTC.
9. `POST /api/v1/findings/{id}/ai/suggestions/` → advisory AI remediation plan.

## Live concurrency demo

With the server running and demo data seeded:

```bash
python scripts/race_demo.py --rounds 3
```

```
  A. Two auditors click VERIFY at the same moment
    auditor.ada    verify   v6  HTTP 409 -> concurrent_modification
    auditor.tunde  verify   v6  HTTP 200 -> verified (v7)
    PASS: 1 succeeded, 1 got 409 Conflict
```

## API overview

| Method & path | Purpose |
|---|---|
| `POST /api/v1/auth/token/`, `/auth/token/refresh/`, `GET /auth/me/` | JWT login, refresh, current user |
| `GET /api/v1/org-nodes/`, `/users/` | Tenant hierarchy and users (to pick departments / owners) |
| `GET, POST /api/v1/findings/` | List (filters: `state`, `severity`, `department`, `org_node` incl. descendants, `has_overdue_actions`, `search`) / raise |
| `GET, PATCH /api/v1/findings/{id}/` | Detail with actions + `allowed_actions`; edit draft/open (versioned) |
| `POST /api/v1/findings/{id}/transition/` | `open`, `request_response`, `start_actions`, `verify`, `close`, `reopen` |
| `GET /api/v1/findings/{id}/history/`, `/history/verify/` | Audit trail; tamper check |
| `GET, POST /api/v1/findings/{id}/actions/` | List / add corrective actions |
| `GET, PATCH /api/v1/corrective-actions/{id}/`, `POST …/complete/` | Actions (`?overdue=true`, `?mine=true`) |
| `GET /api/v1/dashboard/` | Counts and overdue actions (`?org_node=`, `?as_of=`) |
| `POST /api/v1/findings/{id}/ai/suggestions/`, `/ai/summary/` | Advisory AI |
| `GET /api/health/` | Liveness + DB check |

### Error format

Every error has the same shape so clients can branch on `code`:

```json
{"error": {"code": "concurrent_modification", "message": "...", "details": {"your_version": 7, "current_version": 8}}}
```

| HTTP | `code` | Meaning |
|---|---|---|
| 400 | `validation_error` | Bad input (e.g. missing reopen reason, due date in the past) |
| 403 | `forbidden`, `transition_forbidden` | You may not do this (details say what is required) |
| 404 | `not_found` | Does not exist **or belongs to another tenant** (never revealed) |
| 409 | `concurrent_modification` | Someone changed it after you loaded it |
| 409 | `invalid_transition` | Not allowed from the current state |
| 409 | `resource_busy` | Another request held the lock longer than `TRANSITION_LOCK_TIMEOUT` |
| 422 | `transition_precondition_failed` | E.g. verify while actions are still open |
| 428 | `version_required` | Send `version` or `If-Match` |

## Tests

```bash
pytest                       # 70 tests, needs PostgreSQL (the suite exercises triggers and real row locks)
ruff check . && ruff format --check .
```

| File | Covers |
|---|---|
| `test_state_machine.py` | Legal path, illegal transitions, per-transition permissions, guards, reasons, versions |
| `test_database_guards.py` | Model guard, triggers (all 30 state-pair changes), append-only history, hash-chain tamper detection, composite tenant FKs |
| `test_concurrency.py` | Two threads/connections released together → exactly one wins |
| `test_overdue_timezones.py` | Lagos vs UTC boundary, per-tenant zones, days overdue |
| `test_query_counts.py` | Query count constant as rows grow (no N+1) |
| `test_api.py` | Tenant isolation, error envelope, ETag/If-Match, action rules, AI fallback and validation |

## Project layout

```
config/                 settings, urls, asgi (uvicorn), wsgi (gunicorn)
apps/core/              base model, domain errors, API error handler, health check
apps/tenancy/           Tenant, OrgNode (materialised-path tree), reusable tenant-scoped QuerySet
apps/accounts/          custom User (tenant-bound), JWT login, /me
apps/audit/
  models.py             Finding, CorrectiveAction, FindingHistory, AIInteraction
  state_machine.py      the transition table (single source of truth) + guards
  policies.py           composable "who may do it" rules
  services.py           all writes: lock → permission → version → state → guards → update → history
  selectors.py          all reads: overdue (tz-aware), list annotations, dashboard
  history.py            hash-chained append + verification
  ai/                   provider adapter, prompts, orchestration with fallback
  migrations/0002_database_guards.py   triggers + composite tenant FKs
scripts/race_demo.py    live concurrency demo
docs/                   DESIGN.md, SETUP_WINDOWS.md
```

## Configuration

See `.env.example`. Key settings: `DATABASE_URL`, `SECRET_KEY`, `DEBUG`, `TRANSITION_LOCK_TIMEOUT`,
and the optional AI settings `AI_API_KEY`, `AI_BASE_URL`, `AI_MODEL` (any OpenAI-compatible endpoint).
Without an API key the assistant uses a deterministic rule-based fallback.
