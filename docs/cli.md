# CLI

Binary: `accounting` (installed by `pip install`).

```
accounting [--json] run      LEDGER [--policy FILE] [--prices FILE] [--strict] [--json]
accounting [--json] validate LEDGER [--policy FILE] [--prices FILE] [--json]
accounting [--json] schema   [ledger|result] [--out DIR] [--check DIR] [--json]
```

A `typer` app. `--json` is a callback option on the app and an option on every
verb, so it is accepted before or after the verb (the one after the verb
wins). `-h` and `--help` both work.

## Verbs

1. `run`: books the ledger. Prints a human summary or, with `--json`, the full `Result` (see `accounting schema result`). `--strict` stops at the first price gap.
2. `validate`: parses the ledger against the model and runs the structural checks that need no prices (duplicate ids, invalid legs, naive timestamps, links to unknown events, links that do not conserve quantity, events in more than one link). Prints `valid` or the problems; `--json` prints the exceptions list.
3. `schema`: prints one schema (default `ledger`), or writes both into `--out DIR`, or with `--check DIR` fails when the files there differ from what the code generates.

There is no `value` verb since 0.12: the engine values nothing at market (policy 05 rule 1.5), except open perpetual positions at the ledger's `valuations` under `perp_valuation: fair_value` ([policy.md](policy.md#perpetuals-at-fair-value)) and coins below their cost at its `holding_valuations` under `spot_valuation: lower_of_cost_and_market` ([policy.md](policy.md#coins-at-the-lower-of-cost-and-market)).

## Ledger file

```json
{
  "policy": { "cost_method": "fifo", "lot_scope": "compartment", "functional_currency": "EUR", "cash": ["USDC"] },
  "prices": [ {"asset": "USDC", "quote": "EUR", "time": "2026-01-02T00:00:00Z", "source": "market", "price": "0.9"} ],
  "events": [ {"id": "e1", "time": "2026-01-02T10:00:00Z", "legs": [ {"asset": "BTC-PERP", "quantity": "1", "compartment": "dydx:0", "tag": "trade"}, {"asset": "USDC", "quantity": "-50000", "compartment": "dydx:0", "tag": "trade"} ]} ],
  "links": [ {"src": "wd", "dst": "recv"} ]
}
```

`policy` and `prices` may be omitted from the file and given with `--policy` and `--prices`. `prices` holds the prices the events need: a row prices its own UTC day from its time on, and a day without one is a gap (nothing carries forward). `valuations`, optional and only under `perp_valuation: fair_value`, lists the instants open perpetual positions are measured at, with their marks ([model.md](model.md#valuation-and-mark)). `holding_valuations`, optional and only under `spot_valuation: lower_of_cost_and_market`, lists the instants coins are compared with their cost at, with their prices ([model.md](model.md#holdingvaluation-and-holdingprice)). Decimals are strings (numbers are accepted); timestamps are ISO 8601 with a timezone.

## JSON shapes

- `run --json`: `Result` per `accounting schema result`: `{policy, lots[], liabilities[], realized[], flows[], moves[], balances[], prices[], exceptions[], complete, rollovers[], positions[], journal[], open_rows[], valued[], valued_holdings[], schema_version}`.
- `validate --json`: a list of `ExceptionItem` `{code, event, message, detail}`.
- `schema --check DIR --json`: `[]` when up to date.

## Process status

Completed calculations return zero, including results containing exceptions or
price gaps. Inspect `complete` and `exceptions` in the result. `validate` returns
its findings as a list and also completes successfully.

Runtime failures, a price gap with `--strict`, and stale `schema --check` files
return one. Argument or input validation errors return two.
