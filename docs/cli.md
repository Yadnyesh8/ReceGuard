<!-- Generated from the CLI by web/build_docs.py. Do not edit. -->

# Command reference

`raceguard COMMAND --help` prints the same text. Every command exits with
`0` when nothing is above the gate, `1` on findings or violations, `2` on a
configuration error, `3` when Docker or the network failed, and `4` when
interrupted.

## scan

Static scan for read-modify-write windows. No Docker required.

```
raceguard scan [PATHS...] [OPTIONS]
```

| Option | Default | Meaning |
|---|---|---|
| `PATHS` |  | Files or directories to scan. pre-commit passes several. |
| `--format`, `-f` | `text` | text \| json \| sarif \| html |
| `--min-confidence` | `medium` | high \| medium \| low |
| `--show-suppressed` |  | Also list suppressed findings with their reasons. |
| `--hygiene` |  | Also run the hygiene rules. |
| `--fail-on` | `high` | Gate: high \| medium \| low \| never |
| `--config`, `-c` |  | Path to raceguard.yaml; found automatically when unset. |
| `--output`, `-o` |  | Write to a file. |
| `--no-cache` |  | Parse every file again. |
| `--verbose`, `-v` |  | Show debug logging. |

## verify

Boot an ephemeral PostgreSQL, fire concurrent requests, check the invariant.

```
raceguard verify [OPTIONS]
```

| Option | Default | Meaning |
|---|---|---|
| `--target`, `-t` |  | Target id; repeatable. |
| `--trials` |  | Trials per phase; overrides the config. |
| `--concurrency` |  | Requests fired at once; overrides the config. |
| `--mode` |  | container \| inprocess |
| `--no-amplify` |  | Natural timing only. |
| `--format`, `-f` | `text` | text \| json \| html |
| `--config`, `-c` |  | Path to raceguard.yaml; found automatically when unset. |
| `--output`, `-o` |  | Write to a file. |
| `--allow-external-target` |  | Type the host name to confirm firing at something RaceGuard did not create. |
| `--verbose`, `-v` |  | Show debug logging. |

## fix

Propose a change. Prints a diff and exits unless --apply is given.

```
raceguard fix [OPTIONS]
```

| Option | Default | Meaning |
|---|---|---|
| `--target`, `-t` |  | Target id from raceguard.yaml. |
| `--finding` |  | Finding id from a scan. |
| `--rule` |  | A hygiene rule, e.g. missing_rate_limit. |
| `--apply` |  | Apply, reverify, and run your tests. |
| `--strategy` |  | Use one of the ranked alternatives instead of the table's pick. |
| `--path` | `.` | Project root, used without a config. |
| `--config`, `-c` |  | Path to raceguard.yaml; found automatically when unset. |
| `--verbose`, `-v` |  | Show debug logging. |

## init

Generate raceguard.yaml from a scan. Nobody hand writes that file.

```
raceguard init [PATH] [OPTIONS]
```

| Option | Default | Meaning |
|---|---|---|
| `PATH` | `.` | Project root to scan. |
| `--force` |  | Overwrite an existing raceguard.yaml. |

## adopt

Wire RaceGuard into this repository. Creates files, never overwrites one.

Scans, records today's findings as a baseline so the first build is green
and only NEW windows block, writes the CI workflow, and prints the two
snippets it will not edit into your files for you.

```
raceguard adopt [PATH] [OPTIONS]
```

| Option | Default | Meaning |
|---|---|---|
| `PATH` | `.` | Repository root. |
| `--dry-run` |  | Say what would be written. |

## report

Re-render a stored run.

```
raceguard report [OPTIONS]
```

| Option | Default | Meaning |
|---|---|---|
| `--run` | `latest` | Run id, or 'latest'. |
| `--format`, `-f` | `text` | text \| html \| json |
| `--output`, `-o` |  | Write to a file. |

## clean

Remove containers and trial databases left behind by a killed run.

```
raceguard clean [OPTIONS]
```

| Option | Default | Meaning |
|---|---|---|
| `--runs` |  | Also delete stored run folders. |
| `--force` |  | Remove containers even if a run appears to be in progress. |

## doctor

Check Docker, image pull, ports, permissions, and the config.

```
raceguard doctor [OPTIONS]
```

| Option | Default | Meaning |
|---|---|---|
| `--config`, `-c` |  | Path to raceguard.yaml; found automatically when unset. |

## version

Print the version.

```
raceguard version
```


## ci

Scan, verify what changed, gate, and emit every report the CI host reads.

Exit 0 clean, 1 gated findings or violations, 2 configuration, 3 infrastructure.

```
raceguard ci [PATH] [OPTIONS]
```

| Option | Default | Meaning |
|---|---|---|
| `PATH` | `.` | Project root. |
| `--provider` | `auto` | auto \| github \| gitlab \| generic |
| `--base` |  | Diff base ref; auto-detected per provider. |
| `--changed-only`, `--all-files` |  | Gate on findings in changed files only (default: on for pull requests). |
| `--fail-on` | `high` | high \| medium \| low \| never |
| `--baseline` |  | Accepted findings, by fingerprint. |
| `--verify`, `--no-verify` |  | Verify targets whose handler changed. |
| `--verify-required` |  | Fail (exit 3) rather than skip when Docker is missing. |
| `--budget-seconds` |  | Wall clock cap for verification. |
| `--hygiene`, `--no-hygiene` | on | Run the hygiene rules too. |
| `--sarif` | `raceguard.sarif` | SARIF 2.1.0 output; '' to skip. |
| `--json` |  | Machine readable output path. |
| `--codequality` |  | GitLab Code Quality report path. |
| `--summary` |  | Markdown summary path. |
| `--annotations`, `--no-annotations` | on | Inline annotations in the CI log. |
| `--comment`, `--no-comment` |  | Sticky PR/MR comment. |
| `--category` | `raceguard` | SARIF category. |

## upload-workspace

Send a project to a hosted RaceGuard server and print its workspace id.

The first run uploads everything that .gitignore and the secret filter let
through. Later runs send only what changed. The key comes from CLOUD_API_KEY.

```
raceguard upload-workspace [REPO_PATH] [OPTIONS]
```

| Option | Default | Meaning |
|---|---|---|
| `REPO_PATH` | `.` | Project to send. |
| `--url` |  | The server's address. |
| `--json` |  | Print the full report as JSON. |

## baseline write

Record every current finding's fingerprint so the next run does not gate on it.

```
raceguard baseline write [PATH] [OPTIONS]
```

| Option | Default | Meaning |
|---|---|---|
| `PATH` | `.` | Project root. |
| `--output`, `-o` | `.raceguard/baseline.json` | Write to a file. |

## baseline check

Exit 1 on findings above the gate that are not in the baseline; report stale entries.

```
raceguard baseline check [PATH] [OPTIONS]
```

| Option | Default | Meaning |
|---|---|---|
| `PATH` | `.` | Project root. |
| `--baseline`, `-b` | `.raceguard/baseline.json` | The baseline file to compare with. |
| `--fail-on` | `high` | Gate: high \| medium \| low \| never |

## mcp serve

Start the MCP server. Settings come from RACEGUARD_MCP_* with these overrides.

```
raceguard mcp serve [OPTIONS]
```

| Option | Default | Meaning |
|---|---|---|
| `--transport` |  | stdio \| http |
| `--host` |  | HTTP bind address. |
| `--port` |  | HTTP port. |
| `--project-root` |  | Sandbox root for every path. |
| `--allow-any-path` |  | Disable the path sandbox (stdio only). |
| `--allow-anonymous` |  | HTTP without bearer tokens (loopback only). |
| `--no-verify` |  | Disable verify_handler entirely. |

## mcp install

Print (or write) the host configuration that launches this server over stdio.

```
raceguard mcp install HOST [OPTIONS]
```

| Option | Default | Meaning |
|---|---|---|
| `HOST` |  | claude-desktop \| claude-code \| cursor \| vscode |
| `--write` |  | Write into the host's config file. |
| `--project-root` |  | Project the server may read; the working directory when unset. |
