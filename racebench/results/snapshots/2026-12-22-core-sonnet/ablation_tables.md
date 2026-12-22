# racebench ablation

2026-12-22T18:17:51+00:00. Agent: `claude -p --safe-mode --restricted --strict-mcp-config --no-session-persistence --tools Read,Edit,Write,Glob,Grep --permission-mode acceptEdits --output-format json --model sonnet`

## Detection on racebench: 14 vulnerable endpoints, 6 safe controls

| Mode | Precision | Recall | F1 | FPR | Confirmed | Localized |
| --- | --- | --- | --- | --- | --- | --- |
| baseline_a_llm_only | 100.0% | 100.0% | 100.0% | 0.0% | n/a | 100.0% |
| baseline_b_static_only | 100.0% | 100.0% | 100.0% | 0.0% | n/a | 100.0% |
| baseline_c_naive_burst | 100.0% | 85.7% | 92.3% | 0.0% | 85.7% | 100.0% |
| full_system | 100.0% | 100.0% | 100.0% | 0.0% | 100.0% | 100.0% |

## Repair, judged independently of the tool that accepted the patch

| Mode | Pass@1 | Pass@3 | Accepted | Right but refused | False-fixed | Rejected | p95 ratio |
| --- | --- | --- | --- | --- | --- | --- | --- |
| baseline_a_llm_only | 100.0% | 100.0% | 14 | 0 | 0.0% | n/a | 1x |
| baseline_b_static_only | 100.0% | 100.0% | 14 | 0 | 0.0% | n/a | 1.01x |
| baseline_c_naive_burst | 85.7% | 85.7% | 12 | 0 | 0.0% | n/a | 1.01x |
| full_system | 100.0% | 100.0% | 13 | 1 | 0.0% | n/a | 1.02x |

## Mechanical half fixes: the check repeated right before the write

| Wrong patches | Passed at 0 ms | Of those, caught at 50 ms | Rejection rate |
| --- | --- | --- | --- |
| 14 | 2 | 2 | 100.0% |

## Median milliseconds per tool call

| Mode | Upload | Delta sync | Static | Sandbox boot | Dynamic |
| --- | --- | --- | --- | --- | --- |
| baseline_a_llm_only | n/a | n/a | n/a | n/a | n/a |
| baseline_b_static_only | n/a | n/a | 393.1 | n/a | n/a |
| baseline_c_naive_burst | n/a | n/a | 32.9 | 1589.7 | 408.5 |
| full_system | n/a | n/a | 92.5 | 1693.3 | 564 |
