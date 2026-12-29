"""Coins at the lower of cost and market: worked examples, prices that are missing, and the invariants after every event of random histories."""

import random
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from typing_extensions import Any
import pytest
from litmus.accounting import FixedPricing, codec, run, validate
from litmus.accounting.cli import main
from litmus.accounting.engine import calculation
from litmus.accounting.engine.write_downs import below_cost
from litmus.accounting.model import (
  CostMethod,
  Event,
  HoldingPrice,
  HoldingValuation,
  Leg,
  Link,
  LotScope,
  NotionalScope,
  Policy,
  PriceRecord,
  Result,
  Rollover,
  RolloverInput,
  RolloverOutput,
)
from litmus.accounting.pricing import TablePricing
from tests.conftest import METHODS, SCOPES, policy

EXAMPLE = Path(__file__).resolve().parents[2] / 'examples/lower_of_cost_and_market.json'


def lower(
  method: CostMethod = 'fifo',
  scope: LotScope = 'global',
  *,
  minor_unit: int | None = None,
  **extra: Any,
) -> Policy:
  """A policy that writes coins down to market."""
  return policy(
    method,
    scope,
    spot_valuation='lower_of_cost_and_market',
    minor_unit=minor_unit,
    **extra,
  )


def on(date: str, hour: int = 12) -> datetime:
  """A UTC instant of a day."""
  return datetime.fromisoformat(date).replace(hour=hour, tzinfo=timezone.utc)


def swap(id: str, date: str, asset: str, quantity: str, euros: str, comp: str = 'A'):
  """A trade of a coin against euros."""
  return Event(
    id,
    on(date),
    (Leg(asset, D(quantity), comp, 'trade'), Leg('EUR', D(euros), comp, 'trade')),
  )


def close(date: str, **prices: str) -> HoldingValuation:
  """A valuation at the end of a day."""
  return HoldingValuation(
    date,
    on(date, 23),
    tuple(HoldingPrice(a, D(p), 'market') for a, p in prices.items()),
  )


def books(
  events: list[Event],
  valuations: list[HoldingValuation],
  chosen: Policy | None = None,
  links: tuple[Link, ...] = (),
  prices: dict[tuple[str, str], str] | None = None,
) -> Result:
  """The books of a ledger whose coins are measured, checked to balance."""
  result = run(
    events,
    links=links,
    policy=chosen or lower(),
    pricing=FixedPricing(prices or {}),
    holding_valuations=valuations,
  )
  assert not [
    x
    for x in result.exceptions
    if x.code in ('cost_identity', 'unbalanced', 'unbooked')
  ], result.exceptions
  return result


def line(result: Result, *, month: str = '', asset: str = '') -> D:
  """The write-down line: income less expenses, of the months that start so."""
  return sum(
    (
      f.value if f.kind == 'income' else -f.value
      for f in result.flows
      if f.label == 'write_down'
      and f.time.isoformat().startswith(month)
      and asset in ('', f.asset)
    ),
    D(0),
  )


def realized(result: Result, month: str = '') -> D:
  """Realized P&L of the months that start so."""
  return sum(
    (r.pnl for r in result.realized if r.time.isoformat().startswith(month)), D(0)
  )


def written_down(result: Result) -> dict[str, D]:
  """How far each coin is written down at the end."""
  return {row.asset: -row.cost for row in result.open_rows if row.kind == 'write_down'}


def codes(result: Result) -> list[str]:
  """Exception codes."""
  return [x.code for x in result.exceptions]


def test_a_fall_and_a_recovery_above_cost():
  """The write-down follows the price down and back, never above cost; the first one is what was lost before the setting began."""
  result = books(
    [swap('buy', '2025-11-10', 'X', '10', '-1000')],
    [
      close('2026-01-01', X='90'),
      close('2026-01-31', X='80'),
      close('2026-02-28', X='95'),
      close('2026-03-31', X='110'),
    ],
  )
  assert [(row.written_down, row.change) for row in result.valued_holdings] == [
    (100, -100),
    (200, -100),
    (50, 150),
    (0, 50),
  ]
  assert line(result, month='2026-01') == -200 and line(result) == 0
  assert written_down(result) == {} and result.complete
  (lot,) = result.lots
  assert lot.cost == 1000


def test_a_fall_sold_in_two_years():
  """Each sale gives back what belonged to the units sold: 2026 is what was lost in it, 2027 only what was gained since."""
  events = [
    swap('buy', '2026-03-10', 'X', '10', '-1000'),
    swap('half', '2026-11-15', 'X', '-5', '350'),
    swap('rest', '2027-01-10', 'X', '-5', '310'),
  ]
  measured = [
    close('2026-10-31', X='80'),
    close('2026-11-30', X='65'),
    close('2026-12-31', X='60'),
  ]
  result = books(events, measured)
  assert line(result, month='2026-10') == -200
  assert realized(result, '2026-11') == -150
  assert line(result, month='2026-11') == 100 - 75
  assert line(result, month='2026-12') == -25
  assert realized(result, '2026') + line(result, month='2026') == -350
  assert realized(result, '2027') + line(result, month='2027') == 10
  assert realized(result) == -340 and line(result) == 0
  assert written_down(result) == {}


@pytest.mark.parametrize(
  ('method', 'scope', 'gains', 'sale', 'end'),
  [
    ('fifo', 'global', -250, 200, -100),
    ('hifo', 'global', -250, 200, -100),
    ('lifo', 'global', 150, -100, -200),
    ('average', 'global', -50, 100, -200),
    ('fifo', 'compartment', 150, -100, -200),
  ],
)
def test_two_accounts_and_two_coins(
  method: CostMethod, scope: LotScope, gains: int, sale: int, end: int
):
  """May is the same under every method; a coin that is up offsets nothing; a sale of the cheap lot shows the loss of the one left."""
  events = [
    swap('dear', '2026-04-01', 'X', '10', '-1000', 'A'),
    swap('cheap', '2026-04-02', 'X', '10', '-600', 'B'),
    swap('other', '2026-04-03', 'Y', '1', '-500', 'A'),
    swap('sale', '2026-05-10', 'X', '-10', '750', 'B'),
  ]
  result = books(
    events,
    [close('2026-04-30', X='70', Y='900'), close('2026-05-31', X='50', Y='900')],
    lower(method, scope),
  )
  assert (
    line(result, month='2026-04') == line(result, month='2026-04', asset='X') == -200
  )
  assert line(result, asset='Y') == 0
  assert realized(result) == gains
  (given_back,) = [f for f in result.flows if f.event == 'sale']
  assert (
    given_back.value if given_back.kind == 'income' else -given_back.value
  ) == sale
  (at_end,) = [f for f in result.flows if f.event == '2026-05-31']
  assert at_end.compartment is None and at_end.quantity == 0
  assert -at_end.value == end
  assert realized(result) + line(result, month='2026-05') == -150


@pytest.mark.parametrize(
  ('sold', 'owed', 'price', 'expected'),
  [(0, 10, '60', 0), (0, 4, '60', 240), (10, 10, '140', 400), (10, 10, '60', 0)],
)
def test_a_coin_that_is_also_owed(sold: int, owed: int, price: str, expected: int):
  """What is held and what is owed of a coin are one figure; a coin borrowed and sold loses when it rises."""
  events = [
    Event('borrow', on('2026-01-02'), (Leg('X', D(owed), 'A', 'borrow'),)),
  ]
  if owed < 10:
    events.append(
      swap('buy', '2026-01-03', 'X', str(10 - owed), str(-100 * (10 - owed)))
    )
  if sold:
    events.append(swap('sell', '2026-01-04', 'X', str(-sold), str(100 * sold)))
  result = books(events, [close('2026-01-31', X=price)], prices={('X', 'EUR'): '100'})
  assert written_down(result) == ({'X': D(expected)} if expected else {})


def test_repaying_a_debt_gives_back_its_shortfall():
  """The realized loss of a repayment is not counted beside the write-down it replaces."""
  events = [
    Event('borrow', on('2026-01-02'), (Leg('X', D(10), 'A', 'borrow'),)),
    swap('sell', '2026-01-04', 'X', '-10', '1000'),
    swap('buy', '2026-02-10', 'X', '5', '-700'),
    Event('repay', on('2026-02-10', 13), (Leg('X', D(-5), 'A', 'repay'),)),
  ]
  prices = TablePricing(
    [
      PriceRecord('X', 'EUR', on(day, 0), 'market', D(p))
      for day, p in (('2026-01-02', '100'), ('2026-02-10', '140'))
    ]
  )
  result = run(
    events,
    policy=lower(),
    pricing=prices,
    holding_valuations=[close('2026-01-31', X='140')],
  )
  assert result.complete, result.exceptions
  assert line(result, month='2026-01') == -400
  assert realized(result) == -200 and line(result, month='2026-02') == 200


def test_a_transfer_between_accounts_gives_back_nothing():
  """Lots moved keep what they lost, under lots per account and in a pool."""
  events = [
    swap('buy', '2026-01-02', 'X', '10', '-1000'),
    Event('out', on('2026-02-02'), (Leg('X', D(-4), 'A', 'transfer'),)),
    Event('in', on('2026-02-02', 13), (Leg('X', D(4), 'B', 'transfer'),)),
    swap('sale', '2026-02-20', 'X', '-4', '320', 'B'),
  ]
  for method in METHODS:
    for scope in SCOPES:
      result = books(
        events,
        [close('2026-01-31', X='80')],
        lower(method, scope),
        (Link('out', 'in'),),
      )
      assert [(f.event, f.value) for f in result.flows] == [
        ('2026-01-31', 200),
        ('sale', 80),
      ]


def test_a_rollover_takes_the_shortfall_along():
  """Units exchanged at carried cost are still worth less than it: the coin given is released and the coin received written down."""
  operation = Rollover(
    (RolloverInput(0),), (RolloverOutput(1, D('0.25')), RolloverOutput(2, D('0.75')))
  )
  events = [
    swap('gift', '2026-01-02', 'X', '5', '-0.0000001'),
    swap('buy', '2026-01-03', 'X', '5', '-1000'),
    Event(
      'roll',
      on('2026-02-02'),
      (
        Leg('X', D(-10), 'A', 'rollover'),
        Leg('Y', D(1), 'A', 'rollover'),
        Leg('Z', D(1), 'A', 'rollover'),
      ),
      rollover=operation,
    ),
  ]
  result = books(events, [close('2026-01-31', X='80')])
  assert written_down(result) == {
    'Y': D('50.000000025'),
    'Z': D('150.000000075'),
  }


def test_a_rollover_of_units_that_cost_nothing_keeps_their_gain():
  """A lot at no cost gives no units of its own to the output, and what it is worth still counts against the others' loss."""
  events = [
    Event(
      'gift',
      on('2026-01-02'),
      (Leg('X', D(5), 'A', 'transfer', basis='carried', cost=D(0)),),
    ),
    swap('buy', '2026-01-03', 'X', '5', '-1000'),
    Event(
      'roll',
      on('2026-02-02'),
      (Leg('X', D(-10), 'A', 'rollover'), Leg('Y', D(10), 'A', 'rollover')),
      rollover=Rollover((RolloverInput(0),), (RolloverOutput(1),)),
    ),
  ]
  result = books(events, [close('2026-01-31', X='80')])
  assert written_down(result) == {'Y': 200}


def opaque_events(redeemed: str) -> tuple[list[Event], tuple[Link, ...]]:
  """A coin bought at 100 moved into an opaque compartment, and euros that come back."""
  return (
    [
      swap('buy', '2026-01-02', 'X', '1', '-100'),
      Event('out', on('2026-02-02'), (Leg('X', D(-1), 'A', 'transfer'),)),
      Event('in', on('2026-02-02'), (Leg('X', D(1), 'bot', 'transfer'),)),
      Event(
        'back', on('2026-02-10'), (Leg('EUR', D(f'-{redeemed}'), 'bot', 'transfer'),)
      ),
      Event('received', on('2026-02-10'), (Leg('EUR', D(redeemed), 'A', 'transfer'),)),
      Event(
        'over',
        on('2026-02-20'),
        (
          Leg('X', D(-1), 'bot', 'contents'),
          Leg('EUR', D(redeemed), 'bot', 'contents'),
        ),
      ),
    ],
    (Link('out', 'in'), Link('back', 'received')),
  )


@pytest.mark.parametrize('scope', SCOPES)
def test_a_position_by_value_keeps_the_shortfall_its_coins_brought(scope: LotScope):
  """The position stands at the old cost, so it stays written down, by no more than the cost it has left, until it is over."""
  events, links = opaque_events('60')
  chosen = lower(scope=scope, opaque_compartments=('bot',))
  measured = [close('2026-01-31', X='60')]
  redeemed = books(events[:-1], measured, chosen, links)
  assert written_down(redeemed) == {'position:opaque:bot': 40}
  over = books(events, measured, chosen, links)
  assert written_down(over) == {}
  assert [(f.label, f.kind, f.value) for f in over.flows if f.event == 'over'] == [
    ('performance', 'expense', 40),
    ('write_down', 'income', 40),
  ]
  assert line(over) == 0


def test_a_missing_price_is_reported_once_and_changes_nothing():
  """The coin keeps its write-down, less what a sale gives back, and the change falls in the month it has a price again."""
  events = [
    swap('buy', '2026-01-02', 'X', '10', '-1000'),
    swap('sale', '2026-03-10', 'X', '-5', '400'),
  ]
  measured = [
    close('2026-01-31', X='80'),
    close('2026-02-28'),
    close('2026-03-31', Y='1'),
    close('2026-04-30', X='70'),
    close('2026-05-31'),
  ]
  result = books(events, measured)
  assert codes(result) == ['unvalued_holding'] * 2 and not result.complete
  assert [x.event for x in result.exceptions] == ['2026-02-28', '2026-05-31']
  assert result.exceptions[0].detail == {'asset': 'X'}
  assert [
    (r.before, r.change, r.written_down, r.price, r.unmeasured_since)
    for r in result.valued_holdings
  ] == [
    (0, -200, 200, 80, None),
    (200, 0, 200, None, on('2026-02-28', 23)),
    (100, 0, 100, None, on('2026-02-28', 23)),
    (100, -50, 150, 70, None),
    (150, 0, 150, None, on('2026-05-31', 23)),
  ]


def test_a_worthless_coin_is_a_price_of_zero():
  """All its cost is written down; a price of zero is a statement, never a missing price."""
  result = books(
    [swap('buy', '2026-01-02', 'X', '10', '-1000')], [close('2026-01-31', X='0')]
  )
  assert written_down(result) == {'X': 1000} and result.complete


def test_a_coin_that_can_lose_nothing_needs_no_price():
  """Units that cost nothing, or less than a cent, and records that are missing are not reported here."""
  events = [
    Event(
      'gift',
      on('2026-01-02'),
      (Leg('X', D(5), 'A', 'transfer', basis='carried', cost=D(0)),),
    ),
    swap('dust', '2026-01-02', 'Y', '1', '-0.001'),
    swap('short', '2026-01-03', 'Z', '-1', '100'),
  ]
  result = books(events, [close('2026-01-31', Z='50')], lower(minor_unit=2))
  assert codes(result) == ['negative_position']
  assert result.valued_holdings == () and line(result) == 0


def test_balances_that_are_not_coins_are_not_measured():
  """Sizes, notional balances and the reporting currency are left out."""
  events = [
    swap('perp', '2026-01-02', 'BTC-PERP', '1', '-100'),
    swap('notional', '2026-01-02', 'N', '1', '-100', 'M'),
  ]
  result = books(
    events,
    [close('2026-01-31')],
    lower(notional_scopes=(NotionalScope('M', 'N'),)),
  )
  assert result.exceptions == () and result.valued_holdings == ()


def test_a_coin_moved_into_a_notional_balance_is_no_longer_measured():
  """What it had lost stays until the next valuation, which compares only what is held as a coin."""
  events = [
    swap('buy', '2026-01-02', 'X', '10', '-1000'),
    Event('out', on('2026-02-02'), (Leg('X', D(-10), 'A', 'transfer'),)),
    Event('in', on('2026-02-02', 13), (Leg('X', D(10), 'M', 'transfer'),)),
  ]
  measured = [close('2026-01-31', X='80'), close('2026-02-28', X='70')]
  chosen = lower(notional_scopes=(NotionalScope('M', 'X'),))
  moved = books(events, measured[:1], chosen, (Link('out', 'in'),))
  assert written_down(moved) == {'X': 200}
  after = books(events, measured, chosen, (Link('out', 'in'),))
  assert written_down(after) == {} and line(after) == 0


@pytest.mark.parametrize('method', METHODS)
def test_units_too_few_to_count_leave_with_the_rest(method: CostMethod):
  """A sale that leaves a crumb of a holding gives back all of its write-down."""
  events = [
    swap('buy', '2026-01-02', 'X', '3', '-300'),
    swap('more', '2026-01-03', 'X', '1e-20', '-1'),
    swap('sale', '2026-02-02', 'X', '-3', '200'),
  ]
  result = books(events, [close('2026-01-31', X='80')], lower(method))
  assert codes(result) == ['quantity_residue']
  assert written_down(result) == {} and line(result) == 0


def test_small_changes_wait_for_a_cent():
  """An event that changes a write-down by less than a cent books nothing until the changes add up, or nothing is left."""
  events = [swap('buy', '2026-01-02', 'X', '100', '-10')]
  events += [swap(f's{i}', '2026-02-02', 'X', '-10', '0.6') for i in range(9)]
  result = books(events, [close('2026-01-31', X='0.0996')], lower(minor_unit=2))
  assert [f.event for f in result.flows] == ['2026-01-31', 's2', 's5', 's8']
  over = books(
    [*events, swap('last', '2026-02-03', 'X', '-10', '0.6')],
    [close('2026-01-31', X='0.0996')],
    lower(minor_unit=2),
  )
  assert over.flows[-1].event == 'last' and written_down(over) == {}
  assert line(over) == 0


def test_the_lines_add_up_to_the_write_down_to_the_cent():
  """Income, expense and the balance never drift a cent apart by rounding, and no event leaves a residue."""
  result = books(
    [swap('buy', '2026-01-02', 'X', '1', '-10')],
    [
      close('2026-01-31', X='8.996'),
      close('2026-02-28', X='9.332'),
      close('2026-03-31', X='8.328'),
    ],
    lower(minor_unit=2),
  )
  assert [(f.kind, f.value) for f in result.flows] == [
    ('expense', D('1.00')),
    ('income', D('0.33')),
    ('expense', D('1.00')),
  ]
  assert written_down(result) == {'X': D('1.67')}
  assert not [row for row in result.journal if row.account == 'rounding']


@pytest.mark.parametrize(
  ('bad', 'code'),
  [
    (close('buy'.replace('buy', '2026-01-31'), X='1'), 'duplicate_id'),
    (HoldingValuation('buy', on('2026-02-01')), 'duplicate_id'),
    (HoldingValuation('v', datetime(2026, 1, 2)), 'invalid_event'),
    (close('2026-02-01', X='-1'), 'invalid_event'),
    (
      HoldingValuation(
        'v',
        on('2026-02-01'),
        (HoldingPrice('X', D(1), 'a'), HoldingPrice('X', D(2), 'b')),
      ),
      'invalid_event',
    ),
    (
      HoldingValuation(
        'v', on('2026-02-01'), (HoldingPrice('X', D(1), 'a', datetime(2026, 1, 1)),)
      ),
      'invalid_event',
    ),
  ],
)
def test_an_invalid_valuation_is_reported_and_skipped(bad: HoldingValuation, code: str):
  """It is not applied at all, and `validate` finds the same."""
  events = [swap('buy', '2026-01-02', 'X', '10', '-1000')]
  measured = [close('2026-01-31', X='80'), bad]
  result = books(events, measured)
  assert codes(result) == [code] and not result.complete
  assert written_down(result) == {'X': 200}
  found = validate(events, holding_valuations=measured, policy=lower())
  assert [x.code for x in found] == [code]


def test_valuations_need_the_policy():
  """At cost a holding valuation is refused and reported."""
  result = books(
    [swap('buy', '2026-01-02', 'X', '10', '-1000')],
    [close('2026-01-31', X='80')],
    policy(),
  )
  assert codes(result) == ['invalid_event'] and result.flows == ()


def test_example_and_cli_summary(capsys: pytest.CaptureFixture[str]):
  """The example in the repository runs, states its figures and round-trips."""
  assert main(['run', str(EXAMPLE)]) == 0
  assert (
    'coins valued: 3   written down below cost: 100.00 EUR' in capsys.readouterr().out
  )
  ledger = codec.parse_ledger(EXAMPLE.read_text())
  assert ledger.policy is not None
  result = run(
    ledger.events,
    policy=ledger.policy,
    pricing=TablePricing(ledger.prices),
    holding_valuations=ledger.holding_valuations,
  )
  assert codec.parse_result(codec.dump_result(result)) == result
  assert result.complete


@pytest.mark.parametrize('minor_unit', [None, 2])
@pytest.mark.parametrize('price', ['120', '200', '0', None])
def test_a_coin_sold_beyond_its_records_is_not_measured(
  price: str | None, minor_unit: int | None
):
  """Held below zero, records are missing: no price shows a loss, whatever it is, and `below_cost` tells a caller the same."""
  result = books(
    [
      swap('buy', '2026-01-05', 'X', '10', '-1000'),
      swap('sell', '2026-01-10', 'X', '-15', '1500'),
    ],
    [close('2026-01-31', **({} if price is None else {'X': price}))],
    lower(minor_unit=minor_unit),
  )
  assert written_down(result) == {} and result.valued_holdings == ()
  [row] = [r for r in result.open_rows if r.asset == 'X']
  assert row.quantity == -5
  assert (
    below_cost(
      held=row.quantity,
      owed=D(0),
      cost=row.cost,
      price=None if price is None else D(price),
      minor_unit=minor_unit,
    )
    == 0
  )


@pytest.mark.parametrize(
  ('held', 'owed', 'cost', 'price', 'expected'),
  [
    ('10', '0', '1000', '60', '400'),
    ('10', '0', '1000', '140', '0'),
    ('10', '4', '600', '60', '240'),
    ('0', '10', '-1000', '140', '400'),
    ('10', '0', '1000', '0', '1000'),
    ('10', '0', '1000', None, None),
    ('10', '0', '0.001', None, '0'),
    ('10', '0', '0', None, '0'),
    ('0', '10', '-1000', None, None),
    ('-1', '0', '-100', '200', '0'),
  ],
)
def test_the_rule_on_its_own(
  held: str, owed: str, cost: str, price: str | None, expected: str | None
):
  """A fall, a rise, a debt either way, a worthless coin; without a price nothing is known, unless no price could show a loss."""
  found = below_cost(
    held=D(held),
    owed=D(owed),
    cost=D(cost),
    price=None if price is None else D(price),
    minor_unit=2,
  )
  assert found == (None if expected is None else D(expected))


# Random histories -------------------------------------------------------------

COINS = ('X', 'Y')
START = datetime(2026, 1, 1, tzinfo=timezone.utc)


def history(
  seed: int,
) -> tuple[list[Event], tuple[Link, ...], list[HoldingValuation], TablePricing]:
  """Eight random months over three accounts and a bot: trades, loans, transfers, rollovers, thefts, fees, and coins in and out of the bot."""
  rng = random.Random(seed)
  events: list[Event] = []
  links: list[Link] = []
  records: list[PriceRecord] = []
  level = {'X': D(100), 'Y': D(3), 'Z': D(50)}
  held: dict[tuple[str, str], D] = {}
  owed: dict[str, D] = {}
  inside: dict[str, D] = {}
  measured: list[HoldingValuation] = []

  def add(id: str, time: datetime, *legs: Leg, rollover: Rollover | None = None):
    """Record an event and what it moves."""
    events.append(Event(id, time, legs, rollover=rollover))
    for each in legs:
      if each.compartment != 'bot' and each.asset != 'EUR':
        key = (each.compartment, each.asset)
        held[key] = held.get(key, D(0)) + each.quantity
      if each.compartment == 'bot':
        inside[each.asset] = inside.get(each.asset, D(0)) + each.quantity

  for day in range(1, 240):
    noon = START + timedelta(days=day, hours=12)
    for asset in level:
      change = D(rng.randint(-120, 118)) / 1000
      level[asset] = max(D('0.01'), level[asset] * (1 + change)).quantize(D('1e-6'))
      records.append(
        PriceRecord(asset, 'EUR', noon - timedelta(hours=12), 'market', level[asset])
      )
    if day % 30 == 0:
      prices = tuple(
        HoldingPrice(asset, price, 'market')
        for asset, price in level.items()
        if rng.random() < 0.9
      )
      measured.append(HoldingValuation(f'm{day}', noon + timedelta(hours=11), prices))
    if rng.random() < 0.45:
      continue
    asset = rng.choice(COINS)
    comp = rng.choice(['A', 'B', 'C'])
    price = level[asset]
    have = held.get((comp, asset), D(0))
    size = (D(rng.randint(1, 10**6)) / 7 / 10**4).quantize(D('1e-9'))
    part = have if rng.random() < 0.3 else (have * rng.randint(1, 99) / 100)
    part = part.quantize(D('1e-9')) if part != have else have
    action = rng.random()
    id = f'e{day}'
    if action < 0.3 or have <= 0 or part <= 0:
      add(
        id,
        noon,
        Leg(asset, size, comp, 'trade'),
        Leg('EUR', -(size * price).quantize(D('0.01')) - D('0.01'), comp, 'trade'),
      )
    elif action < 0.5:
      other = 'Y' if asset == 'X' else 'X'
      add(
        id,
        noon,
        Leg(asset, -part, comp, 'trade'),
        Leg(
          other, (part * price / level[other]).quantize(D('1e-9')) + 1, comp, 'trade'
        ),
      )
    elif action < 0.6:
      add(id, noon, Leg(asset, size, comp, 'borrow', liability='bank'))
      owed[asset] = owed.get(asset, D(0)) + size
    elif action < 0.68 and owed.get(asset):
      paid = min(owed[asset], part)
      owed[asset] -= paid
      add(id, noon, Leg(asset, -paid, comp, 'repay', liability='bank'))
    elif action < 0.78:
      to = rng.choice([c for c in 'ABC' if c != comp])
      add(id, noon, Leg(asset, -part, comp, 'transfer'))
      add(f'{id}-in', noon, Leg(asset, part, to, 'transfer'))
      links.append(Link(id, f'{id}-in'))
    elif action < 0.84:
      add(
        id,
        noon,
        Leg(asset, -part, comp, 'rollover'),
        Leg('Z', size, comp, 'rollover'),
        Leg(asset, (size / 3).quantize(D('1e-9')), comp, 'rollover'),
        rollover=Rollover(
          (RolloverInput(0),),
          (RolloverOutput(1, D('0.3')), RolloverOutput(2, D('0.7'))),
        ),
      )
    elif action < 0.9:
      add(id, noon, Leg(asset, -part, comp, 'transfer'))
      add(f'{id}-in', noon, Leg(asset, part, 'bot', 'transfer'))
      links.append(Link(id, f'{id}-in'))
    elif action < 0.93 and inside.get(asset, D(0)) > 0:
      back = (
        inside[asset] if rng.random() < 0.5 else (inside[asset] / 4).quantize(D('1e-9'))
      )
      add(id, noon, Leg(asset, -back, 'bot', 'transfer'))
      add(f'{id}-in', noon, Leg(asset, back, comp, 'transfer'))
      links.append(Link(id, f'{id}-in'))
    elif action < 0.95 and any(inside.values()):
      add(id, noon, *(Leg(a, -q, 'bot', 'contents') for a, q in inside.items() if q))
    elif action < 0.98:
      add(id, noon, Leg(asset, -part, comp, 'expense', fee=True, label='gas'))
    else:
      add(id, noon, Leg(asset, -part, comp, 'transfer', basis='loss'))
  return events, tuple(links), measured, TablePricing(records)


class Watched(calculation.Engine):
  """An engine that checks its write-downs after every event and valuation."""

  seen: int = 0

  def __init__(self, *args: object, **kwargs: object):
    super().__init__(*args, **kwargs)  # type: ignore[arg-type]
    self.last: dict[str, D] = {}
    """Each coin's price at the last valuation that measured it."""
    self.measured: dict[str, D] = {}
    """Per lot, the price it was measured at."""
    self.mixed: set[str] = set()
    """Coins that gained units since, or a lot whose units were not all measured."""

  def value(self, valuation):  # type: ignore[no-untyped-def]
    """Check that a coin measured is written down by exactly its loss to market."""
    super().value(valuation)
    assert isinstance(valuation, HoldingValuation)
    for asset in {'X', 'Y', 'Z'} - {price.asset for price in valuation.prices}:
      cost, quantity = self.stands(asset)
      if quantity is None or (cost < self.smallest or cost <= 0) and quantity >= 0:
        # No price could show a loss, so nothing is remembered.
        self.last.pop(asset, None)
        for key in self.keys(asset):
          for lot in self.book.lots.get(key, []):
            self.measured.pop(lot.id, None)
    for price in valuation.prices:
      asset = price.asset
      cost, quantity = self.stands(asset)
      if quantity is None:
        continue
      loss = max(D(0), cost - quantity * price.price)
      debts = [d for d in self.liabilities.values() if d.asset == asset]
      owed = sum((d.quantity for d in debts if d.quantity > 0), D(0))
      told = below_cost(
        held=quantity + owed, owed=owed, cost=cost, price=price.price, minor_unit=None
      )
      assert told is not None and abs(told - loss) < D('1e-12')
      assert abs(self.written_down.get(asset, D(0)) - loss) < D('1e-12')
      self.last[asset] = price.price
      self.mixed.discard(asset)
      for key in self.keys(asset):
        self.measured.update(
          (lot.id, price.price) for lot in self.book.lots.get(key, [])
        )
    self.verify()

  def stands(self, asset: str) -> tuple[D, D | None]:
    """Net cost and quantity of a coin; no quantity when none is held or owed, or the lots are short."""
    keys = self.keys(asset)
    held = sum((self.book.totals[key] for key in keys), D(0))
    cost = sum((self.book.costs[key] for key in keys), D(0))
    debts = [
      d for d in self.liabilities.values() if d.asset == asset and d.quantity > 0
    ]
    if held < 0 or (not held and not debts):
      return D(0), None
    return (
      cost - sum((d.cost for d in debts), D(0)),
      held - sum((d.quantity for d in debts), D(0)),
    )

  def rebook(self, event: Event):
    """Check after every event, before the next one."""
    for each in event.legs:
      if each.quantity > 0 and each.tag != 'transfer':
        self.mixed.add(each.asset)
      if each.tag == 'transfer' and each.compartment == 'bot':
        self.mixed.add(each.asset)
    super().rebook(event)
    self.verify()

  def verify(self):
    """The invariants, from the lots and debts themselves; an event waits for a minor unit."""
    Watched.seen += 1
    tally = self.book.tally
    for asset in ('X', 'Y', 'Z'):
      lots = [
        lot for key in tally.keys.get(asset, ()) for lot in self.book.lots.get(key, [])
      ]
      debts = [d for d in self.liabilities.values() if d.asset == asset]
      total = sum((part.shortfall for part in (*lots, *debts)), D(0))
      close_to = max(self.smallest, D('1e-12'))
      assert abs(tally.shortfalls.get(asset, D(0)) - total) < close_to
      booked = self.written_down.get(asset, D(0))
      cost, quantity = self.stands(asset)
      if quantity is None:
        assert booked == 0, asset
        continue
      assert abs(booked - max(D(0), total)) < close_to
      if not debts:
        assert 0 <= booked <= max(D(0), cost) + close_to
      if asset in self.last and asset not in self.mixed:
        loss = max(D(0), cost - quantity * self.last[asset])
        assert abs(booked - loss) < close_to, (asset, booked, loss)
      if self.policy.cost_method != 'average':
        for lot in lots:
          price = self.measured.get(lot.id)
          if price is not None:
            assert abs(lot.shortfall - (lot.cost - lot.quantity * price)) < close_to
    for asset, amount in self.written_down.items():
      if asset.startswith('position:'):
        cost = sum((self.book.costs[key] for key in tally.keys[asset]), D(0))
        assert 0 < amount <= cost + D('1e-12')
    flows = sum(
      (
        f.value if f.kind == 'income' else -f.value
        for f in self.flows
        if f.label == 'write_down'
      ),
      D(0),
    )
    assert abs(flows + self.reduced) < D('1e-12')
    assert abs(self.reduced - sum(self.written_down.values(), D(0))) < D('1e-12')
    assert flows <= D('1e-12'), 'the line is never a gain in total'


@pytest.mark.parametrize('method', METHODS)
@pytest.mark.parametrize('scope', SCOPES)
@pytest.mark.parametrize('block', range(3))
def test_random_histories(
  monkeypatch: pytest.MonkeyPatch, method: CostMethod, scope: LotScope, block: int
):
  """
  After every event a coin is written down by what its open lots and debts lost,
  never more than its cost, and by its whole loss to market when measured; the
  months add up; and every other row is the one of the books at cost.
  """
  monkeypatch.setattr(calculation, 'Engine', Watched)
  Watched.seen = 0
  for seed in range(block * 12, block * 12 + 12):
    events, links, measured, pricing = history(seed)
    chosen = lower(method, scope, opaque_compartments=('bot',))
    result = run(
      events, links=links, policy=chosen, pricing=pricing, holding_valuations=measured
    )
    assert set(codes(result)) <= {'unvalued_holding'}, (seed, result.exceptions)
    assert result.valued_holdings
    cost = run(
      events,
      links=links,
      policy=replace(chosen, spot_valuation='cost'),
      pricing=pricing,
    )
    assert abs(line(result) + sum(written_down(result).values(), D(0))) < D('1e-12')
    assert [f for f in result.flows if f.label != 'write_down'] == list(cost.flows)
    assert [r for r in result.open_rows if r.kind != 'write_down'] == list(
      cost.open_rows
    )
    assert [
      l for l in result.journal if l.account != 'write_down' and l.label != 'write_down'
    ] == list(cost.journal)
    for name in (
      'lots',
      'liabilities',
      'realized',
      'moves',
      'balances',
      'prices',
      'rollovers',
    ):
      assert getattr(result, name) == getattr(cost, name), name
    rounded = run(
      events,
      links=links,
      policy=replace(chosen, minor_unit=2),
      pricing=pricing,
      holding_valuations=measured,
    )
    assert not {'cost_identity', 'unbalanced'} & set(codes(rounded))
    for row in rounded.valued_holdings:
      assert row.before - row.change == row.written_down >= 0
    left = written_down(rounded)
    for asset in {f.asset for f in rounded.flows if f.label == 'write_down'}:
      assert line(rounded, asset=asset) + left.get(asset, D(0)) == 0, (seed, asset)
  assert Watched.seen > 1000


@pytest.mark.parametrize('method', METHODS)
@pytest.mark.parametrize('scope', SCOPES)
def test_events_before_the_first_valuation_book_the_same(
  method: CostMethod, scope: LotScope
):
  """Until the first instant given, the rows are those of the books at cost."""
  events, links, measured, pricing = history(99)
  first = measured[2]
  chosen = lower(method, scope, opaque_compartments=('bot',))
  result = run(
    events, links=links, policy=chosen, pricing=pricing, holding_valuations=measured[2:]
  )
  cost = run(
    events, links=links, policy=replace(chosen, spot_valuation='cost'), pricing=pricing
  )
  for name in ('flows', 'realized', 'journal'):
    before = [r for r in getattr(result, name) if r.time < first.time]
    assert before and before == [r for r in getattr(cost, name) if r.time < first.time]


def test_a_split_run_adds_up():
  """Books closed at any day and books of the whole add up: the line to that day plus what follows is the line of the whole."""
  events, links, measured, pricing = history(7)
  chosen = lower(opaque_compartments=('bot',), minor_unit=2)
  whole = run(
    events, links=links, policy=chosen, pricing=pricing, holding_valuations=measured
  )
  for day in (45, 77, 100, 151, 200):
    end = START + timedelta(days=day)
    first = run(
      [e for e in events if e.time <= end],
      links=[l for l in links if any(e.id == l.src and e.time <= end for e in events)],
      policy=chosen,
      pricing=pricing,
      holding_valuations=[m for m in measured if m.time <= end],
    )
    assert list(first.flows) == [f for f in whole.flows if f.time <= end]
    assert abs(line(first) + sum(written_down(first).values(), D(0))) <= D('0.05')
