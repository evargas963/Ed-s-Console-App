"""Each reader's contracts with their newest values, overlaid once per change of what they read.

calc.math_exposure_core.overlay_streamed_contract_fields gives each contract its newest values:
its streamed record when its stream is held, else its /quotes answer. A reader (the pricing of a
ticker's chain; the chain screens of one expiry) asks for its contracts overlaid (overlaid), and
a contract comes back as the reader's last ask made it when its contract, its streamed record and
its /quotes answer are the same objects and its stream is held as it was then: a stream message
makes a new record (stream_spine.MessageBus), a /quotes answer a new entry
(app.options.order_flow.state.rest_quotes), a reprice new contracts. Only the others are
overlaid again, so a build between two changes overlays none. A reader holds the contracts of its
last ask alone.
"""

from __future__ import annotations

import threading

from calc.math_exposure_core import overlay_streamed_contract_fields
from option_contract import OptionContract, QuoteValues, Streamed

#: what a contract was overlaid from, and the record it made: (its contract as read, its
#: streamed record, its /quotes answer, whether its stream was held, its overlaid record)
type Made = tuple[
    OptionContract, Streamed | None, tuple[float, QuoteValues] | None, bool, OptionContract
]
#: reader -> symbol -> what its contract was overlaid from on the reader's last ask
_MADE: dict[tuple[str, ...], dict[str, Made]] = {}
_lock = threading.Lock()


def overlaid(
    reader: tuple[str, ...],
    contracts: list[OptionContract],
    streamed_by_symbol: dict[str, Streamed],
    held: set[str],
    quoted: dict[str, tuple[float, QuoteValues]],
) -> list[OptionContract]:
    """Return `contracts` with their newest values, overlaid only where an input changed.

    The arguments are overlay_streamed_contract_fields'; `reader` names whose ask this is. The
    answer is the one overlay_streamed_contract_fields gives, contract for contract, in order.
    """
    with _lock:
        last = _MADE.get(reader)
    out: list[OptionContract] = []
    changed: list[int] = []
    made: dict[str, Made] = {}
    for c in contracts:
        sym = c.symbol
        if (
            sym is not None
            and last is not None
            and (prior := last.get(sym)) is not None
            and prior[0] is c
            and prior[1] is streamed_by_symbol.get(sym)
            and prior[2] is quoted.get(sym)
            and prior[3] == (sym in held)
        ):
            out.append(prior[4])
            made[sym] = prior
        else:
            changed.append(len(out))
            out.append(c)
    if changed:
        fresh = overlay_streamed_contract_fields(
            [out[i] for i in changed], streamed_by_symbol, held, quoted
        )
        for i, record in zip(changed, fresh, strict=True):
            c, out[i] = out[i], record
            if (sym := c.symbol) is not None:
                made[sym] = (c, streamed_by_symbol.get(sym), quoted.get(sym), sym in held, record)
    with _lock:
        _MADE[reader] = made
    return out
