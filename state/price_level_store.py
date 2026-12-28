"""Every ticker's price-level snapshot for the market's session, as last built.

The one store of it: the bar writer and the levels loop build it (server._publish_price_levels),
every live reader reads it here (canonical_price_level_snapshot), and none computes a level. A
start holds each one the Recorder kept as last posted (hold_posted) until the first build from
the bars replaces it, as a bank opens on its posted balances and reconciles them with its journal.
"""

from __future__ import annotations

import threading
from bisect import bisect_left
from collections.abc import Mapping
from datetime import date, datetime

from calc.liquidity_value_engine import (
    HoldCounts,
    HoldDay,
    PriceLevelSnapshot,
    bars_from_candles,
    build_price_level_snapshot,
    day_bars,
    day_hold_counts,
    hold_days,
    hold_input,
    prior_session,
    snapshot_input_fingerprint,
    sum_hold_counts,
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
#: one counted session's counts with their input itself: what it reads beside its bars, and its
#: bars as the Candles held (calc.liquidity_value_engine.HoldDay, day_bars)
_DayHeld = tuple[tuple[HoldDay, list[Candle]], HoldCounts]
#: ticker -> its hold counts (calc.liquidity_value_engine.hold_counts), with their input itself
#: (hold_input: the bars, daily candles and /markets answers they read, and nothing else: a bar of
#: the session still open or older than the counted sessions read, a later day's candle or
#: answer, recounts nothing), and each counted session's own (_DayHeld): a session is counted
#: once, and again only when what it reads changes, so a close counts one session.
_HOLD_COUNTS: dict[
    str,
    tuple[
        tuple[list[Candle], list[Candle], Mapping[str, Session]],
        HoldCounts,
        dict[date, _DayHeld],
    ],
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
    older than them, is a read, never a recount. Their whole input (hold_input) decides the
    counts and is the key itself, compared as held (a Candle never changes). When it differs,
    each counted session whose own input is the one held keeps its counts and the others are
    counted (measured 2026-12-28 on the live program: counting every session again at the close
    took the five tickers 35 s of the levels loop's thread). The Candles are converted to bars
    only to find the sessions and to count one.
    """
    tk = ticker_storage_key(ticker)
    key = hold_input(candles, daily, now, sessions())
    with _HOLD_LOCK:
        kept: dict[date, _DayHeld] = {}
        existing = _HOLD_COUNTS.get(tk)
        if existing is not None:
            if existing[0] == key:
                return existing[1]
            kept = existing[2]
        days = {
            day.hold_date: _day_counted(day, key[0], kept.get(day.hold_date))
            for day in hold_days(bars_from_candles(key[0]), key[1], now, key[2])
        }
        counts = sum_hold_counts(counted for _read, counted in days.values())
        _HOLD_COUNTS[tk] = (key, counts, days)
        return counts


def _day_counted(day: HoldDay, window: list[Candle], kept: _DayHeld | None) -> _DayHeld:
    """Return one session's counts with their input: those kept of this same input, else counted."""
    lo, hi = (
        bisect_left(window, t.timestamp(), key=lambda c: c.bar_start_ts)
        for t in (day.levels_from, day.regular_window[1])
    )
    read = (day, window[lo:hi])
    if kept is not None and kept[0] == read:
        return kept
    bars = bars_from_candles(read[1])
    return read, day_hold_counts(day, day_bars(bars, day))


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
    if existing is None or existing[0] != hold_input(candles, daily, now, sessions()):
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
