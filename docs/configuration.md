# Configuration reference

Nobody hand-writes this file. `raceguard init` generates it from a scan: routes
from decorators, payloads from the endpoint's Pydantic request model, seed rows
from the SQLAlchemy model with boundary values filled in, and invariants from
schema constraints. You then edit auth and the specifics.

Schema version 1 keeps working across all 1.x releases.

```yaml
version: 1

app:
  module: "shop.main:app"                    # for inprocess mode
  start: "uvicorn shop.main:app --host 0.0.0.0 --port 8000 --workers 4"
  dockerfile: "Dockerfile"                   # optional, for container mode
  health_path: "/health"
  base_url: "http://localhost:8000"
  database_url_env: "DATABASE_URL"
  database_url_driver: "asyncpg"             # see note below
  migrate: "alembic upgrade head"
  test_command: "pytest -q"
  thread_pool_size: 40                       # informational; warns on concurrency

database:
  image: "postgres:17-alpine@sha256:<digest>"
  extensions: ["pgcrypto"]

defaults:
  mode: container                            # container | inprocess
  trials: 20
  concurrency: 8
  sync: barrier                              # barrier | last_byte | single_packet
  amplify: true
  amplify_ms: 25
  trial_timeout_s: 30
  target_budget_s: 300

governor:
  max_global_concurrency: 16
  min_trial_spacing_ms: 250
  max_requests_per_run: 5000
  respect_rate_limit_headers: true

synth:
  provider: none                             # none | claude | openai | command
  critic_enabled: true

targets:
  - id: purchase
    route: "POST /orders"
    handler: "shop/routes/orders.py::create_order"
    spec: "an order must never reduce stock below zero"
    payload: { item_id: 1, qty: 1 }
    headers: { Authorization: "Bearer ${RG_TEST_TOKEN}" }
    seed:
      items:
        - { id: 1, sku: "ABC", stock: 1 }
    invariant:
      kind: non_negative
      table: items
      column: stock
    concurrency: 2
    trials: 30

hygiene:
  enabled: true

suppress:
  - handler: "shop/routes/admin.py::bulk_import"
    rule: oversell
    reason: "single admin caller, serialised upstream by the import queue"
```

## `app.database_url_driver`

The SQLAlchemy driver your application expects in its URL, such as `asyncpg` or
`psycopg`. Leave it unset for a synchronous app and the URL arrives as plain
`postgresql://`.

RaceGuard does **not** guess this. An async app handed a sync URL fails at
import with an error naming `psycopg2`, which points nowhere near the actual
problem.

## Settings the example leaves out

Everything here has a default, so add a line only to change one.

| Key | Default | Meaning |
|---|---|---|
| `app.source_root` | `.` | where `fix --rule missing_rate_limit` writes the limiter |
| `app.env` | `{}` | extra environment variables for the app under test |
| `app.reset` | unset | live mode: `POST /admin/reset` (or `/path`) or a shell command run before every burst |
| `app.python` | the project's `.venv` or `venv`, else the running one | live mode: the interpreter that runs uvicorn |
| `database.template_name` | `rg_template` | name of the migrated database each trial is copied from |
| `defaults.run_budget_s` | 1800 | wall clock cap for a whole run, across all targets |
| `governor.refill_per_second` | 20 | sustained outbound request rate |
| `governor.burst_capacity` | 40 | requests allowed in one burst |
| `governor.external_concurrency_ceiling` | 4 | concurrency cap when firing at an external target |
| `hygiene.rules` | all six | which [hygiene rules](hygiene.md) run |
| `synth.model` | per provider | model name for `claude` or `openai` |
| `synth.command` | unset | for `provider: command`: a shell command that reads JSON on stdin and prints JSON |
| `synth.timeout_s` | 60 | seconds to wait for `synth.command` |

Any target can override `concurrency`, `trials`, `mode`, `sync`, `amplify` and
`amplify_ms`. It can also set `amplify_table`, the table whose first read is
delayed, when that is not the invariant's own table. For [live
verification](mcp.md#live-verification), where state is not in a table, a
target can set `max_successes` (at most that many 2xx) or `success_counter`
(`path` and `key`: a GET whose value must equal the number of 2xx).
`perf_payload` is an optional second payload whose requests each touch their own
row or key; `verify_patch` uses it to spot a lock that is too coarse.

An `invariant` also takes `check_sql` and `params`, `key_columns` for the two
grouped kinds, `expected_total` for `conservation`, and `limit` for
`aggregate_limit`.

`provider: claude` needs the `anthropic` package and `provider: openai` needs
`openai`. Without the package, RaceGuard falls back to the schema.

## Seeding philosophy

Use the tightest state that can expose the invariant. `stock = 1` with
concurrency 2 is a far better signal than `stock = 100` with concurrency 50,
because the final state distinguishes a violation cleanly rather than burying
it in noise. `raceguard init` generates tight seeds automatically.

## Choosing the invariant kind

| Kind | Check |
|---|---|
| `non_negative` | `SELECT ... WHERE column < 0` |
| `conservation` | `SELECT SUM(col) ... HAVING SUM(col) <> :expected` |
| `single_use` | `GROUP BY key HAVING COUNT(*) > 1` |
| `duplicate_insert` | `GROUP BY natural_key HAVING COUNT(*) > 1` |
| `aggregate_limit` | grouped aggregate compared against the limit |

**The one that catches people out.** If a handler decrements through an ORM
attribute (`item.stock -= qty`) rather than in SQL, two concurrent requests
both write the *same* value: stock goes 1 → 0 twice, never to −1. A
`non_negative` check therefore **holds** while two units were sold from a stock
of one. Use a `conservation` check comparing the amount remaining against the
work recorded. RaceGuard warns when a run looks like this: the invariant held
but more requests succeeded than the seed allowed.

`check_sql` may always be written by hand, and it must return **rows only when
the invariant is violated**. That convention is enforced in one place and every
generated check follows it.

## Environment variables

`${VAR}` is substituted at load time; `${VAR:-default}` supplies a fallback. An
undefined variable with no default is an error, not an empty string. Resolved
values never reach run artifacts.

## The multi-endpoint shape

`group:` reserves the config key for two different endpoints fired together,
where the collision only happens when A and B overlap. v1 fires the group; the
invariant machinery is unchanged.

```yaml
  - id: checkout_race
    group:
      - { route: "POST /cart/apply-coupon", payload: { code: "SAVE10" } }
      - { route: "POST /cart/checkout", payload: {} }
    invariant:
      kind: single_use
      table: coupon_redemptions
```
