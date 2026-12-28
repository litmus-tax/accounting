# Architecture

`litmus-accounting` is a pure calculation engine: callers hand it selected facts, policy and prices, and it returns lots, realized PnL, flows, the open-lot rows at `as_of` and an exceptions report without fetching, interpreting sources or choosing policy. `model` is the leaf contract every other module builds on; `codec` and `schema` are its JSON boundary; `pricing` is the protocol the caller implements; `engine/` books the ledger and values nothing at market but what the policy says, at the instants and prices the caller gives (portfolio values); `cli` wraps all of that. The behavioral reference is the [technical documentation](index.md); this page holds the module map.

## Module map

`scripts/check.py` runs `scripts/structure.py` first. `structure.toml` is the source of truth: it declares the layers (top-level packages, or root modules named by their stem), the layers each may import, and one entry per module with its responsibility. The check fails when a module under `pkg/src/litmus/accounting` has no entry, when an entry names a module that no longer exists, when a module exceeds 400 lines without `split_pending = N`, when a module imports a layer outside its allowance without `layering = N` (issue N tracks the violation; remove the import and the marker together), or when the tables below are stale. Paths are relative to `pkg/src/litmus/accounting/`; an `__init__.py` holding nothing but a docstring needs no entry. `python scripts/structure.py --print-unlisted` drafts entries for unknown modules and `python scripts/structure.py --render` regenerates the tables below. Edit `structure.toml`, not the tables.

<!-- structure:begin -->
### Root

| Module | Responsibility | May import |
| --- | --- | --- |
| `__init__.py` | Exposes `calculation` and `pricing` as package attributes. | `engine`, `pricing` |
| `cli.py` | `accounting [--json] {run,validate,schema}` Typer app; findings in results, runtime failures exit 1, usage errors exit 2. | `codec`, `schema`, `engine`, `model`, `pricing` |
| `codec.py` | JSON in and out through `pydantic.TypeAdapter` over the model dataclasses (Decimal strings, ISO datetimes). | `model` |
| `model.py` | Frozen-dataclass ledger input (events, legs, links, liabilities, policy) and output records; the one schema for library, CLI and JSON. (split pending: #1) | — |
| `pricing.py` | The `Pricing` protocol, the daily `TablePricing`, the policy-applying `Valuer`, recorded price answers and `PriceGap`. | `model` |
| `schema.py` | JSON Schema for the ledger and the result generated from the model, for `accounting schema`. | `codec` |

### engine

| Module | Responsibility | May import |
| --- | --- | --- |
| `engine/__init__.py` | Exposes `calculation` and re-exports `run` and `validate`. | `engine`, `model`, `pricing` |
| `engine/arithmetic.py` | Exact finite-decimal sums and differences for conservation after bounded division. | `engine`, `model`, `pricing` |
| `engine/booking.py` | Legs into lots with perpetual-compartment settlement shortfalls, income and expense flows, trades and perpetual fills. | `engine`, `model`, `pricing` |
| `engine/calculation.py` | `run`: the engine over a ledger in time order, checking the cost identity after each group, then the open-lot rows, rounding and the journal; `Engine` books one event in the contract's order. | `engine`, `model`, `pricing` |
| `engine/checks.py` | Structural checks that need no prices: invalid and duplicate events, dependencies, and links (unknown events, conflicts, mismatches), and valuations of positions and of holdings. | `engine`, `model`, `pricing` |
| `engine/core.py` | The engine's state and booking primitives: lot keys, the exceptions report, market values, legs into lots, and the liability ledger. | `engine`, `model`, `pricing` |
| `engine/debt.py` | Liabilities: borrowing, accrued and reversed interest, repayment and its liability side. | `engine`, `model`, `pricing` |
| `engine/journal.py` | The double-entry journal recorded as the engine books: lines per event on named accounts, balance checked, rounded lines with a `rounding` residue line. | `engine`, `model`, `pricing` |
| `engine/lots.py` | `LotBook`: open lots per key, sign-crossing closes and FIFO/LIFO/HIFO/average consumption order. | `engine`, `model`, `pricing` |
| `engine/opaque.py` | Opaque positions (policy 05 rule 14): entries carrying basis, redemptions at market value with cost recovery, `performance` results, and the empty compartment. | `engine`, `model`, `pricing` |
| `engine/operations.py` | Structural checks and stable causal ordering for generic basis operations. | `engine`, `model`, `pricing` |
| `engine/perps.py` | Open perpetual positions on a settled basis: fill pairing, entry basis per `perp_cost_method`, realized P&L in the settlement asset, and the carrying amount a reduction releases. | `engine`, `model`, `pricing` |
| `engine/records.py` | A lot book's records: the working `OpenLot`, `Consumed` and `Applied`, the HIFO rank, and exact allocation of a lot's origins; and the working `OpenLiability`. | `engine`, `model`, `pricing` |
| `engine/remaining.py` | What the books hold at cost without prices: the cost identity after each group and the open-lot rows at `as_of`. | `engine`, `model`, `pricing` |
| `engine/rollovers.py` | Rollovers: atomic basis carries, with allocation by market value across several outputs. | `engine`, `model`, `pricing` |
| `engine/rounding.py` | Rounds money outputs to the minor unit by running total per journal account; the rows and open-lot rows restate the rounded lines. | `engine`, `model`, `pricing` |
| `engine/totals.py` | A lot book's exact quantities: per-key running totals of quantity and basis, each asset's shortfall, and the 1e-18 quantity net (policy 05 rule 20.3). | `engine`, `model`, `pricing` |
| `engine/transfers.py` | Transfers: linked pairs at carried basis, unlinked ones by their boundary basis, sides in opaque compartments routed to their positions, income before transfers. | `engine`, `model`, `pricing` |
| `engine/valuations.py` | Open perpetual positions at fair value: measuring each at a valuation's marks, and booking every change in its carrying amount; the primitive write-downs share. | `engine`, `model`, `pricing` |
| `engine/write_downs.py` | Coins at the lower of cost and market: the rule on its own (`below_cost`), comparing each with its cost at a holding valuation, and giving back, after each event, what belonged to the units that left. | `engine`, `model`, `pricing` |
<!-- structure:end -->
