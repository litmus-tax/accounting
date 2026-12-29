"""
The engine: a pure function from events, links, policy and a pricing source to
lots, realized PnL, income/expense flows, internal moves, prices used, the
open-lot rows at the end of the run and an exceptions report. It asks for a
price only where an event needs a value (policy 05 rule 1.5), and measures
nothing at market but what the policy says, only at the instants, and with the
marks or prices, the caller gives: open perpetual positions under
`Policy.perp_valuation` `fair_value` (`valuations`), and coins worth less than
their cost under `Policy.spot_valuation` `lower_of_cost_and_market`
(`holding_valuations`).

Ordering is part of the contract: events come in atomic groups (policy 05
rule 6.3), processed by time, ties in input order, and a group's events in
order; within an event borrow legs, then trades, then perpetual fills, then
income legs, then transfers, then repay legs, then expense legs, then fee legs.
A linked pair is booked when the earlier of its two events is processed, after
the income legs of both. Holdings and liabilities are checked for shortness
after each group, never between its events, and so is the cost identity
(policy 05 rule 39.5.1). A valuation is applied after every event at or before
its instant, and the identity is checked after it too; at one instant, positions
come before holdings.
"""

from dataclasses import replace
from decimal import Decimal

from litmus.accounting.engine import checks
from litmus.accounting.engine.arithmetic import fixed_context
from litmus.accounting.engine.checks import Linked, check
from litmus.accounting.engine.remaining import Identity, open_rows
from litmus.accounting.engine.write_downs import WriteDowns
from litmus.accounting.engine.rounding import carried, round_result
from litmus.accounting.model import (
  Balance,
  Event,
  Events,
  HoldingValuation,
  Link,
  Policy,
  Result,
  Valuation,
)
from litmus.accounting.pricing import Pricing
from typing_extensions import Sequence

validate = checks.validate
"""Structural problems of a ledger, without prices (see `checks.validate`)."""


class Engine(WriteDowns):
  """One run's mutable state. Use `run` unless you need the pieces."""

  def process(self, event: Event, linked: Linked):
    """
    Book one event: borrows, trades, fills, income, transfers, repays,
    expenses, then fees (those inside an opaque compartment reduce its
    position's cost, and rebates there raise it, rule 14.14), and last whether its `contents` legs left an opaque
    compartment empty (policy 05 rule 14).
    """
    self.track(event)
    misplaced = [leg for leg in event.legs if self.misplaced(event, leg)]
    if event.rollover and misplaced:
      return
    legs = [leg for leg in event.legs if leg not in misplaced]
    before = len(self.exceptions)
    self.rollover(event)
    if event.rollover and any(
      item.code == 'unbooked' for item in self.exceptions[before:]
    ):
      return
    borrows = [l for l in legs if l.tag == 'borrow' and not l.fee]
    trades = [l for l in legs if l.tag == 'trade' and not l.fee]
    transfers = [l for l in legs if l.tag == 'transfer' and not l.fee]
    repays = [l for l in legs if l.tag == 'repay' and not l.fee]
    expenses = [l for l in legs if l.tag == 'expense' and not l.fee]
    rollover_fees: set[int] = (
      set(event.rollover.capitalized_fee_legs) if event.rollover else set()
    )
    paid = [
      leg
      for index, leg in enumerate(event.legs)
      if leg.fee and index not in rollover_fees and leg not in misplaced
    ]
    fees = [leg for leg in paid if leg.compartment not in self.opaque]
    inside = [leg for leg in legs if self.charged(leg) and (leg in paid or not leg.fee)]
    capitalized = bool(trades) and self.policy.fee_treatment == 'capitalize'
    for leg in borrows:
      self.borrow(event, leg)
    if trades:
      self.trade(event, trades, fees if capitalized else [])
    self.fill(event)
    self.income(event)
    if transfers:
      self.transfer(event, transfers, linked)
    for leg in repays:
      self.repay(event, leg)
    for leg in expenses:
      self.flow(event, leg)
    if not capitalized:
      for leg in fees:
        self.flow(event, leg)
    for leg in inside:
      self.fee_inside(event, leg)
    self.emptied(event)
    self.release_cleared(event)

  def value(self, valuation: Valuation | HoldingValuation):
    """Measure open positions or coins, by the kind of the valuation."""
    if isinstance(valuation, Valuation):
      self.value_positions(valuation)
    else:
      self.value_holdings(valuation)


def balances(events: Events) -> list[Balance]:
  """Net quantity per (compartment, asset) over every leg of every event."""
  totals: dict[tuple[str, str], Decimal] = {}
  for _, e in checks.members(events):
    for l in e.legs:
      k = (l.compartment, l.asset)
      totals[k] = totals.get(k, Decimal(0)) + l.quantity
  return [
    Balance(compartment=c, asset=a, quantity=q) for (c, a), q in sorted(totals.items())
  ]


@fixed_context
def run(
  events: Events,
  *,
  links: Sequence[Link] = (),
  policy: Policy,
  pricing: Pricing,
  valuations: Sequence[Valuation] = (),
  holding_valuations: Sequence[HoldingValuation] = (),
  strict: bool = False,
) -> Result:
  """
  Run the books.

  Args:
    events: Atomic groups (policy 05 rule 6.3), each a sequence of events or a
      bare event (a group of one). Processed by time, ties in input order, a
      group's events in order; shortness (`negative_position`, a rollover
      output into a short holding, `negative_liability`) is checked after each
      group, never between its events. A group's events at different times,
      or split by a dependency, are booked as several groups.
    links: Pairs of event ids that are one internal movement.
    policy: Cost method, lot scope, functional currency, valuation rules.
    pricing: Caller-implemented price source.
    valuations: Instants at which open perpetual positions are measured at fair
      value, with their marks. Only under `Policy.perp_valuation` `fair_value`.
    holding_valuations: Instants at which coins are compared with their cost,
      with their prices. Only under `Policy.spot_valuation`
      `lower_of_cost_and_market`.
    strict: Raise `PriceGap` on the first missing price instead of reporting it.

  Returns:
    Lots, liabilities, realized PnL, flows, internal moves, balances, every
    price asked for, the open-lot rows at the end of the run (policy 05 term
    14), the positions and coins valued, and the exceptions report. `complete` is
    false when anything was left unbooked, a position or a coin could not be
    valued, or the cost identity failed after a group or a valuation (rule 39.5.1).
    Money fields are rounded to `policy.minor_unit` when it is set. The run uses
    the engine's own decimal context, never the caller's (policy 05 rule 2.2).

  Raises:
    PriceGap: In strict mode, on the first missing price.
  """
  engine = Engine(policy, pricing, strict=strict)
  checked = check(events, links)
  engine.perp_compartments = {
    leg.compartment
    for event in checked.events
    for leg in event.legs
    if leg.tag == 'position'
  }
  pending, refused = checks.checked_valuations(
    (*valuations, *holding_valuations),
    policy=policy,
    events={event.id for _, event in checks.members(events)},
  )
  engine.exceptions.extend((*checked.exceptions, *refused))
  engine.complete = checked.complete and not refused
  identities = {
    (leg.compartment, leg.asset)
    for _, event in checks.members(events)
    for leg in event.legs
  }
  scopes = [(scope.compartment, scope.asset) for scope in policy.notional_scopes]
  if len(scopes) != len(set(scopes)) or any(
    scope not in identities for scope in scopes
  ):
    engine.report(
      'invalid_event',
      None,
      'notional scopes must be unique and identify input compartment/assets',
    )
    engine.complete = False
  failed: set[str] = set()
  identity = Identity()

  def identify(event: str):
    """Check the cost identity after a group or a valuation."""
    problem = identity.check(
      event,
      book=engine.book,
      journal=engine.journal,
      positions=engine.perps.carried,
      written_down=engine.reduced,
      liabilities=(liability.cost for liability in engine.liabilities.values()),
      realized=engine.realized,
      flows=engine.flows,
    )
    if problem is not None:
      engine.exceptions.append(problem)
      engine.complete = False

  for group in checked.groups:
    while pending and pending[0].time < group[0].time:
      valuation = pending.popleft()
      engine.value(valuation)
      identify(valuation.id)
    engine.open_group(len(group))
    for e in group:
      if any(dependency in failed for dependency in e.depends_on):
        engine.complete = False
        engine.report(
          'unbooked', e.id, 'required predecessor was not completely booked'
        )
        failed.add(e.id)
        continue
      before = len(engine.exceptions)
      engine.process(e, checked.linked)
      engine.residues(e)
      engine.rebook(e)
      if any(item.code == 'unbooked' for item in engine.exceptions[before:]):
        failed.add(e.id)
    engine.close_group()
    identify(group[-1].id)
  for valuation in pending:
    engine.value(valuation)
    identify(valuation.id)
  liabilities = tuple(
    engine.liabilities[k].freeze()
    for k in sorted(engine.liabilities)
    if engine.liabilities[k].quantity != 0
  )
  positions = tuple(engine.perps.open_positions())
  result = Result(
    policy=policy,
    lots=tuple(engine.book.open_lots()),
    liabilities=liabilities,
    realized=tuple(engine.realized),
    flows=tuple(engine.flows),
    moves=tuple(engine.moves),
    balances=tuple(balances(events)),
    prices=tuple(engine.valuer.records),
    exceptions=tuple(engine.exceptions),
    complete=engine.complete,
    rollovers=tuple(engine.rollovers),
    positions=positions,
    open_rows=tuple(
      open_rows(
        engine.book,
        engine.journal,
        liabilities=liabilities,
        positions=positions,
        carrying=engine.perps.carrying,
        written_down=engine.written_down,
        contents={
          engine.position_key(compartment): inside
          for compartment, inside in engine.contents.items()
        },
      )
    ),
    valued=tuple(engine.valued),
    valued_holdings=tuple(engine.valued_holdings),
  )
  if policy.minor_unit is None:
    journal, unbalanced = engine.journal.finish()
  else:
    amounts, running = carried(engine.journal.lines, policy.minor_unit)
    result = round_result(
      result, policy.minor_unit, engine.journal.lines, amounts, running
    )
    journal, unbalanced = engine.journal.finish(amounts)
  return replace(
    result,
    journal=journal,
    exceptions=(*result.exceptions, *unbalanced),
    complete=result.complete and not unbalanced,
  )
