"""The chain screens' contracts newer than the levels' pricing, each overlaid once per change.

The levels price a ticker's chain at most once a second, and a pricing takes time; the chain
screens (push.chain) show each contract's newest values the moment Schwab sends them, built at the
stream's pace. A contract whose source (calc.math_exposure_core.overlay_sources) is the one the
levels priced it from is shown as priced. One whose stream or /quotes answer is newer is overlaid
(overlay_contract) and held here, with what it was made from, for the next build of its ticker's
screens: a stream message makes a new record (stream_spine.MessageBus) and a /quotes answer a new
entry (app.options.order_flow.state.rest_quotes), so a build between two changes overlays none.
A ticker holds only what its last build overlaid.
"""

from __future__ import annotations

import threading
from collections import defaultdict
from collections.abc import Mapping
from typing import NamedTuple

from calc.math_exposure_core import OverlaySource, overlay_contract, source_of
from option_contract import OptionContract


class Made(NamedTuple):
    """A contract overlaid with values newer than its pricing's."""

    #: the contract as the levels priced it
    priced_contract: OptionContract
    #: what it was overlaid from
    overlay_source: OverlaySource | None
    #: the record the overlay made
    overlaid_contract: OptionContract


#: ticker -> symbol -> each contract its chain screens' last build overlaid
_MADE: defaultdict[str, dict[str, Made]] = defaultdict(dict)
_lock = threading.Lock()


def newest(
    ticker: str,
    contracts: list[OptionContract],
    sources: Mapping[str, OverlaySource],
    priced_from: Mapping[str, OverlaySource],
) -> list[OptionContract]:
    """Return `ticker`'s priced `contracts` with their newest values, from `sources`.

    Each was priced from what `priced_from` holds for it (PublishedLevels.overlaid_from).
    """
    with _lock:
        last = _MADE[ticker]
    made: dict[str, Made] = {}
    out: list[OptionContract] = []
    for c in contracts:
        source = source_of(c, sources)
        if (sym := c.symbol) is None or source is source_of(c, priced_from):
            out.append(c)
            continue
        prior = last.get(sym)
        if prior is None or prior.priced_contract is not c or prior.overlay_source is not source:
            prior = Made(c, source, overlay_contract(c, source))
        made[sym] = prior
        out.append(prior.overlaid_contract)
    with _lock:
        _MADE[ticker] = made
    return out
