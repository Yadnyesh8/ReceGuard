# Real-world cases

Nine endpoints rebuilt from public race-condition reports, plus three written
correctly. They are a held-out set: none of this code was used to develop or
tune the scanner, and the benchmark scores it separately from
`tests/corpus/`, which the scanner was built against.

## Where each one comes from

| Endpoint | Source | What is known |
|---|---|---|
| `POST /cards/transfer` | Starbucks, "Hacking Starbucks for unlimited coffee", Egor Homakov, [sakurity.com](https://sakurity.com/blog/2015/05/21/starbucks.html), 2015 | full write-up |
| `POST /offers/{id}/accept` | Stripe, HackerOne #1849626, [HackerOne blog](https://www.hackerone.com/blog/how-business-logic-vulnerability-led-unlimited-discount-redemption), 2024 | full write-up |
| `POST /register` | web2py `IS_NOT_IN_DB`, [web2py-users](https://groups.google.com/g/web2py/c/Z581Pk3RCYI), 2008 | full thread |
| `POST /gift-codes/redeem` | Reverb.com, HackerOne [#759247](https://hackerone.com/reports/759247) | title only |
| `POST /invites` | Keybase, HackerOne [#115007](https://hackerone.com/reports/115007) | title only |
| `POST /stores/{id}/staff` | Shopify, HackerOne [#176127](https://hackerone.com/reports/176127) | title only |
| `POST /promos/apply` | Instacart, HackerOne [#157996](https://hackerone.com/reports/157996) | title only |
| `POST /definitions/{id}/vote` | Urban Dictionary, HackerOne [#152717](https://hackerone.com/reports/152717) | title only |
| `POST /players/{id}/activate-email` | InnoGames, HackerOne [#509629](https://hackerone.com/reports/509629) | title only |

The correct versions in `realworld/routes/correct.py` follow the fixes the
first three sources describe: a row lock in primary key order, one
conditional `UPDATE`, and an upsert against a unique constraint.

## What these are not

They are reconstructions, not the original code. Most of the original systems
were not Python, and for six of the nine only the report title is public, so
the handler is the plain reading of that title in FastAPI and async
SQLAlchemy. The code was written in deliberately varied styles (ORM `get`,
`select`, raw SQL through `text()`, a check inside a service function) so the
set does not only contain shapes the scanner already knows.

They were still written by the people who wrote the scanner. A truly
independent set would be code nobody on the project wrote. Treat the numbers
as stronger than the main corpus, and weaker than that.

## Running them

```bash
pip install -e .
raceguard scan .
python ../../bench/run.py --app realworld    # verify, fix, reverify (needs Docker)
```
