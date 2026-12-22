# racebench ablation

2026-12-22T18:45:26+00:00. No agent: repair was not run.

## Detection on racebench hard: 10 vulnerable endpoints, 5 safe controls

| Mode | Precision | Recall | F1 | FPR | Confirmed | Localized |
| --- | --- | --- | --- | --- | --- | --- |
| baseline_b_static_only | 75.0% | 30.0% | 42.9% | 20.0% | n/a | 100.0% |
| baseline_c_naive_burst | 100.0% | 30.0% | 46.2% | 0.0% | 30.0% | 100.0% |
| full_system | 100.0% | 30.0% | 46.2% | 0.0% | 30.0% | 100.0% |

## Median milliseconds per tool call

| Mode | Upload | Delta sync | Static | Sandbox boot | Dynamic |
| --- | --- | --- | --- | --- | --- |
| baseline_b_static_only | n/a | n/a | 428.4 | n/a | n/a |
| baseline_c_naive_burst | n/a | n/a | 44.5 | 1600.4 | 446.5 |
| full_system | n/a | n/a | 44.8 | 1622.2 | 754.5 |
