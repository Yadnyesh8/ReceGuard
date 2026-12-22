# racebench ablation

2026-12-22T18:59:40+00:00. No agent: repair was not run.

## Detection on racebench hard: 10 vulnerable endpoints, 5 safe controls

| Mode | Precision | Recall | F1 | FPR | Confirmed | Localized |
| --- | --- | --- | --- | --- | --- | --- |
| baseline_b_static_only | 100.0% | 100.0% | 100.0% | 0.0% | n/a | 100.0% |
| baseline_c_naive_burst | 100.0% | 100.0% | 100.0% | 0.0% | 100.0% | 100.0% |
| full_system | 100.0% | 100.0% | 100.0% | 0.0% | 100.0% | 100.0% |

## Median milliseconds per tool call

| Mode | Upload | Delta sync | Static | Sandbox boot | Dynamic |
| --- | --- | --- | --- | --- | --- |
| baseline_b_static_only | n/a | n/a | 493.8 | n/a | n/a |
| baseline_c_naive_burst | n/a | n/a | 44.7 | 1612.3 | 431 |
| full_system | n/a | n/a | 44.7 | 1618.1 | 2395.5 |
