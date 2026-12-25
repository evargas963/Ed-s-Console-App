"""Each index future's contract multiplier, as Schwab's stream sent it.

Schwab's LEVELONE_FUTURES record of a future carries FUTURE_MULTIPLIER, the dollars one index
point of one contract is worth (/ES 50, /NQ 20, /RTY 50 on 2026-12-25). It is read here, once,
from the future's current record as the bus holds it (capture.Daemon._took_future), and held for
the readers that turn a future's contracts into dollars (push.confluence). The Recorder keeps
every message, whatever is held here.
"""

from __future__ import annotations

from typing import Any

from numeric_contract import schwab_number

#: each future's multiplier as last sent; a future Schwab sent none for is not held
_multiplier: dict[str, float] = {}


def take(future: str, item: dict[str, Any]) -> None:
    """Hold `future`'s multiplier from its LEVELONE_FUTURES record `item`, when it carries one."""
    sent = schwab_number(item.get("FUTURE_MULTIPLIER"))
    if sent is not None:
        _multiplier[future] = sent


def multiplier(future: str) -> float | None:
    """Return the dollars one point of one contract of `future` is worth; None: not sent."""
    return _multiplier.get(future)


def forget() -> None:
    """Hold nothing: a program's start, and a test's."""
    _multiplier.clear()
