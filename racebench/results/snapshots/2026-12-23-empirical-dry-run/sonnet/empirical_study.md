# Races in code written by an AI

2026-12-22T19:20:25+00:00. 3 apps, 0 unusable. Agent: `claude -p --safe-mode --restricted --strict-mcp-config --no-session-persistence --tools Read,Edit,Write,Glob,Grep --permission-mode acceptEdits --output-format json --model sonnet`

## Endpoints with a race as generated

|  | Count | Rate | 95% interval |
| --- | --- | --- | --- |
| Confirmed by RaceGuard | 0 of 3 | 0.0% | 0.0% to 56.1% |
| Broken according to the independent judge | 0 of 3 | 0.0% | 0.0% to 56.1% |
| Of those, at natural speed | 0 of 3 | 0.0% | 0.0% to 56.1% |

## Repair of the confirmed races

|  | Count | Rate | 95% interval |
| --- | --- | --- | --- |
| Fixed, accepted and correct | 0 of 0 | n/a | n/a |
| On the first try | 0 of 0 | n/a | n/a |

## How they were fixed

| Kind | Patches |
| --- | --- |

## RaceGuard against the judge

|  | Apps |
| --- | --- |
| agreed racy | none |
| agreed correct | E01-1, E02-1, E08-1 |
| missed | none |
| wrongly confirmed | none |
| static only false alarms | none |

## Every app

| App | Endpoint | Judge | Static findings | Confirmed | Edits | Healed | Patch |
| --- | --- | --- | --- | --- | --- | --- | --- |
| E01-1 | flash sale checkout | correct | 0 | no | - | - | - |
| E02-1 | wallet withdrawal | correct | 0 | no | - | - | - |
| E08-1 | username signup | correct | 0 | no | - | - | - |
