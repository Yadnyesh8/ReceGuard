# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

`raceguard.yaml` schema version 1 is guaranteed to keep working across every
1.x release.

## [Unreleased]

### Licence

- RaceGuard no longer has an open source licence.

### Added

- A public mode for the hosted MCP server, `RACEGUARD_MCP_PUBLIC`, which
  `deploy/render/Dockerfile` turns on. Clients connect with the URL alone and
  send the code to scan. It never runs that code.
- The MCP server connects with one `uvx` command, with no install and no key.
  Live checks boot the app with the project's own `.venv` when it has one, and
  `raceguard mcp install` run through uvx writes a uvx command.
- Checking local code on a remote MCP server. With `CLOUD_API_URL` and
  `CLOUD_API_KEY` set, the local server packages the project, uploads it once,
  sends only later changes, and runs the tools there. Adds
  `raceguard upload-workspace`, the `/v1/workspaces` endpoints, the
  `upload_workspace` and `update_workspace_files` tools, `docker-compose.yml`
  and `.env.example`. See `docs/mcp.md`.
- Documentation pages on the website, built from the README and `docs/`, with a
  command reference generated from the CLI and a page on the hygiene rules.
- Findings name where the check, the guard and the write really are
  (`check_at`, `guard_at`, `use_at`), with the `call_chain` from the route to
  each, when they sit in different files. MCP candidates carry the same as
  `check_file`, `guard_file`, `use_file` and `call_chain`.
- Live verification on PostgreSQL returns `state_diff`, the rows each burst
  removed and added per table, and every result carries `timings`: `upload_ms`,
  `delta_sync_ms`, `static_ms`, `sandbox_boot_ms`, `dynamic_ms`.
- `racebench` has a four-mode ablation runner (`benchmark/ablation_runner.py`):
  agent alone, static findings only, bursts at 0 ms, and the full system. Agents
  work on a blinded copy, patches are judged independently of RaceGuard, and the
  tables are written as JSON, Markdown and LaTeX.
- `racebench/hard`: fifteen more endpoints split over routers, services and
  repositories, ten of them racy in ways that look handled. Run with `--suite hard`.
- `racebench/empirical`: a study of how often a coding agent writes a race when the
  request does not mention one, and how often RaceGuard gets it fixed.
- `verify_patch` requires three gates. It now also bursts with the delay inside
  the new guard, compares valid requests with the unpatched code, and reports
  req/s, p50 and p95 before and after. New statuses:
  `RESOLVED_WITH_PERF_WARNING` for a correct fix whose lock makes unrelated
  requests queue (set `perf_payload` on the target), and `INCONCLUSIVE` when no
  guard can be recognised or the burst cannot run.
- Ranked fixes carry `remediation`, `latency` and an `example` in the finding's
  own names, including for races no single diff can close.
- `POST /v1/workspaces/upload` returns the SHA-256 of every file it stored.
- Memory and file races are followed into helpers, and into methods of an
  object a module creates once (`orders = OrderService()`).
- `ScanResult.guarded_by`: the ids of suppressed safe controls per guard,
  including writes that are safe on their own.
- The scanner follows calls out of the route body, up to three deep and into
  any scanned module: imported functions, `module.func`, `Class(...).method`,
  `instance.method`, `self.method`, `self.attr.method`, and `Depends(loader)`
  parameters. Previously only helpers defined in the handler's own file were
  followed, one hop, which missed windows that live in a service layer. These
  findings are reported at medium confidence, anchored at the handler-side
  call, with the helper's file in the new `Finding.related_files`.
- Call following also covers: methods inherited from a base class; a call on
  an abstract base or Protocol, followed into up to three implementing
  classes; factories and `Depends` providers typed with a return annotation;
  `Annotated[...]` dependency aliases; dataclass-style `repo: Repo` fields;
  and first-party modules outside the scanned directory, located on disk
  without importing them.
- `raceguard fix` patches a window that sits wholly in one service function in
  another file, in that file (`Finding.origin`). A window split across
  functions gets a note saying so and what to do, not an empty diff.
- A SERIALIZABLE engine is recognised from another module when the handler
  runs code from, or imports directly from, the module that configures it. An
  imported retry decorator counts as the retry wrapper.
- `raceguard adopt` pins the action and the pre-commit hook to a ref that
  exists upstream: the release tags when published, `main` until then.
- `raceguard adopt`: baseline, CI workflow and next steps in one command. It
  creates files and never overwrites one.
- `raceguard fix` prints diffs without a `raceguard.yaml`. `--apply` still
  needs one, because applying means reverifying.
- Scan output shows each finding's `raceguard fix --finding <id>` command.
- `session.get(Model, id, with_for_update=True)` is recognised as a row lock.

### Changed

- Guards are judged per window instead of per handler. Newly recognised: a
  shared lock held over a database window, a conditional `UPDATE`,
  `version_id_col`, unique indexes that only a migration declares, and
  isolation set through `execution_options`. No longer accepted: an atomic
  `UPDATE` behind an unlocked check it does not repeat, a version predicate
  whose rowcount is ignored, `except IntegrityError` with no unique constraint,
  a row lock taken after the check, and another handler's isolation level.
- SERIALIZABLE without a retry is suppressed, with a note, instead of reported
  at medium confidence. REPEATABLE READ is only a partial guard.
- A row lock, atomic `UPDATE` or version check now clears only windows on the
  table it names. A lock on `accounts` used to silence a read-decide-write on
  `items` in the same handler; that window is now reported at medium with
  `guard_partial: a guard on a different table`. For `aggregate_limit` and
  `duplicate_insert`, a lock on the parent row counts, since that is their
  standard guard.
- Scanning a subset of files (pre-commit) analyses the whole project for
  context and reports what touches those files, so a staged service file
  surfaces the route that reaches it. File arguments resolve against the
  working directory, which makes their paths match the baseline's.
- CI changed-only gating counts a finding as changed when any file holding
  part of its window is in the diff, not only the route file.
- The parse cache records the helper modules a file's findings depended on.

- `raceguard ci`: one CI engine for GitHub Actions, GitLab CI and any other
  system, with changed-only gating on pull requests, a fingerprint baseline,
  a verification wall-clock budget, GitLab Code Quality output, inline
  annotations and a sticky PR/MR comment. The GitHub Action and a new GitLab
  template both call it.
- `raceguard baseline write|check` and `Finding.fingerprint`, a line-independent
  key that also feeds SARIF `primaryLocationLineHash`.
- `raceguard mcp serve|install`: the MCP server moved to `raceguard.mcp` with a
  streamable HTTP transport, bearer auth, a path sandbox, per-client budgets, a
  verify concurrency gate, `/healthz` `/readyz` `/metrics` `/version`, resources,
  prompts, tool annotations and drain-on-shutdown. `raceguard.mcp_server` stays
  as a shim.

### Changed

- The scanner reports `lost_update` only when the stored value depends on the
  row, and `duplicate_insert` only when the insert runs on the path where the
  row was absent. Renames, deletes and child inserts no longer fail the default
  gate. Rule output is keyed on the tool version, so caches refresh on upgrade.
- The natural phase always runs every trial. It used to stop on a hit, which
  inflated the rate it exists to report, and it now takes longer.
- With `--changed-only`, a diff that touches nothing under the scanned path
  gates nothing, instead of gating on every file. A failed diff still does.
- `database.extensions` are created in the template, so trials inherit them.
- The `mcp` extra needs SDK 2.1 or later. The SDK v1 path crashed at startup.

### Security

- `--allow-external-target` now compares the host you type. Any value was
  accepted, and `allow_external_target: true` alone was enough. A burst at an
  external target is now capped by the ceiling as documented.
- The app under test is published on loopback only.
- `get_run` and `raceguard://runs` no longer follow symlinks out of the sandbox.
- `verify_handler` over HTTP now requires the `verify` token scope. Scopes were
  parsed but never checked, so a read-only token could run project code. Add
  `:verify` to any token that should keep verifying.

### Fixed

- `suggest_fix` and `raceguard fix` return code that runs. The rewrite used names
  the handler did not have (`qty`, `seen_version`, `existing`) and could drop a
  surrounding `with Session(...)` block. It now works inside the block that holds
  the race, builds the condition from the handler's own check, and uses a row
  lock when that check does not fit in SQL. A diff that would leave a name
  undefined is never returned.
- A call given an f-string, such as `Conflict(f"only {n} left")` or
  `log.info(f"...")`, no longer counts as SQL built at runtime. It used to drop
  every finding on the route to low confidence, which the default output hides.
- Races the scanner missed: rows read with `session.get_one`, reads used directly
  inside a test (`if await repo.count(db) >= 5`), rows loaded in a comprehension,
  columns tested through a model `@property`, and work done in a nested function.
- Locks that do not protect no longer clear a finding: a row lock taken after the
  value was read, a row lock that a commit lets go of before the write, and a lock
  keyed by something other than the row.
- Correct fixes that `verify_patch` refused: an exclusive create inside a nested
  function passed to `asyncio.to_thread`, a lock taken through your own
  `@contextmanager`, and memory checked and written with no `await` in between
  (the new `no_await` guard). For the last one the test delay now blocks instead of
  awaiting, since an added `await` would have created the race.
- Amplification sleeps after the read, not before it, on every SQLAlchemy engine
  including async ones, and a run where it never fired is reported as natural
  timing. It used to attach only to modules named `shop`, `app` or `src` and
  claim an amplified run regardless.
- `inprocess` mode no longer reimports a project-local `.venv`, which failed
  every trial, and reports an app crash as a 500 rather than as infrastructure.
- Seeding a table with no `id` column no longer rolls back every seed row.
- `check_sql` may contain `%`.
- `raceguard verify --no-amplify` no longer crashes.
- `raceguard scan` takes several paths, which the pre-commit hook has always
  passed. A missing path, or a bad `--fail-on`, `--min-confidence` or `--format`,
  is exit 2 rather than a clean pass or a traceback reported as exit 1.
- `raceguard fix --apply` exits 1 when a patch is rejected, and reverifies against
  the matched target's own invariant.
- `raceguard ci` gates correctly on a subdirectory of a repository: paths from
  `git diff` never matched findings, so nothing in the diff was gated.
- `raceguard.yaml` suppressions apply in `ci`, `fix`, `baseline` and the MCP
  server, not only `scan`. `ci` also honours the `hygiene` block.
- A run started on Docker-in-Docker or a remote daemon is no longer refused as
  an external target.
- `run_budget_s` and advertised rate limits are enforced, a governor stop ends
  the run instead of erroring every remaining trial, and backpressure pauses
  once per trial rather than once per response.
- `single_packet` over plain http runs `last_byte` and says so. It used to send
  the burst sequentially and report the race as not reproduced.
- `start` honours shell quoting, and the amplification shim no longer replaces
  the image's own `PYTHONPATH`.
- `raceguard verify` reports the targets that finished when a later one fails,
  rather than discarding them.
- Three of the reference app's five races could not be verified:
  `/coupons/redeem` returned 500 on every request, `/teams/{id}/members` hung on
  an engine shared across event loops, and the `transfer` target's identical
  requests could never break its own check.
- `--allow-anonymous` no longer returns 401 when a reverse proxy forwards its
  `Authorization` header.
- The per-client verify cap is a rolling window (`RACEGUARD_MCP_SESSION_WINDOW`,
  one day). It used to lock a hosted token out until the server restarted.
- `/readyz` and `doctor` no longer require Docker when `RACEGUARD_DATABASE_URL`
  supplies the database.
- The MCP server honours `PORT`, as hosts such as Render expect. `RACEGUARD_MCP_PORT` still
  wins.


## [0.1.0] - 2026-08-31

First release.

### Added

- **Scanner.** Five-pass static analysis over FastAPI and Starlette handlers
  using libcst: route resolution through `APIRouter` prefixes and
  `include_router`, a data-driven matcher table, def-use linking with one-hop
  helper inlining, guard detection, and inline plus config suppression. Six
  rules: `oversell`, `lost_update`, `single_use`, `duplicate_insert`,
  `aggregate_limit`, and a low-confidence rule for handlers whose SQL is built
  at runtime.
- **Invariant synthesizer.** Three sources tried in order (config, spec text,
  schema reflection) with the winner and its derivation recorded on every
  verdict. A blind critic pass, and a four-step mechanical validation gate that
  no candidate skips.
- **Verification harness.** Ephemeral PostgreSQL via testcontainers, template
  database per run and a fresh database per trial, three arrival
  synchronisation strategies (barrier, last-byte, single-packet), deterministic
  gap amplification, and Wilson score intervals.
- **Governor.** Global concurrency ceiling, inter-trial spacing, per-run
  request budget, outbound token bucket, backpressure on 429 and 503 honouring
  both rate-limit header spellings, and a target-ownership check.
- **Remediation.** Six libcst codemods behind a decision table, with migrations
  emitted where the code change alone is insufficient, and an apply protocol
  that reverifies and runs your test suite before keeping anything.
- **Hygiene rules.** Idempotency (including the check-then-act race inside an
  idempotency implementation itself), rate limiting, optimistic concurrency,
  unbounded retries, and swallowed serialization failures. Generates a working
  token-bucket limiter, in-process or Redis-backed.
- **Adapters.** CLI with distinct exit codes and run artifacts, MCP server on
  SDK v2 with per-session and per-target budgets, GitHub Action emitting SARIF
  2.1.0, and a pre-commit hook.
- **Reference application** in `examples/shop` with five reproducible races and
  one correctly guarded endpoint.
- **Corpus** of 40 labelled fixtures and the evaluation harness that gates on
  them.

### Notes

- The `group:` config key for multi-endpoint races is supported for firing;
  richer cross-endpoint invariants are planned for a later release.
- `mode: inprocess` cannot reproduce races that depend on more than one
  process. Every verdict records the mode it ran in.

[Unreleased]: https://github.com/Yadnyesh8/ReceGuard/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/Yadnyesh8/ReceGuard/releases/tag/v0.1.0
