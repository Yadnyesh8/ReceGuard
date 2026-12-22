# Frozen results

Raw output of the runs the numbers come from. Everything else under `results/` is
scratch and ignored by git. A snapshot is never edited or overwritten: a new run gets
a new folder, named by date.

| Folder | What it is | Scanner |
| --- | --- | --- |
| `2026-12-22-core-sonnet` | Standard suite, four modes, Claude Sonnet, $5.12 | before the fixes |
| `2026-12-22-hard-first-run` | Hard suite, no agent. **The only score on code the scanner had not seen** | before the fixes |
| `2026-12-23-hard-after-fixes` | Hard suite, no agent, after the scanner was changed because of it | frozen |
| `2026-12-23-core-after-fixes` | Standard suite, no agent, plus the runner's own report | frozen |
| `2026-12-23-empirical-dry-run` | Six AI-written apps, with their source. A trial, too small for a rate | frozen |

## The frozen scanner

The scanner is not to change before it is scored on code it has not seen. This
prints its fingerprint, from the repository root:

```bash
find raceguard/scanner -name '*.py' | sort | xargs shasum -a 256 | shasum -a 256
```

`94f5439ce59c6014de00405bfa35ac38a4d9bc0c3c4ca38ef6c8e69c94d829b2`

If it prints anything else, the next score is not one on unseen code.

## Adding a run

```bash
python -m benchmark.ablation_runner --suite hard --out results/my-run
cp -R results/my-run results/snapshots/YYYY-MM-DD-what-it-is
```
