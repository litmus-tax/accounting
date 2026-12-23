"""Open perpetual positions at fair value: valuations, releases, what cannot be valued, and the invariants on random histories."""

import random
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
import pytest
from litmus.accounting import FixedPricing, codec, run, validate
from litmus.accounting.cli import main
from litmus.accounting.model import (
  CostMethod,
  Event,
  Leg,
  Ledger,
  Mark,
  Policy,
  PriceRecord,
  Result,
  Valuation,
)
from litmus.accounting.pricing import TablePricing
from pydantic import TypeAdapter
from tests.conftest import METHODS, event, leg, policy, t

EXAMPLE = Path(__file__).resolve().parents[2] / 'examples/fair_value.json'
PRICES = FixedPricing({('USDC', 'EUR'): '0.9', ('USDT', 'EUR'): '0.9'})
PERP = 'BTC-PERP'


def fair(
  fc: str = 'EUR',
  *,
  perp_cost_method: CostMethod = 'average',
  minor_unit: int | None = None,
) -> Policy:
  """A policy that measures open positions at fair value."""
  return policy(
    fc=fc,
    perp_valuation='fair_value',
    perp_cost_method=perp_cost_method,
    minor_unit=minor_unit,
  )


def notional(size: str, price: str, comp: str = 'P', perp: str = PERP) -> list[Leg]:
  """A fill on a `notional` compartment."""
  return [
    Leg(perp, D(size), comp, 'position'),
    Leg('USDC', -D(size) * D(price), comp, 'notional'),
  ]


def venue(size: str, price: str, comp: str = 'V', perp: str = PERP) -> Leg:
  """A fill on a `pnl` compartment, whose results come as the venue's own legs."""
  return Leg(perp, D(size), comp, 'position', price=D(price), settles_in='USDC')


def valuation(
  day: int, *prices: tuple[str, str], hour: int = 23, settles_in: str = 'USDC'
) -> Valuation:
  """A valuation with one mark per `(instrument, price)`."""
  marks = tuple(
    Mark(perp, settles_in, D(price), D('0.9'), 'underlying') for perp, price in prices
  )
  return Valuation(f'valuation:{day}', t(day, hour), marks)


def fair_values(result: Result) -> list[tuple[str, D]]:
  """The `fair_value` flows: event and signed value."""
  return [
    (f.event, f.value if f.kind == 'income' else -f.value)
    for f in result.flows
    if f.label == 'fair_value'
  ]


def net(result: Result) -> D:
  """Realized P&L plus income minus expenses."""
  flows = sum((f.value if f.kind == 'income' else -f.value for f in result.flows), D(0))
  return sum((r.pnl for r in result.realized), D(0)) + flows


def carrying(result: Result) -> dict[tuple[str | None, str], D]:
  """Carrying amount of each open position."""
  return {
    (row.compartment, row.asset): row.carrying
    for row in result.open_rows
    if row.kind == 'position'
  }


def codes(result: Result) -> list[str]:
  """Exception codes, unmatched transfers left out."""
  return [x.code for x in result.exceptions if x.code != 'unmatched_transfer']


def test_worked_example():
  """The flip example: every fair value line, the result of each year, and nothing left once closed."""
  ledger = codec.parse_ledger(EXAMPLE.read_text())
  assert ledger.policy is not None
  pricing = TablePricing(ledger.prices)
  result = run(
    ledger.events, policy=ledger.policy, pricing=pricing, valuations=ledger.valuations
  )
  settled = run(
    ledger.events,
    policy=replace(ledger.policy, perp_valuation='settled'),
    pricing=pricing,
  )
  assert result.complete and codes(result) == []
  assert fair_values(result) == [
    ('valuation:2025-12-31', D('9200.00')),
    ('reduce', D('-4600.00')),
    ('flip', D('-4600.00')),
    ('valuation:2026-12-31', D('-1860.00')),
    ('close', D('1860.00')),
  ]
  years = {2025: ('9110', '-90'), 2026: ('-10040', '1020'), 2027: ('3740', '1880')}
  for year, (at_fair_value, on_settlement) in years.items():
    for books, expected in ((result, at_fair_value), (settled, on_settlement)):
      flows = [f for f in books.flows if f.time.year == year]
      total = sum((f.value if f.kind == 'income' else -f.value for f in flows), D(0))
      assert total == D(expected), (year, expected)
  assert net(result) - net(settled) == 0
  assert result.positions == ()


def test_worked_example_without_a_mark():
  """Without the second mark the short is reported and stays at zero, and the year reads without it."""
  ledger = codec.parse_ledger(EXAMPLE.read_text())
  assert ledger.policy is not None
  first, second = ledger.valuations
  result = run(
    [e for e in ledger.events if isinstance(e, Event) and e.time <= second.time],
    policy=ledger.policy,
    pricing=TablePricing(ledger.prices),
    valuations=(first, replace(second, marks=())),
  )
  flows = [f for f in result.flows if f.time.year == 2026]
  total = sum((f.value if f.kind == 'income' else -f.value for f in flows), D(0))
  assert total == D('-8180')
  assert not result.complete and codes(result) == ['unvalued_position']
  assert carrying(result) == {('hl:perp', PERP): D(0)}


@pytest.mark.parametrize(
  ('second', 'reason'),
  [
    (valuation(3, ('ETH-PERP', '3200')), 'it has no mark'),
    (
      Valuation(
        'valuation:3',
        t(3, 23),
        (
          Mark(PERP, 'USDT', D(70000), D('0.9'), 'underlying'),
          Mark('ETH-PERP', 'USDC', D(3200), D('0.9'), 'underlying'),
        ),
      ),
      'its mark is not in USDC',
    ),
  ],
)
def test_a_position_without_a_usable_mark_keeps_its_carrying_amount(
  second: Valuation, reason: str
):
  """The position is named, keeps what it carried, and the others are still valued."""
  result = run(
    [
      event('btc', 1, *notional('1', '60000')),
      event('eth', 1, *notional('1', '3000', perp='ETH-PERP')),
    ],
    policy=fair(),
    pricing=PRICES,
    valuations=[valuation(2, (PERP, '61000'), ('ETH-PERP', '3100')), second],
  )
  assert carrying(result) == {('P', PERP): D(900), ('P', 'ETH-PERP'): D(180)}
  assert codes(result) == ['unvalued_position'] and not result.complete
  (item,) = result.exceptions
  assert item.event == 'valuation:3' and reason in item.message
  assert item.detail == {
    'compartment': 'P',
    'instrument': PERP,
    'settles_in': 'USDC',
  }


def test_adding_to_a_position_releases_nothing():
  """After a valuation, a bigger position keeps its carrying amount until it is reduced or measured again."""
  events = [
    event('open', 1, *notional('1', '60000')),
    event('add', 3, *notional('1', '62000')),
    event('reduce', 5, *notional('-0.5', '62000')),
  ]
  marks = [valuation(2, (PERP, '61000')), valuation(4, (PERP, '61000'))]
  added = run(events[:2], policy=fair(), pricing=PRICES, valuations=marks[:1])
  assert carrying(added) == {('P', PERP): D(900)}
  result = run(events, policy=fair(), pricing=PRICES, valuations=marks)
  # At 61,000 the two coins are worth what they cost, 122,000: all 900 goes back.
  assert fair_values(result) == [('valuation:2', D(900)), ('valuation:4', D(-900))]


def test_a_full_close_leaves_exactly_zero():
  """Closed in parts that do not divide evenly, nothing is left on the position's account."""
  events = [
    event('open', 1, *notional('7', '60000.123456789')),
    event('part', 3, *notional('-3', '61000')),
    event('part-2', 4, *notional('-1', '61000')),
    event('close', 5, *notional('-3', '61000')),
  ]
  marks = [valuation(2, (PERP, '61234.987654321'))]
  result = run(events, policy=fair(), pricing=PRICES, valuations=marks)
  assert result.complete and result.positions == ()
  account = [line for line in result.journal if line.account == 'position']
  assert len(account) == 4
  assert abs(sum((v for _, v in fair_values(result)), D(0))) < D('1e-18')
  rounded = run(events, policy=fair(minor_unit=2), pricing=PRICES, valuations=marks)
  assert sum((v for _, v in fair_values(rounded)), D(0)) == 0


def test_a_venue_result_that_is_its_own_record():
  """On a `pnl` venue the fill releases the carrying amount even when its result comes in another record."""
  result = run(
    [
      event('open', 1, venue('-10', '3000')),
      event('close', 3, venue('10', '2950')),
      event('settled', 4, leg('USDC', '500', 'V', 'income', label='realized_pnl')),
    ],
    policy=fair(),
    pricing=PRICES,
    valuations=[valuation(2, (PERP, '3100'))],
  )
  assert fair_values(result) == [('valuation:2', D(-900)), ('close', D(900))]
  assert net(result) == D(450) and result.complete


def test_a_valuation_needs_no_price():
  """The rate comes with the mark, so nothing is asked of the pricing; in the functional currency it is 1."""
  mark = Mark(PERP, 'USDC', D(61000), D(1), 'underlying')
  result = run(
    [event('open', 1, *notional('1', '60000'))],
    policy=fair(fc='USDC'),
    pricing=FixedPricing({}),
    valuations=[Valuation('valuation:2', t(2, 23), (mark,))],
  )
  assert fair_values(result) == [('valuation:2', D(1000))] and result.complete
  assert result.prices == ()
  (row,) = result.valued
  assert (row.rate, row.before, row.change, row.carrying) == (1, 0, 1000, 1000)


def test_events_at_the_instant_of_a_valuation_come_before_it():
  """A fill at the valuation's own instant is part of what it measures; one just after is not."""
  same = [
    event('open', 1, *notional('1', '60000')),
    event('add', 2, *notional('1', '60000'), hour=23),
  ]
  after = [same[0], replace(same[1], time=same[1].time + timedelta(milliseconds=1))]
  marks = [valuation(2, (PERP, '61000'))]
  for events, size in ((same, D(2)), (after, D(1))):
    result = run(events, policy=fair(), pricing=PRICES, valuations=marks)
    assert [row.size for row in result.valued] == [size]


def test_the_flow_of_a_valuation_moves_no_asset():
  """A fair value line names the position and its settlement asset, with no quantity; balances and lots are untouched."""
  events = [event('open', 1, *notional('1', '60000'))]
  result = run(
    events, policy=fair(), pricing=PRICES, valuations=[valuation(2, (PERP, '59000'))]
  )
  (flow,) = result.flows
  assert (flow.asset, flow.instrument, flow.quantity) == ('USDC', PERP, 0)
  assert (flow.kind, flow.value, flow.fee) == ('expense', D(900), False)
  assert result.lots == () and result.liabilities == ()
  assert carrying(result) == {('P', PERP): D(-900)}


def test_valuations_need_the_policy():
  """Under `settled` a valuation is refused and reported, and the books are the settled ones."""
  events = [event('open', 1, *notional('1', '60000'))]
  marks = [valuation(2, (PERP, '61000'))]
  result = run(events, policy=policy(), pricing=PRICES, valuations=marks)
  assert codes(result) == ['invalid_event'] and not result.complete
  assert result.flows == () and result.valued == ()


@pytest.mark.parametrize(
  ('bad', 'code'),
  [
    (Valuation('open', t(2)), 'duplicate_id'),
    (Valuation('valuation:3', t(2)), 'duplicate_id'),
    (Valuation('v', datetime(2026, 1, 2)), 'invalid_event'),
    (Valuation('v', t(2), (Mark(PERP, 'USDC', D(0), D(1), 'x'),)), 'invalid_event'),
    (Valuation('v', t(2), (Mark(PERP, 'USDC', D(1), D(0), 'x'),)), 'invalid_event'),
    (Valuation('v', t(2), (Mark(PERP, 'EUR', D(1), D(2), 'x'),)), 'invalid_event'),
    (
      Valuation(
        'v',
        t(2),
        (Mark(PERP, 'USDC', D(1), D(1), 'x'), Mark(PERP, 'USDC', D(2), D(1), 'y')),
      ),
      'invalid_event',
    ),
    (
      Valuation(
        'v', t(2), (Mark(PERP, 'USDC', D(1), D(1), 'x', datetime(2026, 1, 1)),)
      ),
      'invalid_event',
    ),
  ],
)
def test_an_invalid_valuation_is_reported_and_skipped(bad: Valuation, code: str):
  """It is not applied at all; the valid ones still are, and `validate` finds the same."""
  events = [event('open', 1, *notional('1', '60000'))]
  marks = [valuation(3, (PERP, '61000')), bad]
  result = run(events, policy=fair(), pricing=PRICES, valuations=marks)
  assert codes(result) == [code] and not result.complete
  assert fair_values(result) == [('valuation:3', D(900))]
  assert [x.code for x in validate(events, valuations=marks, policy=fair())] == [code]


def test_cli_summary(capsys: pytest.CaptureFixture[str]):
  """The human summary states what was valued."""
  assert main(['run', str(EXAMPLE)]) == 0
  out = capsys.readouterr().out
  assert (
    'positions valued: 2   carried by those open: assets 0 EUR, liabilities 0 EUR'
    in out
  )


def test_cli_summary_never_nets_an_asset_with_a_liability(
  tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
  """A long that gained and a short that lost are two totals, as their signs say."""
  ledger = Ledger(
    events=(
      event('btc', 1, *notional('1', '60000')),
      event('eth', 1, *notional('-10', '3000', perp='ETH-PERP')),
    ),
    policy=fair(),
    valuations=(valuation(2, (PERP, '62000'), ('ETH-PERP', '3100')),),
  )
  path = tmp_path / 'ledger.json'
  path.write_bytes(TypeAdapter(Ledger).dump_json(ledger))
  main(['run', str(path)])
  assert 'assets 1800.0 EUR, liabilities 900.0 EUR' in capsys.readouterr().out


def history(seed: int) -> tuple[list[Event], list[Valuation], TablePricing]:
  """Three random years on a notional and a venue-settled account, valued at each year end."""
  rng = random.Random(seed)
  start = datetime(2024, 1, 1, tzinfo=timezone.utc)
  events: list[Event] = []
  records = []
  sizes = {'P': D(0), 'V': D(0)}
  entries = {'P': D(0), 'V': D(0)}
  time = start
  for index in range(40):
    time += timedelta(hours=rng.randint(24, 600))
    comp = rng.choice(['P', 'V'])
    price = D(rng.randint(90, 110)) + D(rng.randint(0, 999)) / 1000
    size = sizes[comp]
    change = D(rng.randint(-50, 50)) / 7 if rng.random() < 0.8 else -size
    change = change.quantize(D('1e-6'))
    if not change:
      continue
    if comp == 'P':
      legs = notional(str(change), str(price))
    else:
      legs = [venue(str(change), str(price))]
      if size * change < 0:
        closed = min(abs(size), abs(change)) * (1 if size > 0 else -1)
        pnl = (closed * (price - entries[comp])).quantize(D('1e-6'))
        if pnl:
          tag = 'income' if pnl > 0 else 'expense'
          legs.append(Leg('USDC', pnl, comp, tag, label='realized_pnl'))
    after = size + change
    if size * after <= 0:
      entries[comp] = price
    elif abs(after) > abs(size):
      entries[comp] = (entries[comp] * size + price * change) / after
    sizes[comp] = after
    events.append(Event(f'e{index}', time, tuple(legs)))
  ends = [
    datetime(year, 12, 31, 22, 59, 59, 999000, tzinfo=timezone.utc)
    for year in (2024, 2025, 2026)
  ]
  rates: dict[datetime, str] = {
    moment.replace(hour=0, minute=0, second=0, microsecond=0): str(
      D(rng.randint(85, 95)) / 100
    )
    for moment in (e.time for e in events)
  }
  for moment, rate in rates.items():
    records.append(codec.prices_adapter.validate_python([price_row(moment, rate)])[0])
  valuations = [
    Valuation(
      f'valuation:{end.year}',
      end,
      (
        Mark(
          PERP,
          'USDC',
          D(rng.randint(80, 120)),
          D(rng.randint(85, 95)) / 100,
          'underlying',
        ),
      ),
    )
    for end in ends
  ]
  return events, valuations, TablePricing(records)


def price_row(time: datetime, price: str) -> dict[str, object]:
  """A USDC/EUR price record."""
  return {
    'asset': 'USDC',
    'quote': 'EUR',
    'time': time,
    'source': 'market',
    'price': price,
  }


@pytest.mark.parametrize('perp_method', METHODS)
@pytest.mark.parametrize('block', range(4))
def test_random_histories(perp_method: CostMethod, block: int):
  """
  Fair value only moves results between years: the total differs from the
  settled one by what is still open, a year's fair value lines are the change in
  what the positions carry over it, and every other row is the settled run's.
  """
  for seed in range(block * 25, block * 25 + 25):
    events, valuations, pricing = history(seed)
    chosen = fair(perp_cost_method=perp_method)
    result = run(events, policy=chosen, pricing=pricing, valuations=valuations)
    settled = run(
      events, policy=replace(chosen, perp_valuation='settled'), pricing=pricing
    )
    assert codes(result) == [] and result.complete, seed
    close = D('1e-15')
    held = sum(carrying(result).values(), D(0))
    assert abs(net(result) - net(settled) - held) < close
    opening = D(0)
    for end in valuations:
      at_end = sum((r.carrying for r in result.valued if r.event == end.id), D(0))
      booked = sum(
        (
          f.value if f.kind == 'income' else -f.value
          for f in result.flows
          if f.label == 'fair_value' and f.time.year == end.time.year
        ),
        D(0),
      )
      assert abs(booked - (at_end - opening)) < close
      opening = at_end
    assert [f for f in result.flows if f.label != 'fair_value'] == list(settled.flows)
    assert result.lots == settled.lots and result.realized == settled.realized
    assert result.positions == settled.positions
    assert result.balances == settled.balances
    rounded = run(
      events,
      policy=replace(chosen, minor_unit=2),
      pricing=pricing,
      valuations=valuations,
    )
    assert rounded.complete
    for row in rounded.valued:
      assert row.before + row.change == row.carrying
