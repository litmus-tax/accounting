"""
Opaque positions (policy 05 rule 14): an opaque compartment is one position,
booked by value. Coins moved in carry their basis into it, coins taken out are
a redemption at market value that releases cost up to that value, and any value
beyond it is a `performance` result, one line per compartment. A fee the venue
reports inside it is a fee expense at market value that reduces the remaining
cost, and a rebate is `fee_rebate` income that raises it (rule 14.14); one
without a price books nothing and stays in the result. Its contents are tracked
per asset from its legs, fees and rebates included; when
`contents` legs leave it empty, the cost left is a `performance` loss.

Interim rule (specs#135, decision 23 open): results are recognised only at
redemptions and at an empty compartment. Positions still open are never
trued up to a value.
"""

from datetime import datetime
from decimal import Decimal

from litmus.accounting.engine.arithmetic import exact_sum
from litmus.accounting.engine.debt import Debt
from litmus.accounting.engine.totals import EXACT, ZERO, LotKey, crumb
from litmus.accounting.model import Event, Flow, Leg, Link, Move
from litmus.accounting.pricing import PriceGap

REBATE = 'fee_rebate'
"""The label of an `income` leg that is a fee rebate (policy 05 rule 7, row 2)."""

PREFIX = 'position:opaque:'
"""The asset of an opaque compartment's position is this prefix and the compartment."""

LOSS = 'loss'
"""The label of the `expense` flow an outflow lost to theft, a hack or a scam books (transfer basis `loss`)."""


def lost(leg: Leg) -> bool:
  """Whether an unlinked transfer leg is an outflow lost to theft, a hack or a scam: its lots leave at cost as an exceptional loss."""
  return leg.basis == 'loss' and leg.quantity < 0


def position_asset(compartment: str) -> str:
  """The asset of an opaque compartment's position (policy 05 rule 14.1)."""
  return f'{PREFIX}{compartment}'


class Opaque(Debt):
  """Entries into, redemptions from and the emptying of opaque positions."""

  def position_key(self, compartment: str) -> LotKey:
    """The lot key of an opaque compartment's position under the policy's lot scope."""
    return (
      compartment if self.policy.lot_scope == 'compartment' else None,
      position_asset(compartment),
    )

  def charged(self, leg: Leg) -> bool:
    """Whether a leg is a fee or rebate reported inside an opaque compartment (rule 14.14)."""
    return leg.compartment in self.opaque and (
      leg.fee or (leg.tag == 'income' and leg.label == REBATE)
    )

  def inside(self, leg: Leg) -> bool:
    """
    Whether a leg changes an opaque compartment's contents: its `transfer` and
    `contents` legs, and the fees and rebates reported inside it (rules 14.5
    and 14.14).
    """
    return self.charged(leg) or (
      leg.compartment in self.opaque and leg.tag in ('transfer', 'contents')
    )

  def misplaced(self, event: Event, leg: Leg) -> bool:
    """
    Report and say whether a leg cannot be booked where it is: in an opaque
    compartment, which holds no lots (rule 14.1), a leg other than a `transfer`,
    a `contents` leg, a fee or a rebate; a `contents` leg anywhere else.
    """
    if leg.compartment in self.opaque:
      if self.inside(leg):
        return False
      self.unbooked(
        event, leg, 'an opaque compartment holds no lots (policy 05 rule 14.1)'
      )
      return True
    if leg.tag == 'contents':
      self.unbooked(event, leg, 'contents legs belong to an opaque compartment')
      return True
    return False

  def track(self, event: Event):
    """Add the event's legs in opaque compartments to their contents (rule 14.5)."""
    for leg in event.legs:
      if self.inside(leg):
        held = self.contents.setdefault(leg.compartment, {})
        held[leg.asset] = EXACT.add(held.get(leg.asset, ZERO), leg.quantity)

  def emptied(self, event: Event):
    """
    After an event with `contents` legs, recognise the remaining cost of each
    compartment they leave empty in every asset as a `performance` loss (rule
    14.8; the interim rule of specs#135).
    """
    compartments = {
      leg.compartment
      for leg in event.legs
      if leg.tag == 'contents' and leg.compartment in self.opaque
    }
    for compartment in sorted(compartments):
      held = self.contents.get(compartment, {}).values()
      if any(q != 0 and not crumb(q) for q in held):
        continue
      key = self.position_key(compartment)
      units = self.book.position(key)
      if units <= 0:
        continue
      taken = self.book.take(key, units)
      cost = exact_sum(share for _, _, share in taken)
      self.journal.add(event, 'holding', -cost, compartment=key[0], asset=key[1])
      self.result(event, compartment, -cost)

  def fee_inside(self, event: Event, leg: Leg):
    """
    A fee or rebate the venue reports inside an opaque compartment (rule
    14.14), valued at market at its time. A fee is an expense, never
    capitalised, that reduces the position's remaining cost by its value; value
    beyond the remaining cost is a `performance` gain. A rebate is `fee_rebate`
    income that raises the remaining cost by its value (rule 14.14.6). Without a
    price it books nothing, stays in the compartment's result through its
    contents, and raises the informational `unpriced_opaque_fee`.
    """
    rebate = leg.quantity > 0
    try:
      value = self.market(event, leg)
    except PriceGap:
      self.report(
        'unpriced_opaque_fee',
        event.id,
        f'{"rebate" if rebate else "fee"} of {leg.quantity} {leg.asset} in '
        f"{leg.compartment} has no price: left in the compartment's performance "
        '(policy 05 rule 14.14.3)',
        asset=leg.asset,
        compartment=leg.compartment,
        quantity=str(leg.quantity),
      )
      return
    kind = 'income' if rebate else 'expense'
    self.journal.add(
      event,
      kind,
      -value,
      compartment=leg.compartment,
      asset=leg.asset,
      label=leg.label,
      ref=('flow', len(self.flows)),
    )
    self.flows.append(
      Flow(
        event=event.id,
        time=event.time,
        asset=leg.asset,
        compartment=leg.compartment,
        quantity=leg.quantity,
        value=abs(value),
        kind=kind,
        fee=leg.fee,
        label=leg.label,
      )
    )
    if rebate:
      self.enter(event, leg.compartment, value, acquired=event.time, origin=event.id)
    else:
      self.redeem(event, leg.compartment, -value)

  def result(self, event: Event, compartment: str, amount: Decimal):
    """A `performance` result of an opaque position: income when positive, expense when negative (rule 14.7)."""
    if not amount:
      return
    asset = position_asset(compartment)
    kind = 'income' if amount > 0 else 'expense'
    self.journal.add(
      event,
      kind,
      -amount,
      compartment=compartment,
      asset=asset,
      label='performance',
      ref=('flow', len(self.flows)),
    )
    self.flows.append(
      Flow(
        event=event.id,
        time=event.time,
        asset=asset,
        compartment=compartment,
        quantity=amount,
        value=abs(amount),
        kind=kind,
        fee=False,
        label='performance',
      )
    )

  def enter(
    self,
    event: Event,
    compartment: str,
    cost: Decimal,
    *,
    acquired: datetime,
    origin: str,
  ) -> list[str]:
    """
    Add `cost` to an opaque position, as units at a cost of 1, and return the
    ids of the lots it opened; the caller books the other side.
    """
    if cost <= 0:
      return []
    key = self.position_key(compartment)
    lot = self.book.open(
      key, quantity=cost, cost=cost, time=acquired, event=origin, exact_basis=True
    )
    self.journal.add(event, 'holding', cost, compartment=key[0], asset=key[1])
    return [lot.id]

  def redeem(self, event: Event, compartment: str, value: Decimal):
    """
    Release an opaque position's cost up to a redemption's `value` out, and
    recognise any value beyond it as `performance` income (cost recovery, rule
    14.4); the caller books what was received.
    """
    key = self.position_key(compartment)
    units = max(self.book.position(key), ZERO)
    released = ZERO
    if units and value > 0:
      taken = self.book.take(key, min(value, units))
      released = exact_sum(share for _, _, share in taken)
      self.journal.add(event, 'holding', -released, compartment=key[0], asset=key[1])
    self.result(event, compartment, value - released)

  def opaque_link(
    self, time: datetime, link: Link, src: Event, dst: Event, a: Leg, b: Leg
  ):
    """
    Book a linked pair with a side in an opaque compartment (rules 14.2, 14.3
    and 14.13): out of one, a redemption at market value at the source's time;
    into one from a compartment that holds lots, the coins' lots leave and their
    basis carries into the position, with their acquisition dates.
    """
    if a.compartment in self.opaque:
      try:
        value = self.market(src, b)
      except PriceGap as e:
        self.gap(src, e)
        self.unbooked(src, a, 'price gap')
        self.unbooked(dst, b, 'price gap')
        return
      self.redeem(src, a.compartment, value)
      if b.compartment in self.opaque:
        self.enter(src, b.compartment, value, acquired=dst.time, origin=src.id)
      else:
        self.book_leg(src, b, value, acquired=dst.time)
      return
    self.carry_in(time, link, src, a, b)

  def carry_in(self, time: datetime, link: Link, src: Event, a: Leg, b: Leg):
    """The coins of a linked transfer into an opaque compartment carry their basis into its position (rule 14.2)."""
    asset = a.asset
    source = self.key(a)
    if asset == self.fc:
      self.journal.add(src, 'holding', a.quantity, compartment=source[0], asset=asset)
      self.enter(src, b.compartment, b.quantity, acquired=time, origin=src.id)
      return
    scope = (a.compartment, asset)
    target = self.position_key(b.compartment)
    held = max(self.book.position(source), ZERO)
    taken = self.book.take(source, min(b.quantity, held)) if held else []
    moved = exact_sum(quantity for _, quantity, _ in taken)
    cost = exact_sum(share for _, _, share in taken)
    self.scope_positions[scope] = EXACT.subtract(
      self.scope_positions.get(scope, ZERO), moved
    )
    self.bring(target, asset, exact_sum(lot.shortfall for lot, _, _ in taken))
    index = len(self.moves)
    self.journal.add(
      src, 'holding', -cost, compartment=source[0], asset=asset, ref=('move', index)
    )
    created = [
      self.book.open(
        target,
        quantity=share,
        cost=share,
        time=lot.acquired,
        event=lot.event,
        origins=lot.origins,
        exact_basis=True,
      ).id
      for lot, _, share in taken
      if share > 0
    ]
    self.journal.add(
      src, 'holding', cost, compartment=target[0], asset=target[1], ref=('move', index)
    )
    self.moves.append(
      Move(
        link=link,
        time=time,
        asset=asset,
        quantity=moved,
        cost=cost,
        lots=tuple(dict.fromkeys(created)),
      )
    )
    if moved < b.quantity:
      self.unbooked(src, a, f'only {moved} {asset} held in {a.compartment}')

  def bring(self, position: LotKey, asset: str, shortfall: Decimal):
    """
    A coin moved into a position whose lots stand at its old cost: what it had
    already lost against that cost goes with it, apart for each coin.
    """
    if shortfall:
      brought = self.carried_in.setdefault(position[1], {})
      brought[asset] = EXACT.add(brought.get(asset, ZERO), shortfall)

  def loss(self, event: Event, leg: Leg, value: Decimal):
    """An outflow lost to theft, a hack or a scam: `value`, what it cost, is an `expense` flow labelled `loss` (an exceptional loss) where a boundary crossing would post to the external account."""
    self.journal.add(
      event,
      'expense',
      value,
      compartment=leg.compartment,
      asset=leg.asset,
      label=LOSS,
      ref=('flow', len(self.flows)),
    )
    self.flows.append(
      Flow(
        event=event.id,
        time=event.time,
        asset=leg.asset,
        compartment=leg.compartment,
        quantity=leg.quantity,
        value=value,
        kind='expense',
        fee=False,
        label=LOSS,
      )
    )

  def opaque_external(self, event: Event, leg: Leg):
    """
    An unlinked transfer into or out of an opaque compartment, across the books'
    boundary: in, the position's cost grows by the leg's market value (or its
    cost when `carried`); out, a redemption at market value, an exceptional
    loss of that value when the outflow was lost to theft, a hack or a scam.
    """
    if leg.basis == 'unclassified' and leg.asset != self.fc:
      self.report(
        'unmatched_transfer',
        event.id,
        f'unlinked transfer of {leg.quantity} {leg.asset} in {leg.compartment} booked at market value',
        asset=leg.asset,
        compartment=leg.compartment,
        quantity=str(leg.quantity),
      )
    if leg.quantity > 0 and leg.basis == 'carried':
      value = leg.cost if leg.cost is not None else ZERO
    else:
      try:
        value = self.market(event, leg)
      except PriceGap as e:
        self.gap(event, e)
        self.unbooked(event, leg, 'price gap')
        return
    if lost(leg):
      self.loss(event, leg, -value)
    else:
      self.journal.add(
        event, 'external', -value, compartment=leg.compartment, asset=leg.asset
      )
    if leg.quantity > 0:
      self.enter(
        event,
        leg.compartment,
        value,
        acquired=leg.acquired or event.time,
        origin=event.id,
      )
    else:
      self.redeem(event, leg.compartment, -value)
