# The MCP server

RaceGuard speaks MCP so an agent can find a race, prove it, and get a patch
without leaving the editor. Two transports, one server.

## For an editor (stdio)

With [uv](https://docs.astral.sh/uv/getting-started/installation/) there is
nothing else to install, and no key. For Claude Code, once for every project:

```
claude mcp add -s user raceguard -- uvx --from "raceguard-cli[harness,mcp] @ git+https://github.com/Yadnyesh8/ReceGuard" raceguard mcp serve
```

For the others, in the project folder:

```
uvx --from "raceguard-cli[harness,mcp] @ git+https://github.com/Yadnyesh8/ReceGuard" raceguard mcp install cursor --write     # or vscode, claude-desktop
```

`install` prints the host's config snippet, or writes it with `--write`. From a
`pip install` it writes the absolute path of that environment's `raceguard`, so
the host does not depend on PATH.

`verify_finding` and `verify_patch` boot your app with the `.venv` or `venv`
beside `raceguard.yaml`, or with `app.python` if you set it. That environment
needs `uvicorn`. `verify_handler` imports the app into RaceGuard's own process
instead, so it only works when RaceGuard is installed beside the app.

Every path an agent passes is resolved inside the project root (the working
directory, or `RACEGUARD_MCP_ROOT`) and anything that escapes, symlinks
included, is refused with a hint. `--allow-any-path` lifts that for a local
session that genuinely spans several checkouts.

## For hosting (streamable HTTP)

```
export RACEGUARD_MCP_TOKENS="s3cret:verify,readonly-token"
raceguard mcp serve --transport http --host 0.0.0.0 --port 8765 --project-root /srv/app
```

or, scan-only, from a container, which cannot verify because your app's
dependencies are not in it:

```
docker build -t raceguard https://github.com/Yadnyesh8/ReceGuard.git
docker run --rm -p 8765:8765 \
  -e RACEGUARD_MCP_TRANSPORT=http -e RACEGUARD_MCP_HOST=0.0.0.0 \
  -e RACEGUARD_MCP_TOKENS=s3cret -e RACEGUARD_MCP_ROOT=/src \
  -e RACEGUARD_MCP_VERIFY=false -v "$PWD:/src:ro" \
  raceguard mcp serve
```

The endpoints:

| Path | Auth | Purpose |
|---|---|---|
| `POST /mcp` | bearer | the protocol |
| `GET /healthz` | none | liveness |
| `GET /readyz` | none | 200 when the scanner imports and, if verify is on and `RACEGUARD_DATABASE_URL` is unset, Docker answers; 503 with reasons otherwise |
| `GET /metrics` | none | Prometheus text: tool calls by outcome, verify durations, in-flight, budget refusals |
| `GET /version` | none | tool and SDK versions |

The server refuses to start over HTTP with no tokens unless
`--allow-anonymous` is set, and refuses anonymous on any non-loopback host
unless it is a scan-only [public server](#on-render); that flag exists for a reverse proxy that terminates auth on
`127.0.0.1`. Tokens are `token` or `token:scope+scope`, comma separated,
compared in constant time, and never logged; the budget is keyed by a hash of
the token so one client cannot spend another's.

`verify_handler` runs the project's code, so it needs the `verify` scope. A
token without it can use every other tool. In the example above `s3cret` can
verify and `readonly-token` cannot. Scopes do not apply over stdio or to
`--allow-anonymous`, where the proxy decides who gets in.

**DNS rebinding protection and the Host header.** On a loopback bind the
protection is on and strict, because that is the case the attack targets: a
malicious page resolving a name to `127.0.0.1` to reach a server only you can
reach. On a wildcard bind (`0.0.0.0`, the container case) it cannot work
unattended, because the bind address is never the Host a client sends and a
published port differs from the internal one (`:8765` inside, `:18810`
outside). Enforcing it there rejects every real request, so it is disabled
with a warning and bearer auth carries the security. Set
`RACEGUARD_MCP_ALLOWED_HOSTS=mcp.example.com` (comma separated, `:*` wildcards
allowed) to turn enforcement back on once you know the external name.

`SIGTERM` closes the budget, drains in-flight verifications for up to
`RACEGUARD_MCP_SHUTDOWN_GRACE` seconds (default 30) so their containers are
torn down, and exits.

## Checking local code on a server

A server on another machine cannot open a path on yours. Give the local MCP
server the cloud's address and it sends the code across instead:

```
export CLOUD_API_URL=https://raceguard.example.com
export CLOUD_API_KEY=...        # the same value the server has
raceguard mcp serve             # the usual stdio server, now a client
```

Tools keep the arguments they had. Each call packages the project, uploads it
the first time and afterwards sends only what changed, then runs on the server.
So `verify_patch` always checks the edit you just made. Results carry a `sync`
field with what was sent and, in `not_uploaded`, what was held back. Two tools
still run on this machine: `get_run`, which reads runs recorded here, and
`verify_handler`, which imports the app into its own process. Use
`verify_finding` to verify on the server.

**What is sent.** Files that every `.gitignore` allows, at most 2000 of them,
2 MB each and 25 MB together. Secrets and build output are held back whatever
`.gitignore` says: `.env`, `.env.*`, `*.pem`, `*.key`, `id_rsa*`, cloud
credential files, `*.db`, `*.sqlite*`, `.git/`, virtualenvs, `node_modules/`,
`dist/`, `build/`. Symlinks are not followed. A secret written into a source
file is still sent, so this does not replace a secret scanner.

Without an MCP host, upload from a shell. It prints the workspace id:

```
raceguard upload-workspace path/to/repo
```

**The server.** Copy `.env.example` to `.env`, set `CLOUD_API_KEY`, and run
`docker compose up --build`. That starts the server and a scratch PostgreSQL
that uploaded apps find in `DATABASE_URL`. Live verification imports the
uploaded app, so its dependencies must be in the image: list them in
`APP_PACKAGES`. The port is published on `127.0.0.1` only. Put a TLS proxy in
front to open it up, because the client refuses to send a key over plain HTTP to
another machine.

Workspaces need a configured key, also on a server that allows anonymous scans:

| Endpoint | Takes | Returns |
|---|---|---|
| `POST /v1/workspaces/upload` | multipart, a tar.gz in `bundle` | 201 with `workspace_id`, `file_count`, `manifest_hash`, `expires_at`, and `manifest` (path to SHA-256) |
| `PATCH /v1/workspaces/{id}/files` | `bundle`, plus optional `deleted` (a JSON list) and `base_manifest_hash` | the same without `manifest`, 409 when the patch was made from another version |
| `DELETE /v1/workspaces/{id}` | | 204 |

Errors are JSON with `error`, `hint` and a stable `code`: 400 for an unsafe or
broken archive, 401 for a bad key, 404 for a workspace that expired or belongs
to another key, 413 for anything over a limit. An agent connected straight to
the server can pass `workspace_id`, `files` (`[{path, content}]`) or
`archive_base64` to any tool that reads code. It can also keep a copy there with
`upload_workspace` and `update_workspace_files`.

A workspace belongs to the key that uploaded it and is deleted after 30 minutes
without use, or when the server stops. A key holds at most ten, and the least
recently used goes first. The registry lives in the process, so run one replica.

Anyone whose key has the `verify` scope can run code on the server as the
server's user. See [Security](security.md) before sharing one between teams.

## On Render

`deploy/render/Dockerfile` is a public server: connecting takes the URL and
nothing else.

```
claude mcp add --transport http raceguard https://raceguard-mcp.onrender.com/mcp
```

Other clients take the same address in their config, as `serverUrl` in
Antigravity and `url` in Cursor.

A remote server cannot open files on your machine, so the agent sends it the
route files and the modules they call. It returns findings and a diff for each
fix. It never runs the code, so it cannot prove a race. For that, use the local
server above. What you send is deleted after the call, or after 30 minutes
without use if the agent stored it with `upload_workspace`.

Because anyone can connect, `RACEGUARD_MCP_PUBLIC=true` fixes the rest: no
verification, 1 MB, 200 KB a file and 200 files at a time, 60 calls a minute for
each address, and one scan at a time in a separate process with an empty
environment and time and memory limits. Tokens are ignored.

To run your own, create a web service in the Render dashboard:

| Field | Value |
|---|---|
| Source | Public Git Repository, `https://github.com/Yadnyesh8/ReceGuard` |
| Branch | the branch to serve |
| Language | Docker |
| Dockerfile Path | `deploy/render/Dockerfile` |
| Instance Type | Free |
| Health Check Path | `/healthz` |

Free services sleep after 15 minutes without traffic. The first call after that
can take a minute or time out, so try it again. Later ones take a few seconds.

## Tools

| Tool | Cost | Notes |
|---|---|---|
| `analyze_handler(path)` | milliseconds | static findings; suspicions, not results |
| `check_hygiene(path)` | milliseconds | idempotency, rate limit, optimistic concurrency rules |
| `list_targets(config_path?)` | milliseconds | the ids `verify_handler` takes |
| `get_finding(finding_id, path)` | milliseconds | one finding by id |
| `suggest_fix(finding_id, path, strategy)` | milliseconds | unapplied diff plus rationale, and `alternatives`: every strategy that closes the window, ranked, each with its cost; pass one as `strategy` to get that rewrite instead; never writes |
| `get_run(run_id, path)` | milliseconds | a recorded CLI run's artifacts |
| `doctor()` | seconds | can this server scan and verify |
| `verify_handler(target_id, trials?, config_path?)` | about 15 s | boots PostgreSQL; budgeted |
| `verify_finding(finding_id, path?, target_id?, delay_ms?, runs?, concurrency?)` | seconds per run | live: runs the app from a temporary copy against its own database; budgeted |
| `verify_patch(target_id?, finding_id?, path?, delay_ms?, runs?, concurrency?)` | about 10 seconds | after a code change, three gates: `RESOLVED`, `RESOLVED_WITH_PERF_WARNING`, `STILL_VULNERABLE`, `FUNCTIONAL_REGRESSION` or `INCONCLUSIVE`; budgeted |
| `upload_workspace(files?, archive_base64?)` | milliseconds | HTTP only: stores a copy of a project, returns `workspace_id` |
| `update_workspace_files(workspace_id, files?, deleted?)` | milliseconds | HTTP only: changes that copy |
| `export_findings(path?, out?, verify?, runs?)` | milliseconds, or live with `verify` | writes benchmark predictions to `out`; the only tool that writes |

Every description opens with the cost, because that line is what the model
reads when deciding whether to call it. `verify_handler` is capped per client
in a rolling window (`RACEGUARD_MCP_SESSION_CAP`, 20, over
`RACEGUARD_MCP_SESSION_WINDOW`, one day) and per target per hour
(`RACEGUARD_MCP_TARGET_CAP`, 6), and only `RACEGUARD_MCP_MAX_VERIFIES` (1) run
at once server-wide. Exceeding any of these returns a structured refusal with
a retry hint; nothing queues invisibly. The three live tools share that
budget. Tool annotations mark everything but the verifying, exporting and
workspace tools read-only so a host can skip its confirmation prompt.

`analyze_handler` also returns `candidates`, each finding as a flat record
(`check_line`, `guard_line`, `use_line`, `shared_resource`, `bug_class` one of
`db_toctou`, `lost_update`, `async_shared_memory`, `file_toctou`), and
`guarded`: the candidates a recognised guard cleared, with `guard_found`, so a
false positive avoided is counted rather than silent.

### Live verification

`verify_finding` runs `runs` (3) trials. Each one copies the project into its
own temporary directory, inserts a `delay_ms` sleep (default 50, 0 turns it
off) right before the write the scanner located, boots `app.module` with
uvicorn on a free port, waits for `app.health`, calls `app.reset`, and fires
`concurrency` (15) requests at one barrier. The sleep goes in the function that
does the write, even when the read is in another file. If that function is
synchronous and the route is async, it goes at the route's call instead, since
sleeping in the helper would stop every other request too. Your files are never
written to. One violating run is `CONFIRMED`, with a proof: the lines, the
status breakdown, the state seen, and the ranked remediations. On PostgreSQL
the proof also has `state_diff`: for each table the burst changed, its row
count and the rows removed and added. Tables over 200 rows are listed under
`_not_compared`. A run with no 2xx or with 422s is
`INCONCLUSIVE`. Anything else is `FALSE_POSITIVE` for that seed and
concurrency, which is bounded evidence, not proof of correctness.

`verify_patch` is the loop after you change the code. `RESOLVED` needs three
gates, listed in `check.gates`:

1. **Static.** A rescan reports nothing on the route and recognises a guard
   there. No report and no guard is `INCONCLUSIVE`: the scanner may just be
   unable to read the new code.
2. **Invariant.** The burst holds at delay 0 and again at `delay_ms`, with the
   sleep in the window that is left or inside the guard that closed it. A
   violation, or a race still reported, is `STILL_VULNERABLE`.
3. **Quality.** The target's requests, sent one at a time, still succeed where
   they did before; if not, `FUNCTIONAL_REGRESSION`. Then five timed bursts
   with no delay give `throughput_rps`, `p50_ms` and `p95_ms`.
   `perf_overhead_ratio` is the worse of the latency and throughput change
   against the unpatched code.

A correct fix is `RESOLVED_WITH_PERF_WARNING` when that ratio reaches 2, or
when requests for unrelated keys queue behind each other. The second is
measured with a sleep inside the guard, because a global lock around fast
queries barely shows in ordinary timings. It needs `perf_payload` on the
target, a payload whose requests each touch their own row:

```yaml
    payload: {wallet_id: 1, amount: 60}            # all fight over one row
    perf_payload: {wallet_id: "{i}", amount: 60}   # one row each; seed them in reset
```

The "before" numbers are taken when `verify_finding` confirms the race, so run
it before editing. They last as long as the server process.

Results carry `timings` in milliseconds: `static_ms` for the scan,
`sandbox_boot_ms` for copying, widening and starting the app over all trials,
`dynamic_ms` for the resets, bursts and checks, and, through a remote server,
`upload_ms` for a first sync or `delta_sync_ms` for a later one.

Live mode uses the app's own database, so point `app.env` at a development
database. It needs, in `raceguard.yaml`:

```yaml
app:
  module: app.main:app
  health: /health
  reset: POST /admin/reset   # or a shell command
targets:
  - id: purchase
    route: POST /v1/inventory/purchase
    payload: {product_id: 1, qty: 1}
    invariant: {kind: conservation, table: products, check_sql: "..."}
  - id: claim
    route: POST /v1/slots/claim
    max_successes: 1                     # single winner
  - id: counter
    route: POST /v1/cache/counter
    success_counter: {path: /admin/state, key: counter}  # no lost increments
```

There is no `apply_fix` tool. A patch is applied by `raceguard fix --apply`
from a terminal, which reverifies and runs your tests before keeping it.

## Resources and prompts

* `raceguard://config`: the resolved config, secrets redacted.
* `raceguard://runs/{run_id}`, `raceguard://findings/{finding_id}`.
* `raceguard://docs/{name}`: this documentation, so an agent can quote the
  wording of the reproduction-rate asymmetry instead of paraphrasing it into a
  claim the tool never made.
* Prompts `triage_finding(finding_id)` and `explain_verdict(target_id)`, which
  carry the bound with them: "not reproduced" is evidence under stated
  conditions, never "safe".

## Settings

| Env | Default | Meaning |
|---|---|---|
| `RACEGUARD_MCP_TRANSPORT` | `stdio` | `stdio` or `http` |
| `RACEGUARD_MCP_HOST`, `_PORT` | `127.0.0.1`, `PORT` or `8765` | HTTP bind |
| `RACEGUARD_MCP_ROOT` | cwd | sandbox root |
| `RACEGUARD_MCP_ALLOW_ANY_PATH` | `false` | disable the sandbox (stdio only) |
| `RACEGUARD_MCP_TOKENS` | empty | bearer tokens; `:verify` allows `verify_handler` |
| `RACEGUARD_MCP_ALLOW_ANONYMOUS` | `false` | HTTP without tokens, loopback only |
| `RACEGUARD_MCP_PUBLIC` | `false` | HTTP for anyone, on any host: scans code they send, never runs it |
| `RACEGUARD_MCP_ALLOWED_HOSTS` | bind host | DNS rebinding allowlist |
| `RACEGUARD_MCP_SESSION_CAP`, `_TARGET_CAP`, `_MAX_VERIFIES` | 20, 6, 1 | budgets |
| `RACEGUARD_MCP_SESSION_WINDOW` | 86400 | seconds the per-client cap covers |
| `RACEGUARD_MCP_TRIALS` | 10 | default `verify_handler` trials |
| `RACEGUARD_MCP_VERIFY` | `true` | disable verification entirely |
| `RACEGUARD_DATABASE_URL` | unset | use this PostgreSQL instead of a Docker container; remote hosts are refused |
| `RACEGUARD_MCP_METRICS` | `true` | serve `/metrics` |
| `RACEGUARD_LOG_FORMAT` | text (json over HTTP) | stderr log shape |
| `RACEGUARD_MCP_SHUTDOWN_GRACE` | 30 | drain seconds on SIGTERM |
| `CLOUD_API_URL` | unset | stdio: send code to this server and run the tools there |
| `CLOUD_API_KEY` | unset | the key for it; over HTTP, a token with the `verify` scope |
| `RACEGUARD_MCP_WORKSPACES` | `true` | accept uploads over HTTP |
| `WORKSPACE_STORAGE_DIR` | `/tmp/workspaces` | where they are unpacked |
| `WORKSPACE_TTL_SECONDS` | 1800 | how long an unused one is kept |
| `MAX_UPLOAD_MB`, `MAX_FILE_MB`, `MAX_FILES` | 25, 2, 2000 | limits, applied on both ends |

`raceguard.mcp_server` remains as a shim for hosts configured against the old
module path.
