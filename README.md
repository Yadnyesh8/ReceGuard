# RaceGuard

[![CI](https://github.com/Yadnyesh8/ReceGuard/actions/workflows/ci.yml/badge.svg)](https://github.com/Yadnyesh8/ReceGuard/actions/workflows/ci.yml)

RaceGuard finds, proves, and repairs atomicity violations in backend HTTP
handlers that read shared database state, decide on it, and write it back
without holding anything that prevents a concurrent request slipping into the
gap.

```
T1: SELECT stock FROM items WHERE id = 1;   -- reads 1
T2: SELECT stock FROM items WHERE id = 1;   -- also reads 1
T1: (stock >= qty) -> true
T2: (stock >= qty) -> true
T1: UPDATE items SET stock = 0 WHERE id = 1;
T2: UPDATE items SET stock = 0 WHERE id = 1;
```

Nothing there is a syntax error, a type error, or a lint violation. The defect
is the interval between the read and the write, and that interval is invisible
to any tool that evaluates one request at a time.

## The promise, and its limits

RaceGuard says one of three things about a target, and never anything stronger:

1. This handler contains a read-decide-write window with no guard on the path,
   at stated confidence.
2. Under N concurrent requests with this seed, the stated invariant was
   violated in K of T trials.
3. This patch removes the window, and after applying it the invariant held in
   T of T trials and your own test suite still passed.

**It never says "safe", "secure", or "verified."** One violating trial is a
proof of the defect. Zero violating trials is evidence bounded by the trial
count, the seed, the concurrency, the boot mode and the amplification setting.
There is a test in this repository asserting that the word never appears in
report output.

## Sixty seconds

```bash
git clone https://github.com/Yadnyesh8/ReceGuard
cd ReceGuard
pip install ".[harness]"

cd examples/shop
pip install -e .                      # the app under test; its migrations run here
raceguard scan .                      # static, no Docker, milliseconds
raceguard fix                         # a diff per finding, writes nothing, needs no config
raceguard verify --target purchase    # boots PostgreSQL, fires real requests (needs Docker)
raceguard fix --target purchase       # prints that target's diff, writes nothing
```

The reference app sells one item to two concurrent buyers. Both are accepted,
both orders are recorded, and stock ends at zero: two units sold from a stock
of one. The generated patch moves the comparison into the `UPDATE`, after which
exactly one buyer wins every time.

## How it works

[![RaceGuard system design](assets/architecture.png)](assets/architecture.html)

The CLI, the CI engine and the MCP server all call the same pipeline. There is an
[interactive diagram](assets/architecture.html) of it: download the file and open
it in a browser.

The scanner parses each handler with libcst and reports a finding when it sees
a read, a decision and a write with no guard between them. This step needs no
Docker and no database.

The invariant synthesizer turns a finding into SQL that returns rows only when
the invariant is broken. It tries your `raceguard.yaml` first, then a spec
sentence, then the reflected schema. A model is optional. It can read the spec
sentence, but whatever it proposes goes through the same four-step mechanical
gate as everything else.

The harness then runs the trials under the governor's limits. Each trial creates
a database, seeds it, fires concurrent requests at your app, runs the check SQL
and drops the database. The verdict goes to the report renderers.

`raceguard fix` prints a diff from the patch engine and writes nothing. With
`--apply`, RaceGuard applies the diff, runs the migration, reverifies the target
and runs your test command. It keeps the change only if both pass.

## Installing

There is no release on PyPI yet, so install from the repository. Python 3.11 or
later.

```bash
# scan, fix and the hygiene rules
pip install "raceguard-cli @ git+https://github.com/Yadnyesh8/ReceGuard"

# the above, plus verification (needs Docker) and the MCP server
pip install "raceguard-cli[harness,mcp] @ git+https://github.com/Yadnyesh8/ReceGuard"
```

To scan without installing any Python tooling, build the image once:

```bash
docker build -t raceguard https://github.com/Yadnyesh8/ReceGuard.git
docker run --rm -v "$PWD:/src:ro" -w /src raceguard scan .
```

The image runs `scan`, `ci` without `--verify`, and a scan-only MCP server.
`verify` is not supported from inside it: the migrate command needs your app's
own tools, which are not in the image. Install with the `harness` extra instead.

### In one command

```bash
raceguard adopt
```

Scans, records today's findings in `.raceguard/baseline.json` so the first
build is green and only new windows block, writes
`.github/workflows/raceguard.yml` (or prints the GitLab include), and prints
the pre-commit snippet. It creates files and never overwrites one. Everything
below is what it sets up, for when you want to do it by hand.

### In CI

```yaml
- uses: Yadnyesh8/ReceGuard@main   # or a commit SHA; there is no release tag yet
  with:
    path: .
    fail-on: high
    verify: false          # true also verifies targets whose handler changed
- uses: github/codeql-action/upload-sarif@v3
  with:
    sarif_file: raceguard.sarif
```

Any other CI system calls the same engine directly:

```bash
raceguard ci --base origin/main --sarif raceguard.sarif   # exit 1 on gated findings
```

GitLab users include `ci/gitlab/raceguard.gitlab-ci.yml`. Adopting on a
codebase with existing findings: `raceguard baseline write`, commit the file,
pass `--baseline`. See [docs/ci.md](docs/ci.md).

### As an MCP server

One command, no key and nothing to install first except
[uv](https://docs.astral.sh/uv/getting-started/installation/):

```bash
claude mcp add -s user raceguard -- uvx --from "raceguard-cli[harness,mcp] @ git+https://github.com/Yadnyesh8/ReceGuard" raceguard mcp serve
```

For Cursor, VS Code or Claude Desktop, run this in the project folder:

```bash
uvx --from "raceguard-cli[harness,mcp] @ git+https://github.com/Yadnyesh8/ReceGuard" raceguard mcp install cursor --write   # or vscode, claude-desktop
```

Or connect to the hosted server with nothing but its address. Your agent sends it
the files to check. It finds races and suggests fixes, but does not run your app
to prove them:

```bash
claude mcp add --transport http raceguard https://raceguard-mcp.onrender.com/mcp
```

The local server works on the project you have open. Every path is sandboxed to the project root, verification is budgeted per
client. To host it for a team instead, `raceguard mcp serve --transport http`
adds `/healthz`, `/readyz` and `/metrics`. Over HTTP, `verify_handler` needs a token with the `verify` scope. To host a
scan-only server for free, see [On Render](docs/mcp.md#on-render). Everything
else is in [docs/mcp.md](docs/mcp.md).

### As a pre-commit hook

```yaml
repos:
  - repo: https://github.com/Yadnyesh8/ReceGuard
    rev: <commit SHA>   # there is no release tag yet
    hooks:
      - id: raceguard
```

Scan only, staged files only, high confidence only, no Docker. The verify step
never belongs in a pre-commit hook: a thirty second wait on commit gets the
hook removed, and a hook that has been removed protects nothing.

## Commands

| Command | What it does |
|---|---|
| `scan` | finds the windows; no Docker |
| `verify` | proves one against a real PostgreSQL |
| `fix` | prints the patch; `--apply` applies it, reverifies and runs your tests |
| `init` | writes `raceguard.yaml` from a scan |
| `adopt` | sets up the baseline and the CI workflow |
| `ci` | scans, gates and writes every report a CI host reads |
| `baseline` | records or checks accepted findings |
| `mcp` | runs the MCP server, or installs it in an editor |
| `report` | prints a stored run again, as text, HTML or JSON |
| `doctor` | checks Docker, the image, the config and the imports |
| `clean` | removes containers a killed run left behind |

Every option is in the [command reference](docs/cli.md).

## What is in scope for v1

| Dimension | Supported |
|---|---|
| Language | Python 3.11, 3.12, 3.13 |
| Framework | FastAPI and Starlette routing, `def` and `async def` handlers |
| Data access | SQLAlchemy 2.x ORM and Core, plus raw `text()` SQL |
| Database | PostgreSQL 14 to 17 |
| Migrations | Alembic, or any shell command you supply |
| Delivery | CLI, MCP server, GitHub Action, pre-commit hook |

**Explicitly out of scope for v1**, so nobody has to open an issue to find out:
Django ORM, Flask with raw psycopg, MySQL, SQLite, MongoDB, Redis-backed locks,
Celery and other queue consumers, gRPC, GraphQL resolvers, and multi-service
distributed transactions. Each becomes a v2 adapter behind the same contracts.

## The five patterns

| Pattern | Shape | Usual fix |
|---|---|---|
| `oversell` | counter compared to a threshold, then decremented | atomic `UPDATE ... WHERE` |
| `lost_update` | value read and written back, no decision between | row lock or version column |
| `single_use` | one-time value checked then consumed | conditional `UPDATE` |
| `duplicate_insert` | create-if-absent with no unique constraint | `ON CONFLICT` **plus a migration** |
| `aggregate_limit` | count across rows checked, then a row added | advisory lock keyed by the group |

## Recognised guards

A window is only a finding if nothing on the path protects it. RaceGuard
recognises `with_for_update`, atomic expressions in `values()`, `ON CONFLICT`,
`FOR UPDATE` inside raw SQL, advisory locks, a covering unique constraint, a
version check in the `WHERE` clause, and SERIALIZABLE isolation.

A row lock, an atomic `UPDATE` and a version check guard the table they name
and nothing else. A `FOR UPDATE` on `accounts` does not clear a window on
`items` in the same handler; that is reported at medium confidence with the
other guard named.

The window does not have to be in the route body. Calls are followed up to
three deep into your own modules: service functions, service classes,
repositories held on `self`, and `Depends` loaders. Those findings are medium
confidence and point at the handler-side call, naming the file the SQL is in.
Inherited methods, calls on an abstract base or Protocol (followed into the
classes that implement it), and first-party modules outside the scanned
directory are all followed. Not followed: a callable chosen at runtime
(`getattr(obj, name)()`, a dict of handlers) and third-party packages.

SERIALIZABLE **without a retry wrapper is a partial guard, not a guard.** It
converts silent data corruption into user-visible 500s, which is better but not
correct, so it is reported at reduced confidence rather than cleared.

## Hygiene rules

`raceguard ci` also checks one layer above the SQL: idempotency keys, rate
limits, stale writes and retry loops. With `scan`, add `--hygiene`. The six rules
are in [docs/hygiene.md](docs/hygiene.md).

## Two numbers, never merged

Every target is verified twice:

* **amplified**: a delay is inserted after the first read of the table under
  test. This proves the window exists and can be entered. It is the structural
  claim.
* **natural**: no help at all. This measures how often it fires unaided. It is
  the operational claim.

They are reported separately on purpose. The difference between "your code has
a race window" and "your code loses money three times in a hundred" is the
whole difference between an honest tool and an alarming one.

## RaceGuard governs itself

RaceGuard is a load generator by construction. Left ungoverned it is
indistinguishable from an attack. The governor is mandatory, not a setting: a
global concurrency ceiling, a minimum pause between trials, a hard per-run
request budget, a token bucket on the outbound side, backpressure that stops on
429 or 503 and honours `Retry-After`, and an ownership check that refuses to
fire at a database RaceGuard did not create. Overriding that check requires
typing the host name, and even then the ceiling drops and amplification is
disabled.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Completed, nothing above the configured gate |
| 1 | Findings or violations above the gate |
| 2 | Configuration or usage error |
| 3 | Infrastructure failure (Docker unavailable, image pull failed, budget exceeded) |
| 4 | Interrupted |

CI systems distinguish these. Conflating them makes a broken runner look like a
security finding.

## Development

```bash
make setup     # venv plus every extra
make check     # lint, types, tests, and the quality gates, exactly as CI runs them
make gates     # just the scanner recall and false positive numbers
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for the rules that are enforced by
tests rather than by review.

The website is in `web/`. `python web/server.py` runs it at
http://127.0.0.1:8000, and `python web/build_docs.py` rebuilds its documentation
pages from this README and `docs/`.

## Documentation

* [Command reference](docs/cli.md)
* [Configuration reference](docs/configuration.md)
* [RaceGuard in CI](docs/ci.md)
* [The MCP server](docs/mcp.md)
* [What reproduction rate does and does not mean](docs/reproduction-rate.md)
* [The recognised guard list](docs/guards.md)
* [Hygiene rules](docs/hygiene.md)
* [Suppression](docs/suppression.md)
* [The remediation catalogue](docs/remediation.md)
* [Security and the sandbox](docs/security.md)
* [Security policy and threat model](SECURITY.md)
* [Changelog](CHANGELOG.md)

## Licence

RaceGuard has no open source licence. The website's heading font keeps [its own licence](web/static/Lineal-LICENSE.txt).
