"""Every ticker's price-level snapshot for the market's session, as last built.

The one store of it: the bar writer and the levels loop build it (server._publish_price_levels),
every live reader reads it here (canonical_price_level_snapshot), and none computes a level. A
start holds each one the Recorder kept as last posted (hold_posted) until the first build from
the bars replaces it, as a bank opens on its posted balances and reconciles them with its journal.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from datetime import date, datetime

from calc.liquidity_value_engine import (
    HoldCounts,
    PriceLevelSnapshot,
    bars_from_candles,
    build_price_level_snapshot,
    hold_counts,
    hold_window,
    prior_session,
    snapshot_input_fingerprint,
)
from calc.micro_structure import Candle
from instrument_identity import ticker_storage_key
from time_et import Session, market_session_date, sessions

#: (ticker, session_date_iso) -> the ONE published price-level snapshot, with the fingerprint of
#: the input it was built from (calc.liquidity_value_engine.snapshot_input_fingerprint); None for
#: one a start holds as posted (hold_posted), built from no input held here
_MATERIALIZED_SNAPSHOTS: dict[
    tuple[str, str], tuple[tuple[str, str, str, int, str] | None, PriceLevelSnapshot]
] = {}
#: Guards the whole read-decide-build-write of materialize_price_level_snapshot: deciding to build
#: from a value then overwritten is a check-then-act, a race unless something serialises it.
_MATERIALIZE_LOCK = threading.Lock()
#: ticker -> its hold counts (calc.liquidity_value_engine.hold_counts), with their input itself:
#: the bars they read (hold_window), Schwab's daily candles and its /markets answers. A bar of the
#: session still open, or older than the counted sessions read, is no input: it recounts nothing.
_HOLD_COUNTS: dict[
    str, tuple[tuple[list[Candle], list[Candle], Mapping[str, Session]], HoldCounts]
] = {}
#: the counts' own lock: a count takes seconds, and the levels' builds never wait on it;
#: nor does a page, which reads the counts held without it (hold_counts_held)
_HOLD_LOCK = threading.Lock()


def materialize_price_level_snapshot(
    ticker: str,
    session_date: date,
    candles: list[Candle],
    *,
    daily: list[Candle],
    bar_source: str,
) -> PriceLevelSnapshot:
    """Build once per input; return the SAME object while the input is the same.

    Built by the calculator (calc.liquidity_value_engine.build_price_level_snapshot) from the bar
    store's Candles, normalized (bars_from_candles) only to build, and Schwab's daily candles
    (`daily`, state.bar_store), and held here, the one store of it. A new input (the bars, the
    prior session's candle or the regular hours Schwab's /markets sent changed) builds exactly
    once; every later ask with that input is a read, never a recomputation. One held as posted
    (hold_posted) has no input: the first ask builds.
    """
    tk = ticker_storage_key(ticker)
    key = (tk, session_date.isoformat())
    held = sessions()  # one set of Schwab's /markets answers for the key and the build
    prior = prior_session(daily, session_date, held)
    fingerprint = snapshot_input_fingerprint(tk, session_date, candles, bar_source, prior, held)
    # the read, the decision to build, the build and the write-back are one critical section:
    # unguarded, two concurrent callers can both see no result for this input and build two
    with _MATERIALIZE_LOCK:
        existing = _MATERIALIZED_SNAPSHOTS.get(key)
        if existing is not None and existing[0] == fingerprint:
            return existing[1]
        snap = build_price_level_snapshot(
            session_date,
            bars_from_candles(candles),
            prior=prior,
            bar_source=bar_source,
            sessions=held,
        )
        _MATERIALIZED_SNAPSHOTS[key] = (fingerprint, snap)
        return snap


def hold_posted(ticker: str, snap: PriceLevelSnapshot) -> None:
    """Hold `snap`, the ticker's snapshot as last posted, for its own session, with no input.

    A start's (server._load_posted_price_levels), before any build: the first build from the
    bars, an input of its own, replaces it (materialize_price_level_snapshot). Held for the
    session it was built for, it is read only while that is the market's session.
    """
    with _MATERIALIZE_LOCK:
        _MATERIALIZED_SNAPSHOTS[(ticker_storage_key(ticker), snap.session_date.isoformat())] = (
            None,
            snap,
        )


def posted(ticker: str, now: datetime) -> bool:
    """Tell whether the ticker's snapshot for the market's session at `now` is the posted one.

    Held at a start (hold_posted) and not yet built from the bars: until it is, the bars held
    may be part of the record the start reads back, and nothing is counted from them beside it.
    """
    held = _MATERIALIZED_SNAPSHOTS.get(
        (ticker_storage_key(ticker), market_session_date(now).isoformat())
    )
    return held is not None and held[0] is None


def materialize_hold_counts(
    ticker: str,
    candles: list[Candle],
    *,
    daily: list[Candle],
    now: datetime,
) -> HoldCounts:
    """Count once per input; return the SAME counts while the input is the same.

    The levels loop's (server._count_holds): a count takes seconds, so no page's request
    makes one.
    The counts at `now` read only the bars of the newest closed sessions (hold_window), so they
    are counted from those: a new bar of the open session, or the bar store letting go of a bar
    older than them, is a read, never a recount. Those bars, the daily candles and the sessions
    decide the counts, and are the key itself, compared as held (a Candle never changes): a
    session that closes adds its bars. The Candles are converted to bars only to count.
    """
    tk = ticker_storage_key(ticker)
    key = _hold_input(candles, daily, now)
    with _HOLD_LOCK:
        existing = _HOLD_COUNTS.get(tk)
        if existing is not None and existing[0] == key:
            return existing[1]
        counts = hold_counts(bars_from_candles(key[0]), daily, now, sessions=key[2])
        _HOLD_COUNTS[tk] = (key, counts)
        return counts


def _hold_input(
    candles: list[Candle], daily: list[Candle], now: datetime
) -> tuple[list[Candle], list[Candle], Mapping[str, Session]]:
    """Return the hold counts' whole input at `now`: their bars, daily candles and sessions."""
    held = sessions()  # one set of Schwab's /markets answers for the key and the count
    return hold_window(candles, daily, now, held), daily, held


def hold_counts_held(
    ticker: str,
    candles: list[Candle],
    *,
    daily: list[Candle],
    now: datetime,
) -> HoldCounts | None:
    """Return the counts held of this same input; None while they are not counted.

    A read: it counts nothing and waits on no count (materialize_hold_counts makes them).
    """
    existing = _HOLD_COUNTS.get(ticker_storage_key(ticker))
    if existing is None or existing[0] != _hold_input(candles, daily, now):
        return None
    return existing[1]


def canonical_price_level_snapshot(ticker: str, now: datetime) -> PriceLevelSnapshot | None:
    """Return the ticker's price-level snapshot for the market's session at `now`.

    The session is market_session_date's; the snapshot as its producer published it
    (server._publish_price_levels) or as a start holds it posted (hold_posted), or None when none
    is published yet. Every server surface reads this; none computes a level.
    """
    held = _MATERIALIZED_SNAPSHOTS.get(
        (ticker_storage_key(ticker), market_session_date(now).isoformat())
    )
    return None if held is None else held[1]
