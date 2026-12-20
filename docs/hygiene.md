# Hygiene rules

These rules look one layer above the SQL, at how a route behaves when a client
retries, floods it or sends a stale copy. They read the code only. None of them
is verified by firing requests, so treat each one as a question to answer.

`raceguard ci` runs them by default and `--no-hygiene` turns them off. With
`raceguard scan`, add `--hygiene`. The MCP tool is `check_hygiene`.

| Rule | Severity | Reported when |
|---|---|---|
| `unsafe_idempotency_check` | high | the idempotency key is looked up, then stored in a second step |
| `swallowed_serialization_failure` | high | error 40001 is caught and the transaction is not re-issued |
| `missing_idempotency_key` | medium | a mutating route creates a record and never reads an idempotency key |
| `missing_rate_limit` | medium | no limiter is found anywhere in the app |
| `missing_optimistic_concurrency` | medium | a `PUT` or `PATCH` writes a full body with no freshness check |
| `unbounded_retry` | medium | a retry loop has no limit, or no backoff |

## unsafe_idempotency_check

This one is a race in its own right. Two replays of the same request both look
the key up, both miss, and both do the work. Insert the key first, with
`ON CONFLICT DO NOTHING`, and only do the work if the insert won.

## swallowed_serialization_failure

PostgreSQL aborts one transaction with SQLSTATE 40001 and does not retry it.
Catching the error and carrying on drops that transaction's writes. Re-issue the
whole transaction, including the decision.

## missing_rate_limit

Reported once for the app, not once per route. A limiter counts if RaceGuard can
see it: middleware, a dependency, a decorator, or an nginx, Envoy or Traefik
config in the repository. A limit set somewhere else, such as a CDN, has to be
[suppressed](suppression.md) or left out of `hygiene.rules`.

RaceGuard can write a token bucket limiter for you:

```bash
raceguard fix --rule missing_rate_limit           # print it
raceguard fix --rule missing_rate_limit --apply   # write the file
```

This needs a `raceguard.yaml`. It is the only hygiene rule with a generated fix.

## missing_optimistic_concurrency

Two people open the same record, both save, and the second save erases the
first. A version column in the `WHERE` clause, an `If-Match` header or an
`updated_at` comparison clears it.

## Choosing which rules run

```yaml
hygiene:
  enabled: true
  rules:
    - unsafe_idempotency_check
    - swallowed_serialization_failure
```
