# Design notes – Challenge 4: Audit finding → corrective action workflow

This document explains the *why* behind the code: the problem as I understood it, the options I
considered, what I chose and what I would do next.

## 1. The problem in one paragraph

An auditor records a finding (a control weakness). Management fixes it through one or more
corrective actions with owners and due dates. Auditors verify the fix. Regulators will later ask
**who changed what, when and why**, so the trail must be complete and trustworthy. Two people can act
on the same finding at the same instant, and "overdue" must be judged in the tenant's calendar
(Lagos), not the server's (UTC).

The hard parts are therefore **integrity** (no illegal state, no lost update, no missing or
rewritten history) and **correctness at the edges** (concurrency, time zones, tenancy). The design
focuses on those rather than on CRUD breadth.

## 2. Architecture

```mermaid
flowchart LR
    C[Client / Swagger] -->|JWT| V[Views<br/>thin HTTP layer]
    V -->|validated input| S[Services<br/>all writes]
    V --> Q[Selectors<br/>all reads]
    S --> SM[State machine<br/>transition table + guards]
    S --> P[Policies<br/>who may do it]
    S --> H[History<br/>hash-chained append]
    S --> M[(PostgreSQL)]
    Q --> M
    M -. triggers + composite FKs .-> M
    V --> AI[AI assistant<br/>advisory only] --> LLM[(Any OpenAI-compatible LLM<br/>or rule-based fallback)]
```

* **Views** translate HTTP ⇄ Python and nothing else.
* **Services** (`apps/audit/services.py`) own every write and every business rule. They raise plain
  Python domain errors (`apps/core/errors.py`), so they can be reused from the admin, management
  commands or a background worker; one exception handler maps them to HTTP.
* **Selectors** (`apps/audit/selectors.py`) own read queries: tenant scoping, annotations, the
  time-zone-aware overdue logic. This is a light CQRS split: reads can be optimised without touching
  rules, and rules can't be bypassed by a clever read.
* **The database is the last line of defence**, not just storage (section 4).

## 3. Data model

```mermaid
erDiagram
    TENANT ||--o{ ORG_NODE : owns
    TENANT ||--o{ USER : employs
    ORG_NODE ||--o{ ORG_NODE : parent_of
    ORG_NODE ||--o{ FINDING : "audited department"
    USER ||--o{ ORG_NODE : heads
    FINDING ||--|{ CORRECTIVE_ACTION : "fixed by"
    FINDING ||--|{ FINDING_HISTORY : "ledger"
    FINDING ||--o{ AI_INTERACTION : "AI log"
    USER ||--o{ CORRECTIVE_ACTION : owns

    FINDING {
      uuid id
      uuid tenant_id
      uuid department_id
      string state
      int version "optimistic lock"
      string severity
    }
    CORRECTIVE_ACTION {
      uuid id
      uuid tenant_id
      uuid finding_id
      uuid owner_id
      date due_date "tenant-local calendar date"
      string status
    }
    FINDING_HISTORY {
      bigint id
      int sequence "1,2,3 per finding"
      string event_type
      string from_state
      string to_state
      uuid actor_id
      text reason
      jsonb changes "field diff"
      string prev_hash
      string hash
    }
```

Key choices:

* **Finding is the aggregate root.** Corrective actions and history are only changed *through* their
  finding: the service locks the finding row, bumps its `version`, and appends history. One lock
  therefore protects the whole aggregate (e.g. "verify" cannot race with "add a new action").
* **`tenant_id` is denormalised onto every business table.** It makes tenant filtering a single
  indexed predicate and lets the database enforce tenant consistency (section 8).
* **UUID primary keys** prevent enumerating other tenants' records.
* **Nothing is ever deleted.** There is no DELETE endpoint; FKs are `PROTECT`. A GRC system is a
  system of record.
* **Hierarchy (thin slice of Challenge 1):** adjacency list (`parent`) + materialised `path`
  (`"<sub>/<branch>/<division>/"`). A node plus all descendants is one indexed `LIKE 'prefix%'`
  query (with `varchar_pattern_ops`). The tree is shallow and read-heavy, which is where a
  materialised path is the simplest fast option; moving a subtree rewrites descendants' paths in one
  `UPDATE`.

## 4. The state machine – "impossible regardless of which view or admin screen is used"

```mermaid
stateDiagram-v2
    [*] --> draft
    draft --> open: open (Auditor)
    open --> management_response: request_response (Audit admin)
    management_response --> action_in_progress: start_actions (Finding owner, ≥1 open action)
    action_in_progress --> verified: verify (Auditor, all actions complete, not the owner)
    verified --> closed: close (Audit admin)
    verified --> open: reopen (Auditor, reason required)
    closed --> [*]
```

The transition table in `state_machine.py` is **data, not if/else code**: each `Transition` has a
source, target, policy (who), guards (preconditions) and `requires_reason`. The same table drives
enforcement, error messages and the `allowed_actions` list returned to clients.

"Impossible regardless of the view" means rules cannot live only in a view or serializer, because
there are other ways to write a row: the Django admin, a management command, a shell session,
`QuerySet.update()`, a future microservice, raw SQL. I used three layers:

| Layer | What it stops | Why it is needed |
|---|---|---|
| **Service** `transition_finding()` | Wrong state, wrong user, failed guard, stale version | The only code path that changes `state`; full business context (who, why) |
| **Model** `Finding.save()` | Any `save()` that changes `state`; creating a non-draft finding | Catches the admin and ad-hoc scripts. The admin is also read-only for audit data |
| **PostgreSQL trigger** `audit_finding_guard` | Any `UPDATE` to an illegal (from, to) pair, a state change without a version bump, a tenant change | `QuerySet.update()` and raw SQL skip `save()`. Only the database sees every write |

The trigger knows *which edges* are legal but not *who* may use them. Permissions need business
context (department heads, roles), which belongs in the application. The two copies of the edge list
are kept in sync by `test_database_trigger_matches_transition_table`, which tries all 30 possible (from, to)
pairs in raw SQL and asserts exactly the six legal ones pass.

*Alternative considered:* `django-fsm`. It is a neat decorator API but it is Python-only, so
`QuerySet.update()` and SQL bypass it. I preferred an explicit table I can mirror in the database
and explain line by line.

## 5. Permissions per transition

Policies (`policies.py`) are small composable objects: `HasPermission("audit.verify_finding")`,
`IsFindingOwner()`, `AllOf`, `AnyOf`, `Not`.

* **Role-based** rights use Django permissions with the brief's exact names (`audit.create_finding`,
  …), grouped into *Auditor* and *Audit Admin* roles that are created automatically after `migrate`
  (`roles.py`).
* **Relationship-based** rights come from the data: the *finding owner* is the head of the audited
  department, and an action can be completed by its owner.
* **Segregation of duties:** `verify` = `AllOf(HasPermission(verify), Not(IsFindingOwner))`. Even if
  a department head also holds auditor rights, they cannot verify their own remediation. This is a
  classic audit requirement that the brief implies but doesn't state.
* The **tenant super admin** has no audit permissions, so they get 403. This follows Challenge 2's
  rule that super admins manage structure, not module data.
* **Check order:** permission → version → state → reason → guards. Permission comes first so that a
  user who may not act learns nothing about the record's current state.

## 6. Concurrency – "only one of the concurrent requests may succeed"

### The failure modes

1. **Race inside the database:** two requests read `state = action_in_progress` at the same time;
   both pass validation; both write. Result: two "verified" history rows, or verify and reopen both
   applied.
2. **Lost update across requests:** auditor B loaded the page a minute ago, A has since verified it,
   B now clicks "reopen". With row locking alone, B's request runs *after* A's and succeeds: B
   reopened a finding they never saw as verified. This race is invisible to the database.

### The solution: pessimistic lock + optimistic version

```mermaid
sequenceDiagram
    participant A as Auditor A (verify, v6)
    participant B as Auditor B (verify, v6)
    participant DB as PostgreSQL
    A->>DB: BEGIN; SELECT … FOR UPDATE (finding)
    B->>DB: BEGIN; SELECT … FOR UPDATE (finding)
    Note over B,DB: B waits for A's row lock (max lock_timeout)
    A->>DB: version == 6 ✔ state ok ✔ guards ✔
    A->>DB: UPDATE … SET state='verified', version=7 WHERE id=… AND version=6
    A->>DB: INSERT history (seq n+1, hash chained); COMMIT
    DB-->>A: 200 OK (v7)
    DB-->>B: lock acquired, row now v7
    B->>DB: version 6 ≠ 7 → ROLLBACK
    DB-->>B: 409 concurrent_modification (current_version 7, last change by A)
```

* **`SELECT … FOR UPDATE`** on the finding serialises writers on the same aggregate. It also makes
  "check guards, update, append history" atomic, and it serialises the history sequence and hash
  chain.
* **`version`** (optimistic locking) catches the lost-update case: every write must say which version
  it was based on (`version` in the body or HTTP `If-Match`; GET returns an `ETag`). A missing version
  is **428 Precondition Required**, a stale one is **409 Conflict**. The 409 body says who changed it
  and to what, so the UI can say *"Tunde verified this 2 seconds ago"*.
* The final write is still a **conditional `UPDATE … WHERE version = ?`**, a second safety net for
  any future code path that forgets the lock.
* **`lock_timeout`** (default 5 s, `SET LOCAL`) bounds how long a request waits behind another, so a
  stuck transaction can't exhaust the web workers. A timeout becomes 409 `resource_busy`.

*Alternatives considered:*
* *Optimistic only* (no row lock): fine for state, but guards (e.g. "all actions complete") could be
  invalidated by a concurrent action change between the check and the update.
* *`SELECT … FOR UPDATE NOWAIT`:* fails instantly instead of queueing. That is simpler, but the loser
  gets a vague "busy" error rather than an accurate "already verified by A".
* *SERIALIZABLE isolation:* correct, but raises serialisation failures that must be retried
  everywhere, and it still doesn't solve the cross-request lost update.

**Proof:** `test_concurrency.py` releases two threads, each with its own DB connection, at the same
instant through a `threading.Barrier`. `scripts/race_demo.py` does the same over HTTP against a
multi-worker server. Both show exactly one success and one 409 in every round.

## 7. Audit trail – who, when, from, to, reason

* **Same transaction:** the history row is written inside the same transaction as the change. There
  is never a state change without history, or history without the change.
* **Append-only at three levels:** the model refuses `save()` on existing rows and `delete()`; the
  queryset refuses `update()` and `delete()`; a PostgreSQL trigger rejects `UPDATE` and `DELETE`.
* **Tamper-evident hash chain:** each entry stores `hash = sha256(prev_hash + canonical_json(entry))`.
  If anyone with direct database access (who could disable the trigger) edits or deletes an old row,
  every later hash stops matching. `GET /findings/{id}/history/verify/` recomputes the chain and
  reports the first broken entry. A test simulates exactly this.
* **Everything is traced, not just transitions:** edits (with field-level diffs), actions added,
  changed or completed, and AI calls (in `AIInteraction`). Moving a due date requires a reason,
  because deadline-shifting is a classic audit red flag.

*Limits, stated honestly:* a hash chain is tamper-*evident*, not tamper-*proof*. Someone who rewrites
the whole chain can recompute it. The next step is to anchor each finding's head hash outside the
database (WORM storage, a daily signed digest to the regulator, or a timestamping service), and to
give the application's DB role only `INSERT/SELECT` on the history table.

## 8. Multi-tenancy

Model: **shared database, shared schema, `tenant_id` on every row.** It is the simplest to operate
and to report across, and it suits a SaaS with many mid-size tenants.

* `TenantScopedQuerySet.for_user(user).within(node)` is the single reusable entry point for reads, so
  views can't forget the tenant filter. `within(node)` adds "this node and its descendants".
* Records from another tenant return **404, never 403**, so their existence isn't revealed.
  Serializer relation fields are tenant-scoped too ("object does not exist").
* **The database enforces tenant consistency with composite foreign keys:**
  `(tenant_id, department_id) → org_node(tenant_id, id)`, and likewise for actions → finding,
  action owner → user, history → finding. Even an application bug cannot attach a finding to another
  tenant's department or assign an action to another tenant's user. A trigger also makes
  `finding.tenant_id` immutable.

*Next step:* PostgreSQL **Row-Level Security** with `SET app.tenant_id` per request. That would make
the database itself filter every query, as defence in depth against a forgotten `for_user()`.

## 9. Time zones – overdue in Lagos while the server runs in UTC

* **What a due date is:** a *calendar date in the tenant's business time zone* ("due 30 June"), so it
  is stored as a `DateField`, not a timestamp. Storing midnight-UTC timestamps is the classic bug: it
  shifts deadlines by the UTC offset.
* **What "overdue" is:** `status = open AND due_date < today-in-the-tenant's-zone`. The server stores
  and computes instants in UTC (`USE_TZ = True`, `TIME_ZONE = "UTC"`); each tenant has an IANA zone
  (`Africa/Lagos`).
* **Implementation:** PostgreSQL computes the tenant-local date per row:

  ```sql
  WHERE a.status = 'open'
    AND a.due_date < (timezone(t.timezone, %(now)s::timestamptz))::date
  ```

  One query is correct for every tenant at once, including zones with daylight saving
  (Europe/London in the tests). `now` is a parameter, so tests and the dashboard's `?as_of=` can
  replay any instant.
* **The edge case the brief is pointing at:** between 23:00 and 24:00 UTC it is already *tomorrow*
  in Lagos. An action due 6 Dec is overdue at 23:30 UTC on 6 Dec. Comparing with the server's UTC
  date gets this wrong, and a test demonstrates both the naive bug and the fix.
* Input validation ("due date can't be in the past") also uses the tenant's local date.
* A partial index `(tenant_id, due_date) WHERE status = 'open'` serves the query.

## 10. Performance and "no N+1"

* List endpoints use `select_related` for to-one relations (department, its head, creator) and
  aggregate annotations for counts (`COUNT(...) FILTER (WHERE ...)` for total, open and overdue
  actions). The page is one SQL query regardless of size.
* **How it is proven:** `test_query_counts.py` measures queries with `CaptureQueriesContext` at two
  data sizes and asserts the counts are equal. In production you would also check `EXPLAIN ANALYZE`
  and watch query counts per request in APM.
* Indexes match the access paths: `(tenant, state)`, `(tenant, severity)`, the partial overdue index,
  `(owner, status)` for "my actions", and `path varchar_pattern_ops` for subtree queries.

## 11. AI assistant

The email asked for AI. In a regulated GRC context, *how* AI is used matters as much as what it does:

| Principle | Implementation |
|---|---|
| Advisory, human in the loop | Endpoints only return suggestions; nothing is created or transitioned |
| Traceable | Every call is logged in `AIInteraction`: requester, provider, model, prompt version, sha256 of the exact prompt, output, latency, fallback reason |
| Validated | Model output must pass a schema (severity enum, bounded lists, 1–365 days). Dates are computed by the server in the tenant's calendar, never trusted from the model |
| Grounded | The regulator summary gets only the ledger's timeline as facts, and the verifiable timeline is returned alongside the prose |
| Prompt-injection aware | Finding text is wrapped in tags and declared to be data; output is parsed, never executed |
| Resilient | No key, timeout, HTTP error or invalid JSON → deterministic rule-based answer, flagged `used_fallback` |
| Vendor-neutral | One adapter for any OpenAI-compatible API (OpenAI, Groq, Gemini, Ollama for on-prem / data-residency) |
| Data-minimising | Only title, description, severity and department name are sent; no user names |
| Rate-limited | DRF scoped throttle `ai` (default 30/hour/user) |

## 12. API design choices

* **One transition endpoint** (`POST /findings/{id}/transition/ {action, version, reason}`) maps 1:1
  to the transition table, so adding a transition means adding a table row, not a new route.
* **`allowed_actions`** on the detail response tells the client which buttons to show for *this* user
  now, and why a disabled one is blocked (for example "1 of 2 corrective actions are still open").
* **Consistent error envelope** with machine-readable `code`s (README has the full table).
* **Versioned URLs** (`/api/v1/`), JWT for API clients, session auth for the admin, OpenAPI 3 schema
  validated in CI with zero warnings.

## 13. What I would do next

1. PostgreSQL Row-Level Security per tenant, and a least-privilege DB role (no `UPDATE/DELETE/TRUNCATE`
   on history).
2. Anchor history head hashes externally (WORM bucket or signed daily digest).
3. A transactional outbox → events (`finding.verified`, `action.overdue`) → Celery workers for
   notifications, SLA escalation emails and a nightly overdue digest in each tenant's morning.
4. Evidence attachments on action completion (S3 with object lock, virus scan, checksum stored in
   history).
5. Full Challenge 2 model: tenant-scoped permission grants limited to a hierarchy subtree, and module
   licensing checks in the policy layer.
6. Idempotency keys on POSTs, OpenTelemetry tracing and structured JSON logs with request IDs.
