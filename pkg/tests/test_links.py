"""Linked pairs are booked when the earlier of the two events is processed."""

from decimal import Decimal as D
import pytest
from litmus.accounting import run, FixedPricing
from litmus.accounting.model import Link, Result
from tests.conftest import leg, event, link, policy, t


def codes(result: Result) -> list[str]:
  """Exception codes of a result."""
  return [x.code for x in result.exceptions]


def skewed():
  """The destination's clock is ahead: `in` at day 3 12:00, `out` at day 3 13:00; a sale in B between them."""
  return [
    event('buy', 1, leg('BTC', '1'), leg('EUR', '-10000')),
    event('out', 3, leg('BTC', '-1', tag='transfer'), hour=13),
    event('in', 3, leg('BTC', '1', 'B', tag='transfer'), hour=12),
    event(
      'sell',
      3,
      leg('BTC', '-1', 'B'),
      leg('EUR', '30000', 'B'),
      hour=12,
    ),
  ]


def test_link_books_at_the_earlier_event(method):
  """The move happens at the destination's time when that is earlier, so the sale in B finds its lot."""
  r = run(
    skewed(),
    links=[link('out', 'in')],
    policy=policy(method, 'compartment'),
    pricing=FixedPricing({}),
  )
  assert codes(r) == []
  (mv,) = r.moves
  assert (mv.time, mv.quantity, mv.cost) == (t(3, 12), D('1'), D('10000'))
  (sale,) = r.realized
  assert (sale.compartment, sale.cost, sale.pnl) == ('B', D('10000'), D('20000'))
  assert r.lots == ()


def test_link_books_at_the_source_when_it_is_earlier(method):
  """The usual case is unchanged: source first, move at the source's time."""
  events = [
    event('buy', 1, leg('BTC', '1'), leg('EUR', '-10000')),
    event('out', 2, leg('BTC', '-1', tag='transfer')),
    event('in', 3, leg('BTC', '1', 'B', tag='transfer')),
  ]
  r = run(
    events,
    links=[link('out', 'in')],
    policy=policy(method, 'compartment'),
    pricing=FixedPricing({}),
  )
  (mv,) = r.moves
  assert mv.time == t(2)


def test_same_time_pair_books_in_input_order():
  """With equal timestamps the pair is booked when the first of the two in input order is processed."""
  events = [
    event('buy', 1, leg('BTC', '1'), leg('EUR', '-10000')),
    event('in', 2, leg('BTC', '1', 'B', tag='transfer')),
    event('out', 2, leg('BTC', '-1', tag='transfer')),
  ]
  r = run(
    events,
    links=[link('out', 'in')],
    policy=policy('fifo', 'compartment'),
    pricing=FixedPricing({}),
  )
  assert codes(r) == []
  (mv,) = r.moves
  assert mv.time == t(2)
  assert [(l.compartment, l.quantity) for l in r.lots] == [('B', D('1'))]


def test_global_scope_link_is_still_booked_once():
  """Under global lots nothing moves, but the pair is consumed once and neither side is external."""
  r = run(
    skewed()[:3],
    links=[link('out', 'in')],
    policy=policy('fifo', 'global'),
    pricing=FixedPricing({}),
  )
  assert codes(r) == [] and r.moves == ()


def mismatched():
  """Probe 3 of policy 05: 1 ETH withdrawn, linked to a 0.9 ETH deposit."""
  return [
    event('buy', 1, leg('ETH', '1'), leg('EUR', '-3000')),
    event('out', 2, leg('ETH', '-1', tag='transfer')),
    event('in', 3, leg('ETH', '0.9', 'B', tag='transfer')),
  ]


def test_link_mismatch_makes_the_result_incomplete(scope):
  """A link that does not conserve quantity leaves both legs unbooked and the result incomplete."""
  # policy 05 rule 29.2 (gap 13, probe 3)
  r = run(
    mismatched(),
    links=[link('out', 'in')],
    policy=policy('fifo', scope),
    pricing=FixedPricing({}),
  )
  assert not r.complete
  assert codes(r) == ['link_mismatch', 'unbooked', 'unbooked']
  assert [x.event for x in r.exceptions if x.code == 'unbooked'] == ['out', 'in']
  assert r.moves == ()


def test_an_event_in_two_links_is_a_conflict(scope):
  """A second link on an already linked event is reported and not booked, never a silent overwrite."""
  # policy 05 rule 29.2 (gap 13); policy 01 term 2: a record is a side of at most one link
  events = [
    event('buy', 1, leg('ETH', '1'), leg('EUR', '-3000')),
    event('out', 2, leg('ETH', '-1', tag='transfer')),
    event('in', 3, leg('ETH', '1', 'B', tag='transfer')),
    event('again', 4, leg('ETH', '1', 'C', tag='transfer')),
  ]
  r = run(
    events,
    links=[link('out', 'in'), link('out', 'again')],
    policy=policy('fifo', scope),
    pricing=FixedPricing({('ETH', 'EUR'): '3000'}),
  )
  assert not r.complete
  conflict = next(x for x in r.exceptions if x.code == 'link_conflict')
  assert conflict.detail == {'src': 'out', 'dst': 'again'}
  # The first link stands: `in` receives the lots; `again` is an unlinked receipt.
  assert codes(r) == ['link_conflict', 'unmatched_transfer']
  if scope == 'compartment':
    assert [(l.compartment, l.quantity) for l in r.lots] == [
      ('B', D('1')),
      ('C', D('1')),
    ]


def test_a_self_link_is_a_conflict():
  """An event cannot be both sides of a link."""
  # policy 05 rule 29.2 (gap 13)
  r = run(
    mismatched()[:2],
    links=[link('out', 'out')],
    policy=policy(),
    pricing=FixedPricing({('ETH', 'EUR'): '3000'}),
  )
  assert not r.complete
  assert codes(r) == ['link_conflict', 'unmatched_transfer']


def overdraw(out_hour: int = 12, in_hour: int = 12):
  """Guide §4.5: 1,000 USDT into copy trading, a checkpoint at 1,080, then 1,200 withdrawn with +120 performance."""
  return [
    event('dep', 1, leg('USDT', '1000', 'spot'), leg('EUR', '-1000', 'spot')),
    event('in-out', 2, leg('USDT', '-1000', 'spot', tag='transfer')),
    event('in-in', 2, leg('USDT', '1000', 'copy', tag='transfer')),
    event('check', 3, leg('USDT', '80', 'copy', tag='income', label='performance')),
    event(
      'wd-out',
      5,
      leg('USDT', '-1200', 'copy', tag='transfer'),
      leg('USDT', '120', 'copy', tag='income', label='performance'),
      hour=out_hour,
    ),
    event('wd-in', 5, leg('USDT', '1200', 'spot', tag='transfer'), hour=in_hour),
  ]


@pytest.mark.parametrize(('out_hour', 'in_hour'), [(12, 13), (13, 12)])
def test_a_withdrawals_performance_is_booked_before_its_transfer(out_hour, in_hour):
  """The excess over the replayed balance is income first, so the whole withdrawal moves, whichever clock is ahead."""
  # policy 05 rule 14.3 (gap 23, probe 8)
  r = run(
    overdraw(out_hour, in_hour),
    links=[link('in-out', 'in-in'), link('wd-out', 'wd-in')],
    policy=policy('fifo', 'compartment'),
    pricing=FixedPricing({('USDT', 'EUR'): '1'}),
  )
  assert codes(r) == [] and r.complete
  assert [(l.compartment, l.quantity) for l in r.lots] == [
    ('spot', D('1000')),
    ('spot', D('80')),
    ('spot', D('120')),
  ]
  assert sum(f.value for f in r.flows) == D('200')
  (performance,) = [f for f in r.flows if f.event == 'wd-out']
  assert performance.time == t(5, out_hour)


def swapped():
  """A swap bridge: 1 ETH bought at 2,000, then 0.5 ETH out and 1,205.109884 USDC in on another account (policy 01 rule 3.1)."""
  return [
    event('buy', 1, leg('ETH', '1'), leg('EUR', '-2000')),
    event('out', 2, leg('ETH', '-0.5', tag='transfer')),
    event('in', 2, leg('USDC', '1205.109884', 'B', tag='transfer'), hour=13),
  ]


def test_a_swap_link_is_booked_as_a_swap(method, scope):
  """
  The given asset is disposed of at market at the source's time, and the received one is acquired at that value.

  # policy 05 rule 13.5; policy 01 portfolio rule 3.2
  """
  r = run(
    swapped(),
    links=[Link(src='out', dst='in', kind='swap')],
    policy=policy(method, scope),
    pricing=FixedPricing({('ETH', 'EUR'): '2500', ('USDC', 'EUR'): '0.9'}),
  )
  assert r.complete and codes(r) == []
  (sale,) = r.realized
  assert (sale.event, sale.asset, sale.quantity) == ('out', 'ETH', D('-0.5'))
  assert (sale.proceeds, sale.cost, sale.pnl) == (D('1250'), D('1000'), D('250'))
  usdc = next(l for l in r.lots if l.asset == 'USDC')
  assert (usdc.quantity, usdc.cost, usdc.acquired) == (
    D('1205.109884'),
    D('1250'),
    t(2, 13),
  )
  assert r.moves == ()
  assert {line.event for line in r.journal} == {'buy', 'out'}


def test_a_transfer_link_in_two_assets_is_still_a_mismatch():
  """Without the swap kind, a pair in two assets does not conserve either and stays unbooked."""
  # policy 05 rule 29.2
  r = run(
    swapped(),
    links=[link('out', 'in')],
    policy=policy(),
    pricing=FixedPricing({('ETH', 'EUR'): '2500'}),
  )
  assert not r.complete
  assert codes(r)[:2] == ['link_mismatch', 'link_mismatch']


def test_a_swap_link_without_an_inflow_is_a_mismatch():
  """A swap link needs an outflow and an inflow; otherwise it is reported and its legs left unbooked."""
  # policy 05 rule 29.2
  events = [*swapped()[:2], event('in', 3, leg('USDC', '-5', 'B', tag='transfer'))]
  r = run(
    events,
    links=[Link(src='out', dst='in', kind='swap')],
    policy=policy(),
    pricing=FixedPricing({('ETH', 'EUR'): '2500'}),
  )
  assert not r.complete
  assert codes(r) == ['link_mismatch', 'unbooked']
  assert r.realized == ()


def test_a_swap_link_without_a_price_is_unbooked():
  """The given asset's price fixes the swap's value; without it, both sides are unbooked."""
  r = run(
    swapped(),
    links=[Link(src='out', dst='in', kind='swap')],
    policy=policy(),
    pricing=FixedPricing({}),
  )
  assert not r.complete
  assert codes(r) == ['price_gap', 'unbooked', 'unbooked']


def test_a_swap_link_into_worthless_legs_shares_its_value_equally(method, scope):
  """Received legs priced at zero say nothing of how to split the value given: each takes the same cost."""
  events = [
    *swapped()[:2],
    event(
      'in',
      3,
      leg('AAA', '10', 'B', tag='transfer'),
      leg('BBB', '5', 'B', tag='transfer'),
    ),
  ]
  r = run(
    events,
    links=[Link(src='out', dst='in', kind='swap')],
    policy=policy(method, scope),
    pricing=FixedPricing(
      {('ETH', 'EUR'): '2500', ('AAA', 'EUR'): '0', ('BBB', 'EUR'): '0'}
    ),
  )
  costs = {l.asset: l.cost for l in r.lots if l.asset in ('AAA', 'BBB')}
  assert costs == {'AAA': D('625'), 'BBB': D('625')}
