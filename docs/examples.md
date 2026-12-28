# Worked examples

Each example is a ledger under `examples/`; run it with
`accounting run examples/<name>.json` (add `--json` for the full result).
Figures below are what the engine prints.

## 1. Notional perp (`perp.json`)

dYdX-style: the position is an asset, cash moves by `-size × price - fee`,
realized PnL is an output. Policy: FIFO, per-compartment lots, EUR books via
`quote_path: ["USD"]`, `cash: ["USDC", "USD", "EUR"]`.

| Event | Legs |
|---|---|
| `dep` | `+100000 USDC` transfer (unlinked on purpose) |
| `open` | `+1 BTC-PERP`, `-50000 USDC`, fee `-10 USDC` |
| `fund` | `-2.5 USDC` expense `funding` |
| `close` | `-1 BTC-PERP`, `+55000 USDC`, fee `-11 USDC` |
| `wd` → `recv` | `-1000 USDC` at `dydx:0`, `+1000 USDC` at `evm:0xabc`, linked |

Result: realized PnL `4500 EUR` on `BTC-PERP` (`(55000 - 50000) × 0.9`), zero FX
PnL on the USDC lots at a fixed rate, fees `18.9 EUR` and funding `2.25 EUR` as
expenses, one `unmatched_transfer` for the deposit, exit 3. The link moves
`1000 USDC` of basis to `evm:0xabc` (`moves` has one row).

Note that the position asset never needs a price: the USDC side fixes the
trade's value because USDC is in `cash`. Put `BTC-PERP` in `position_assets`
to allow shorts without a `negative_position` exception (the example does not,
because it only goes long).

## 2. Asset-changing bridge (`bridge.json`)

Bridging 0.999 ETH on Ethereum into 99 HYPE on Hyperliquid is not a transfer:
the asset changes, so a link cannot conserve quantity and a carried basis
would be a fiction. It is one **two-leg trade event whose legs sit in
different compartments**:

```json
{"id": "bridge:evm->hl", "time": "2026-02-10T12:00:00Z", "legs": [
  {"asset": "ETH",  "quantity": "-0.999", "compartment": "evm:0xabc", "tag": "trade", "label": "bridge_initiate"},
  {"asset": "HYPE", "quantity": "99",     "compartment": "hl:0xabc",  "tag": "trade", "label": "bridge_claim"}
]}
```

Neither side is cash, so the received side fixes the value: `99 HYPE × 20 EUR
= 1980 EUR`. That is the disposal proceeds of the ETH (basis `0.999 × 1530 =
1528.47`, PnL `451.53`) and the basis of the new HYPE lot in `hl:0xabc`. The
portfolio layer builds this event from the two bridge records (initiate on the
EVM unit, claim on the Hyperliquid unit).

The same ledger shows the other kind of bridge: `100 USDC` leaving Hyperliquid
and `100 USDC` arriving on Ethereum is the **same asset**, so it is a linked
transfer, and the `0.5 USDC` the bridge kept is a separate fee leg on the claim
event (an expense of `0.45 EUR`). Asset identity (is bridged USDC the same
asset as native USDC? is WETH ETH?) is decided by the caller before the ledger
is built; once two ids are equal the bridge is a plain link.

Result: realized PnL `451.50 EUR` (the bridge plus `-0.03` on the gas fee's
ETH), expenses `1.95 EUR`, open lots `99 HYPE` at `1980.00` and `99.5 USDC` at
`89.55`, two `unmatched_transfer` exceptions for the external deposits. The
open-lot rows hold the same two holdings at cost; valuing them is the caller's
(portfolio's live layer).

## 3. PnL-settled venue (`pnl_settled.json`)

A CEX futures account whose export shows cash moving by realized PnL, funding
and commission, and never the position. The engine has no venue concept and
the position is invisible to it; the venue's figures are cash flows in the
settlement asset:

| Event | Legs |
|---|---|
| `cex:dep` | `+1000 USDT` transfer |
| `cex:pnl-1` | `+50 USDT` income `realized_pnl`, fee `-0.4 USDT` `commission` |
| `cex:funding` | `-1.25 USDT` expense `funding` |
| `cex:pnl-2` | `-20 USDT` expense `realized_pnl` |

Result: income `45.00 EUR`, expenses `19.49 EUR` (`0.36 + 1.125 + 18`, rounded
to the cent), one USDT pool of `1028.35` under average cost, no position lot,
no unrealized. The engine only guarantees that the
cash reconciles: it cannot measure a position it is never told about. Send the
fills as `position` legs to value what is open at a year end (example 6).

## 4. Spot with capitalized fees under HIFO (`spot.json`)

Two BTC buys (`10000` and `30000 EUR`, fees `10` and `30`), one sale for
`25000` with a `25` fee, `fee_treatment: capitalize`, `cost_method: hifo`,
`minor_unit: 2`.

- Basis of the lots: `10010` and `30030` (fees capitalized on acquisition).
- HIFO sells the `30030` lot first.
- Proceeds `24975` (`25000 - 25`, the fee deducted; `fees: 25.00` on the row).
- Realized PnL `-5055.00`; no `Flow` rows at all, exit 0.

Under the default `fee_treatment: expense` the same ledger gives PnL `-5000`
on the sale and three expense flows of `10`, `30` and `25`.

## 5. Loan with accrued interest (`loan.json`)

An Aave-style facility: borrow `5000 USDC` against a wallet that holds ETH,
accrue `20 USDC` of unpaid interest, buy `20 USDC` with ETH, repay `5000`.
Policy: FIFO, per-compartment lots, EUR. The price table has a row on every
day an event needs one: the engine carries no price forward.

| Event | Legs |
|---|---|
| `buy` | `+1 ETH`, `-2000 EUR` |
| `borrow` | `+5000 USDC` borrow `aave-v3`, fee `-0.001 ETH` gas |
| `accrue` | `+20 USDC` borrow labelled `interest` |
| `swap` | `-0.01 ETH`, `+20 USDC` |
| `repay` | `-5000 USDC` repay `aave-v3` |

Result: the borrow opens a `5000 USDC` lot at `4500 EUR` and a liability of
the same size, no income. The accrual grows the liability to `5020 USDC`
(`4518 EUR`) and opens no lot. The repay is a FIFO disposal of the borrowed
lot at `0.95`: PnL `250.00`, plus `-2.00` on the swap's ETH; the liability
releases `4500` of basis and `20 USDC` (`18.00 EUR`) remain owed. Exit 0.
The open-lot rows hold the liability at its carrying value, `18.00 EUR`: it is
carried at cost until repaid, and its market value is
portfolio's live layer.

## 6. A perpetual at fair value, through a flip and its close (`fair_value.json`)

`perp_valuation: fair_value` with two `valuations`, on a `notional` venue. 10,000
USDC comes in at 0.90.

| Date | Event | USDC/EUR | Settled lines | Fair value | Carried after |
|---|---|---|---|---|---|
| 10 Dec 2025 | Long 2 BTC at 60,000, fee 60 USDC | 0.90 | −54 | | 0 |
| 20 Dec 2025 | Funding paid, 40 USDC | 0.90 | −36 | | 0 |
| 31 Dec 2025 | Mark 65,000 | 0.92 | | +9,200 | 9,200 |
| 15 Mar 2026 | Sell 1 at 63,000 | 0.91 | +2,730 | −4,600 | 4,600 |
| 1 Jun 2026 | Funding received, 100 USDC | 0.90 | +90 | | 4,600 |
| 10 Sep 2026 | Sell 3 at 58,000: closes 1, opens a short of 2 | 0.90 | −1,800 | −4,600 | 0 |
| 31 Dec 2026 | Mark 59,000 | 0.93 | | −1,860 | −1,860 |
| 10 Feb 2027 | Buy 2 at 57,000: closed | 0.94 | +1,880 | +1,860 | 0 |

| Year | Settled only | Fair value lines | Books at fair value |
|---|---|---|---|
| 2025 | −90 | +9,200 | 9,110 |
| 2026 | +1,020 | −11,060 | −10,040 |
| 2027 | +1,880 | +1,860 | 3,740 |
| Total | 2,810 | 0 | 2,810 |

If the mark of 31 December 2026 were missing, the short would stay at 0, 2026
would read −8,180, and `unvalued_position` would name it and leave the run
incomplete.

## 7. A coin written down, and half of it sold (`lower_of_cost_and_market.json`)

`spot_valuation: lower_of_cost_and_market` with three `holding_valuations`: 10 ETH
bought for 1,000 EUR in March, 5 sold for 350 in November.

| Date | Event | Realized | Write-down line | Written down after |
|---|---|---|---|---|
| 31 Oct 2026 | At 80 | | −200 | 200 |
| 15 Nov 2026 | Sell 5 at 70 | −150 | +100 | 100 |
| 30 Nov 2026 | At 65 | | −75 | 175 |
| 31 Dec 2026 | At 80 | | +75 | 100 |

The 5 ETH left still cost 500 and are worth 400. The year shows −150 realized and
−100 written down: −250, which is 350 received and 400 left for the 1,000 paid.

## The worked examples of the guide and positions

Every worked example of the [guide](guide.md) and [positions](positions.md) is an engine fixture in `pkg/tests/fixtures/policy05/`,
run by `pkg/tests/test_policy05_examples.py`. One file per example holds the
ledger and one or more cases; a case may override policy fields, lists the rules
it checks, and states the figures of the page, rounded as shown there:

| Key | Compared with |
|---|---|
| `complete` | `Result.complete` |
| `realized`, `flows`, `moves`, `liabilities`, `lots`, `positions`, `valued`, `valued_holdings` | the result's rows, in order, on the keys each expected row names |
| `holdings` | open lots summed per `(compartment, asset)` |
| `balances` | rows that must be among `Result.balances` |
| `totals` | realized P&L, income and expenses summed from the rounded rows |
| `journal` | every journal line of each event it mentions, in any order |
| `open_rows` | rows that must be among `Result.open_rows`, on the keys each names |

A case with `as_of` books only the events and valuations up to that instant, as a revision's
cut-off, so its `open_rows` are what is held at cost then.

A case the engine cannot reproduce yet carries `xfail` naming its gap; the mark is
strict, so the test fails once the gap is closed until the mark is removed. A
change to an example on its page and a change to its fixture go together.
