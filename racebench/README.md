# racebench

Twenty FastAPI endpoints on PostgreSQL 16: fourteen with a real read-decide-write
race (V01-V14) and six correct controls (S01-S06). Nothing is mocked: the runner
fires concurrent HTTP requests at the live app and checks each invariant against
the real database, the real file system or the server's real memory.

```bash
docker compose up -d
uv venv -p 3.12 .venv && VIRTUAL_ENV=.venv uv pip install -e ".[dev]"
.venv/bin/uvicorn app.main:app --port 8000          # one worker: V13/S06 race on process memory
.venv/bin/pytest tests/test_functional.py            # sequential sanity + manifest line numbers
.venv/bin/python -m benchmark.runner --runs 3        # -> results/baseline_run.json
```

`RACEBENCH_WIDEN_MS=25` sleeps between check and write in the vulnerable handlers.
It is off by default; every vulnerable case breaks at 0.

## The hard suite

`hard/` is a second app: fifteen endpoints (H01-H15) split over routers, services
and repositories. Ten are racy and most look handled, for example a row locked
after its value was read, a commit that lets go of the lock, a lock keyed by the
wrong thing, a version compared only in Python, or a status hidden behind a
property. Five are safe and look racy. `hard/ground_truth.json` gives the file and
line of each check, decision and write, and why the endpoint is what it is.

```bash
../.venv/bin/python -m benchmark.ablation_runner --suite hard --no-agent   # about a minute
```

The cases were written and frozen before RaceGuard was run on them, and the first
score is kept beside the later one. The scanner was then changed because of what
they showed, so **only the first score says how it does on code it has not seen**.

| `full_system`, 2026-12-23 | Races found | False alarms |
| --- | --- | --- |
| First run, scanner unchanged | 3 of 10 | 0 of 5 |
| After the fixes | 10 of 10 | 0 of 5 |

Static findings alone also raised one false alarm on the first run (H11). A burst
at 0 ms confirms the same races as one at 50 ms here, so this suite tests the
scanner and not the added delay.

`tests/hard_fixes.py` holds one correct fix per race, all of which RaceGuard has to
accept.

## How the burst works

Each request sends its headers and all but the last byte of its body, waits on an
`asyncio.Barrier`, then all final bytes go out together. The server starts no
handler until a body is complete, so the handlers start within microseconds of
each other. Without this, httpx sends the requests about a millisecond apart and
the short windows (V09, V13, V14) never overlap.

## Scoring a tool

```bash
python -m benchmark.evaluator --predictions findings.json \
    --post-patch-run results/post_patch_run.json   # optional: rerun the runner after patching
```

`findings.json` is `{"tool": "...", "findings": [{"file_path", "function_name",
"line_start", "line_end", "confirmed"}]}`. `benchmark/raceguard_adapter.py`
converts a `raceguard scan --format json` report into it, and the MCP tool
`export_findings(verify=True)` writes it directly, with `confirmed` filled in from
live runs. The scores are written as JSON, Markdown and LaTeX.

## Ablation

```bash
docker compose up -d
../.venv/bin/python -m benchmark.ablation_runner --no-agent   # no LLM, about 5 minutes
../.venv/bin/python -m benchmark.ablation_runner              # all four modes
```

Use an environment that has `raceguard` installed; the repository's own does.

| Mode | Finds races with | Accepts a patch when |
|---|---|---|
| `baseline_a_llm_only` | the agent reading the code | the agent reviews its edit and leaves it alone |
| `baseline_b_static_only` | static findings | a rescan is clean |
| `baseline_c_naive_burst` | findings a burst at 0 ms confirms | `verify_patch(delay_ms=0)` says `RESOLVED` |
| `full_system` | findings a burst at 50 ms confirms | `verify_patch(delay_ms=50)` says `RESOLVED` |

Each endpoint gets up to three edits in a fresh copy, with the mode's answer fed
back after each. Results go to `results/ablation_summary.json`,
`ablation_tables.md` and `ablation_tables.tex`; `ablation_raw.json` keeps every
patch and answer. `--resume` carries on after an interruption and `--only V01 S01`
runs a subset.

**The agent.** By default `claude -p` with no shell, no MCP servers and none of
your own instructions. `--agent-cmd` takes any command that reads a prompt on
stdin and edits files in its working directory. An agent that fails to start or
log in stops the run; it is never scored as a wrong answer. A full run makes up to
170 agent calls.

**What the agent sees.** A copy of `app/` from `benchmark/blind.py`, where nothing
is called `safe`, `vulnerable` or `widen`. The endpoints are dealt into two files
with seven races and three safe ones each, so a file, a name or a route says
nothing about the answer. It cannot see `raceguard.yaml`, which states each
invariant. One hint is left: five safe endpoints do the same job as a racy one, so
the two can be compared.

**Who judges.** `benchmark/oracle.py`, not RaceGuard. A patch is correct when
one-at-a-time requests are answered as before and the invariant holds in bursts at
natural speed and with every database, file and sleep call slowed by 20 ms. That
delay is the same everywhere, so the judge does not depend on where RaceGuard
thinks the race is.

**False-fix rejection rate.** Of the wrong patches that a burst at 0 ms lets
through, the share that the burst at 50 ms rejects. It is reported for the agent's
patches and for fourteen half fixes made mechanically: the read and check repeated
right before the write. Read it with its counts, which are small.

## Frozen results

`results/snapshots/` is the only part of `results/` kept in git: the raw output behind
the numbers above, and the fingerprint of the frozen scanner. See its
[README](results/snapshots/README.md).

## Races in AI-written code

`empirical/` measures how often a coding agent writes a race when nobody mentions
one. `prompts.json` holds twelve ordinary feature requests (checkout, withdrawal,
promo code, seat, bid, one-time code, room booking, signup, points, quota, team
seats, refund). A test fails if a prompt contains a word such as "concurrent",
"lock" or "race".

```bash
../.venv/bin/python -m empirical.run_study --samples 3         # generate, check, repair
../.venv/bin/python -m empirical.run_study --no-agent --apps DIR   # check DIR/<prompt id>-<n>/app
```

1. The agent writes each app in an empty folder, told only what the feature does.
2. An app that does not answer one-at-a-time requests as asked is listed as
   unusable and left out of the rates.
3. The independent judge and RaceGuard each decide whether the endpoint is racy.
   The report gives both rates and every app they disagree on.
4. Races RaceGuard confirms go back to the agent with the proof, for up to three
   edits. A repair counts when `verify_patch` accepts it and the judge agrees.

Results go to `results/empirical_study.json` and `.md`; `empirical_raw.json` keeps
every patch and verdict with the exact model version. Rates come with a 95%
interval, and with few apps it is wide.

Both checks count successful answers, or read a total back over HTTP, because each
app has its own tables. The prompts ask for production code, which probably makes
races rarer than in quick prototypes. The generated apps run on your machine, on
loopback, as your user.
