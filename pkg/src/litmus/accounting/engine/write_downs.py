"""
Coins at the lower of cost and market (`Policy.spot_valuation`
`lower_of_cost_and_market`).

Everything booked at cost stays as it is. On top of it each coin, over every
compartment together, has a write-down on the journal's `write_down` account: at
a holding valuation it becomes `max(0, cost - quantity x price)`, and the change
is a result. Coins are never netted against each other.

Between valuations each open lot remembers its own shortfall, what its units were
worth below their cost at the last one (negative when above), and the write-down
is always what the lots still held add up to, never less than zero. So a sale
gives back exactly what belonged to the units sold, and no loss is counted both
by the write-down and by the sale. What is owed of the same coin counts with the
opposite sign. Units acquired since the last valuation have no shortfall yet.

A coin moved into an opaque position takes its shortfall along: the position
stands at the coin's old cost, so it is written down by it, never by more than the
cost it has left.
"""

from datetime import datetime
from decimal import Decimal

from litmus.accounting.engine.opaque import PREFIX
from litmus.accounting.engine.records import OpenLiability
from litmus.accounting.engine.rollovers import Rollovers
from litmus.accounting.engine.totals import EXACT, ZERO, LotKey, exactly
from litmus.accounting.model import (
  Event,
  HoldingPrice,
  HoldingValuation,
  Policy,
  ValuedHolding,
)
from litmus.accounting.pricing import Pricing


def smallest_change(minor_unit: int | None) -> Decimal:
  """One minor unit, below which a change waits and a cost can show no loss; zero without rounding."""
  return ZERO if minor_unit is None else Decimal(1).scaleb(-minor_unit)


def below_cost(
  *,
  held: Decimal,
  owed: Decimal,
  cost: Decimal,
  price: Decimal | None,
  minor_unit: int | None,
) -> Decimal | None:
  """
  What comparing a coin with its cost writes it down by, positive: its cost less its worth, or
  zero when it is worth as much or more. The engine compares by it, and so can a caller who asks
  what one more valuation would book.

  Args:
    held: Units held over every compartment, before debts. Below zero, records are missing
      (`negative_position` says so) and nothing is measured.
    owed: Units owed of the same coin.
    cost: What the units held cost, less the carrying value of those owed.
    price: What one unit is worth; None when it is not known.
    minor_unit: The policy's `minor_unit`.

  Returns:
    The write-down; None when it takes a price and there is none. No price can show a loss on a
    coin that cost nothing, or less than one minor unit, unless more is owed than held.
  """
  if held < 0:
    return ZERO
  quantity = EXACT.subtract(held, owed)
  if price is not None:
    return max(ZERO, cost - quantity * price)
  settled = quantity >= 0 and (cost <= 0 or cost < smallest_change(minor_unit))
  return ZERO if settled else None


class WriteDowns(Rollovers):
  """Compares coins with their cost, and books every change in their write-downs."""

  def __init__(self, policy: Policy, pricing: Pricing, *, strict: bool = False):
    super().__init__(policy, pricing, strict=strict)
    self.at_cost = policy.spot_valuation == 'cost'
    self.written_down: dict[str, Decimal] = {}
    """Write-down booked per asset, exact and positive; no key while it is zero."""
    self.reduced = ZERO
    """Sum of the write-downs, exact (the cost identity reads it)."""
    self.unmeasured: dict[str, datetime] = {}
    """Coins without a price at the last valuation: when that began."""
    self.smallest = smallest_change(policy.minor_unit)
    """One minor unit: what an event has to change before it is booked."""

  def keys(self, asset: str) -> list[LotKey]:
    """The lot keys an asset was ever held under, its notional balances left out."""
    return [
      key
      for key in self.book.tally.keys.get(asset, ())
      if key not in self.notional_scopes
    ]

  def due(self, asset: str) -> Decimal:
    """How far an asset is to be written down now, from what its open lots remember."""
    keys = self.keys(asset)
    if asset.startswith(PREFIX):
      cost = exactly(self.book.costs[key] for key in keys)
      if not cost:
        self.carried_in.pop(asset, None)
      brought = self.carried_in.get(asset, {}).values()
      return max(ZERO, min(cost, exactly(max(ZERO, lost) for lost in brought)))
    shortfall = self.book.tally.shortfalls.get(asset, ZERO)
    if shortfall <= 0 or exactly(self.book.totals[key] for key in keys) < 0:
      return ZERO
    return shortfall

  def write_down(self, event: Event, asset: str, amount: Decimal, *, row: bool = False):
    """Bring an asset's write-down to `amount` and book the change; `row` when a `ValuedHolding` restates it."""
    change = EXACT.subtract(self.written_down.get(asset, ZERO), amount)
    if amount:
      self.written_down[asset] = amount
    else:
      self.written_down.pop(asset, None)
    self.reduced = EXACT.subtract(self.reduced, change)
    self.remeasure(
      event,
      change,
      account='write_down',
      label='write_down',
      compartment=None,
      asset=asset,
      ref=('valued_holding', len(self.valued_holdings)) if row else None,
    )

  def rebook(self, event: Event):
    """
    After an event, bring the write-down of each asset it touched to what is
    still held. A change below one minor unit waits, unless nothing is left.
    """
    touched = self.book.tally.touched
    if not self.at_cost:
      for asset in sorted(touched):
        booked = self.written_down.get(asset, ZERO)
        due = self.due(asset)
        change = abs(EXACT.subtract(due, booked))
        if change and (not due or change >= self.smallest):
          self.write_down(event, asset, due)
    touched.clear()

  def value_holdings(self, valuation: HoldingValuation):
    """
    Compare every coin with its cost at the valuation's prices. One that has no
    price and could be worth less than it cost keeps its write-down and is
    reported; it is never taken as worthless.
    """
    event = Event(id=valuation.id, time=valuation.time, legs=())
    prices = {price.asset: price for price in valuation.prices}
    owed: dict[str, list[OpenLiability]] = {}
    for liability in self.liabilities.values():
      if liability.quantity > 0:
        owed.setdefault(liability.asset, []).append(liability)
    for asset in sorted(self.book.tally.keys.keys() | owed.keys()):
      if asset == self.fc or asset in self.positions or asset.startswith(PREFIX):
        continue
      debts = owed.get(asset, [])
      if debts or any(
        self.book.lots.get(key) for key in self.book.tally.keys.get(asset, ())
      ):
        self.value_holding(event, asset, debts, prices.get(asset))
    self.book.tally.touched.clear()

  def value_holding(
    self,
    event: Event,
    asset: str,
    debts: list[OpenLiability],
    price: HoldingPrice | None,
  ):
    """Compare one coin with its cost, over every lot key it is held under and what is owed of it."""
    keys = self.keys(asset)
    held = exactly(self.book.totals[key] for key in keys)
    owed = exactly(debt.quantity for debt in debts)
    cost = exactly(
      (*(self.book.costs[key] for key in keys), *(-debt.cost for debt in debts))
    )
    quantity = EXACT.subtract(held, owed)
    before = self.written_down.get(asset, ZERO)
    known = price.price if price else None
    measured = below_cost(
      held=held, owed=owed, cost=cost, price=known, minor_unit=self.policy.minor_unit
    )
    if measured is None:
      self.unvalued_holding(event, asset, quantity=quantity, cost=cost)
      return
    self.unmeasured.pop(asset, None)
    self.remember(asset, debts, known if held >= 0 else None)
    # The same amount, as the lots will give it back.
    written_down = self.due(asset)
    if not before and not written_down:
      return
    self.write_down(event, asset, written_down, row=True)
    self.valued_holdings.append(
      ValuedHolding(
        event=event.id,
        time=event.time,
        asset=asset,
        quantity=quantity,
        cost=cost,
        price=price.price if price else None,
        source=price.source if price else None,
        observed_at=price.observed_at if price else None,
        before=before,
        change=EXACT.subtract(before, written_down),
        written_down=written_down,
      )
    )

  def remember(self, asset: str, debts: list[OpenLiability], price: Decimal | None):
    """Set what each lot and each debt of an asset is worth below its cost at `price`; nothing without one, nor on a notional balance."""
    total = ZERO
    for key in self.book.tally.keys.get(asset, ()):
      measured = price if key not in self.notional_scopes else None
      for lot in self.book.lots.get(key, []):
        lot.shortfall = ZERO if measured is None else lot.cost - lot.quantity * measured
        total = EXACT.add(total, lot.shortfall)
    for debt in debts:
      debt.shortfall = ZERO if price is None else debt.quantity * price - debt.cost
      total = EXACT.add(total, debt.shortfall)
    self.book.tally.shift(
      asset, EXACT.subtract(total, self.book.tally.shortfalls.get(asset, ZERO))
    )

  def unvalued_holding(
    self, event: Event, asset: str, *, quantity: Decimal, cost: Decimal
  ):
    """Record a coin without a price it needed, and report it once for each unbroken run of them; the run is then incomplete."""
    self.complete = False
    before = self.written_down.get(asset, ZERO)
    if asset not in self.unmeasured:
      self.unmeasured[asset] = event.time
      self.report(
        'unvalued_holding',
        event.id,
        f'{quantity} {asset} not compared with its cost of {cost} {self.fc}: it has '
        f'no price; it stays written down by {before} {self.fc}',
        asset=asset,
      )
    self.write_down(event, asset, before, row=True)
    self.valued_holdings.append(
      ValuedHolding(
        event=event.id,
        time=event.time,
        asset=asset,
        quantity=quantity,
        cost=cost,
        price=None,
        source=None,
        observed_at=None,
        before=before,
        change=ZERO,
        written_down=before,
        unmeasured_since=self.unmeasured[asset],
      )
    )
