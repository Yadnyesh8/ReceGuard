# racebench ablation

2026-12-22T19:02:04+00:00. No agent: repair was not run.

## Detection on racebench core: 14 vulnerable endpoints, 6 safe controls

| Mode | Precision | Recall | F1 | FPR | Confirmed | Localized |
| --- | --- | --- | --- | --- | --- | --- |
| baseline_b_static_only | 100.0% | 100.0% | 100.0% | 0.0% | n/a | 100.0% |
| baseline_c_naive_burst | 100.0% | 85.7% | 92.3% | 0.0% | 85.7% | 100.0% |
| full_system | 100.0% | 100.0% | 100.0% | 0.0% | 100.0% | 100.0% |

## Mechanical half fixes: the check repeated right before the write

| Wrong patches | Passed at 0 ms | Of those, caught at 50 ms | Rejection rate |
| --- | --- | --- | --- |
| 14 | 2 | 2 | 100.0% |

## Median milliseconds per tool call

| Mode | Upload | Delta sync | Static | Sandbox boot | Dynamic |
| --- | --- | --- | --- | --- | --- |
| baseline_b_static_only | n/a | n/a | 412.1 | n/a | n/a |
| baseline_c_naive_burst | n/a | n/a | 32.7 | 1582.5 | 411.5 |
| full_system | n/a | n/a | 32.4 | 1725.6 | 573 |
