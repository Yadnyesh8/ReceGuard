# Security and the sandbox

RaceGuard executes other people's code and other people's SQL. That is a design
constraint from the first commit, not a hardening pass at the end.

## Container mode, the default

The application under test runs with:

* no capabilities (`--cap-drop ALL`, `--security-opt no-new-privileges`),
* a read-only root filesystem with a small writable tmpfs,
* memory and CPU quotas,
* no mount of your source: the app runs from the image built from its
  Dockerfile, and only a generated timing shim is mounted, read-only,
* a port published on loopback only,
* a wall-clock kill,
* a label `raceguard.run=<id>` so cleanup is a label filter rather than a name
  guess.

## inprocess mode is strictly less safe

`inprocess` imports the application under test into the RaceGuard process. It
exists because it drops boot cost from roughly ten seconds to under one, which
is what makes the editor loop usable, and it cannot reproduce races that depend
on more than one process.

The warning is printed **once per run**, not buried here. Anyone running
RaceGuard against a repository they do not control should use container mode.

**The MCP server always verifies in `inprocess` mode**, whatever
`raceguard.yaml` says, so `verify_handler` runs the project's code as the user
running the server. Over HTTP it needs a token with the `verify` scope. Pass
`--no-verify` to turn it off when the project is not yours.

## The governor is not optional

RaceGuard fires bursts of concurrent requests in a loop. Pointed at a shared
environment it will take that environment down, and the tool will be banned
internally the same afternoon.

* **Ownership check.** Before any run, the resolved database URL must be an
  ephemeral instance RaceGuard created. Otherwise it refuses.
* **`--allow-external-target` requires typing the host name** to confirm, and
  even then the concurrency ceiling drops to 4 and amplification is disabled.
* **Backpressure.** On 429 or 503 the run stops, honours `Retry-After`, then
  `RateLimit-Reset`, then exponential backoff with jitter. Continuing to send
  while limited is what gets integrations banned.
* **Advertised limits are respected.** If the target advertises a limit below
  the configured concurrency, the target is refused with the reason.

## Secrets

Environment interpolation in the config resolves at load time and the resolved
values never enter run artifacts. Header values matching a credential pattern
are redacted before serialisation, and response bodies are truncated. Those run
folders get pasted into issues.

An undefined environment variable is an **error**, not an empty string.
Substituting `""` silently produces an unauthenticated request that 401s, after
which the run would report "not reproduced", which would be a lie.

## Uploaded workspaces

A server that accepts uploads runs other people's code on purpose. What it does
about that:

* Archives are read in memory and checked before anything is written. Absolute
  paths, `..`, symlinks, hardlinks, devices and FIFOs are refused, and reading
  stops at the size limit however small the archive was.
* The secret and build-output exclusions run again on the server, so a client
  that skips them still cannot store a key there.
* Uploads always need a key. A workspace answers only to the key that made it.
* `CLOUD_API_KEY` and `RACEGUARD_MCP_TOKENS` leave the server's environment at
  startup, so an uploaded `raceguard.yaml` or app cannot read them from there.

What it does not do: **uploaded code is not isolated from the server.** It runs
as the server's user, so whoever holds a key with the `verify` scope can reach
whatever that user can, other workspaces included. Run one deployment for each
group of people who already trust each other, in a container with no cloud
credentials and no Docker socket, as `docker-compose.yml` does. Set
`RACEGUARD_MCP_VERIFY=false` for a server that only needs to scan.

## The public server

With `RACEGUARD_MCP_PUBLIC=true` nobody needs a key, so nothing sent to the
server is ever executed. Each scan reads the code in its own process, which has
no environment variables to leak and is killed when it goes over its time or
memory limit. An uploaded copy is reachable by anyone who has its id, which is
random and expires. Do not send code there that you may not share.

## Supply chain

Pin the PostgreSQL image by digest, pin every dependency with a lock file, and
enable Dependabot. `raceguard doctor` warns when the image is pinned only by
tag, because a moved tag can silently change verification results.

A tool that people run with Docker access is a tool worth attacking.

## Reporting a vulnerability

See the [security policy](../SECURITY.md). Do not open a public issue.
