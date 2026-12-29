"""
Open perpetual positions at fair value (`Policy.perp_valuation` `fair_value`).

Everything the settled basis books stays as it is. On top of it each open
position has a carrying amount in the functional currency, on the journal's
`position` account: a valuation brings it to `(size × mark − entry) × rate` and
books the change as a result, and a fill that reduces the position gives back
the share it closes. Its size, entry and settlement cash never change here, so
once a position is closed its `fair_value` flows add up to zero.

The write-downs of coins (`engine.write_downs`) are booked by the same primitive,
`remeasure`: a balance beside the cost, and the result its change is.
"""

from decimal import Decimal
from typing_extensions import Literal

from litmus.accounting.engine.core import Core
from litmus.accounting.engine.journal import RefKind
from litmus.accounting.engine.totals import EXACT, ZERO
from litmus.accounting.model import (
  Event,
  Flow,
  Mark,
  PerpPosition,
  Valuation,
  ValuedPosition,
)


class Valuations(Core):
  """Measures open positions, and books every change in what they carry."""

  def fair_value(
    self,
    event: Event,
    change: Decimal,
    *,
    compartment: str,
    instrument: str,
    settles_in: str,
    ref: tuple[RefKind, int] | None = None,
  ):
    """Book a change in a position's carrying amount."""
    self.remeasure(
      event,
      change,
      account='position',
      label='fair_value',
      compartment=compartment,
      asset=settles_in,
      instrument=instrument,
      ref=ref,
    )

  def remeasure(
    self,
    event: Event,
    change: Decimal,
    *,
    account: Literal['position', 'write_down'],
    label: Literal['fair_value', 'write_down'],
    compartment: str | None,
    asset: str,
    instrument: str | None = None,
    ref: tuple[RefKind, int] | None = None,
  ):
    """
    Book a change in what something is carried at beside its cost: `account`, kept
    per position or, without one, per asset, against `income` or `expense`, and
    the flow that restates it. No asset moves, so the flow's quantity is zero.
    """
    self.journal.add(
      event,
      account,
      change,
      compartment=compartment,
      asset=instrument or asset,
      ref=ref,
    )
    if change:
      kind = 'income' if change > 0 else 'expense'
      self.journal.add(
        event,
        kind,
        -change,
        compartment=compartment,
        asset=asset,
        label=label,
        ref=('flow', len(self.flows)),
      )
      self.flows.append(
        Flow(
          event=event.id,
          time=event.time,
          asset=asset,
          compartment=compartment,
          quantity=ZERO,
          value=abs(change),
          kind=kind,
          fee=False,
          label=label,
          instrument=instrument,
        )
      )

  def value_positions(self, valuation: Valuation):
    """
    Measure every open position at the valuation's marks. One that cannot be
    measured keeps its carrying amount and is reported; it is never taken as
    zero, and the others are still measured.
    """
    event = Event(id=valuation.id, time=valuation.time, legs=())
    marks = {(mark.instrument, mark.settles_in): mark for mark in valuation.marks}
    quoted = {mark.instrument for mark in valuation.marks}
    for position in self.perps.open_positions():
      mark = marks.get((position.instrument, position.settles_in))
      if mark is not None:
        self.value_position(event, position, mark)
      elif position.instrument in quoted:
        self.unvalued(event, position, f'its mark is not in {position.settles_in}')
      else:
        self.unvalued(event, position, 'it has no mark')

  def value_position(self, event: Event, position: PerpPosition, mark: Mark):
    """Bring one position's carrying amount to its fair value."""
    key = (position.compartment, position.instrument)
    before = self.perps.carrying.get(key, ZERO)
    carrying = (position.size * mark.price - position.entry) * mark.rate
    change = EXACT.subtract(carrying, before)
    self.perps.carry(key, change)
    self.fair_value(
      event,
      change,
      compartment=position.compartment,
      instrument=position.instrument,
      settles_in=position.settles_in,
      ref=('valued', len(self.valued)),
    )
    self.valued.append(
      ValuedPosition(
        event=event.id,
        time=event.time,
        compartment=position.compartment,
        instrument=position.instrument,
        settles_in=position.settles_in,
        size=position.size,
        entry=position.entry,
        mark=mark.price,
        source=mark.source,
        observed_at=mark.observed_at,
        rate=mark.rate,
        before=before,
        change=change,
        carrying=carrying,
      )
    )

  def unvalued(self, event: Event, position: PerpPosition, reason: str):
    """Report an open position the valuation could not measure; the run is then incomplete."""
    self.complete = False
    carrying = self.perps.carrying.get(
      (position.compartment, position.instrument), ZERO
    )
    self.report(
      'unvalued_position',
      event.id,
      f'{position.size} {position.instrument} in {position.compartment} not valued: '
      f'{reason}; it stays at a carrying amount of {carrying} {self.fc}',
      compartment=position.compartment,
      instrument=position.instrument,
      settles_in=position.settles_in,
    )
