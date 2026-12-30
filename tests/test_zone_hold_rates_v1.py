"""How often each fixed level held: liquidity_value_engine.hold_counts and the liquidity rows.

Osler (2000, Federal Reserve Bank of New York Economic Policy Review 6(2)): a touch is a 1-minute
bar reaching the level from one side, once per approach; it held when the close 15 minutes later is
still on that side; random levels counted the same way are the baseline.

Real data: Schwab's /pricehistory answers for SPY and TSLA captured 2026-10-07 (10 days of 1-minute
bars with extended hours, and daily candles;
tests/fixtures/real_pricehistory_spy_tsla_2026_10_07.json), and Schwab's /markets answers
(tests/conftest.py). The expected counts are worked out here from the raw candles, apart from the
code under test.
"""

from __future__ import annotations

import gzip
import json
import threading
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

import server
import time_et
from calc.liquidity_value_engine import (
    HOLD_MIN_TOUCHES,
    HOLD_WINDOW_SESSIONS,
    HoldCount,
    bars_from_candles,
    hold_counts,
    hold_window,
    level_touches,
    levels_start,
    touches_held,
    wilson_interval,
)
from calc.micro_structure import Candle
from push import liquidity as push_liquidity
from state import bar_store, price_level_store
from tests.feed_live_helper import price_history
from tests.shared_helpers import decimals, signed
from time_et import ET, et_date, session, sessions

#: after the 2026-10-06 close and before the 2026-10-07 open: every captured day but the 7th closed
EVENING = datetime(2026, 10, 7, 8, 0, tzinfo=ET)


def _answer(symbol: str, series: str) -> dict:
    body = price_history(symbol, series)["body"]
    return body if isinstance(body, dict) else json.loads(body)


def _candles(symbol: str, series: str) -> list[Candle]:
    return [
        Candle(c["datetime"] / 1000, c["open"], c["high"], c["low"], c["close"], c["volume"])
        for c in _answer(symbol, series)["candles"]
    ]


def _closed_days(symbol: str, now: datetime) -> dict[date, list[dict]]:
    """Each session closed at `now`: its regular-hours raw candles, oldest first, with times."""
    raw = _answer(symbol, "1m")["candles"]
    days: dict[date, list[dict]] = {}
    for c in sorted(raw, key=lambda c: c["datetime"]):
        dt = datetime.fromtimestamp(c["datetime"] / 1000, ET)
        s = session(dt.date().isoformat())
        if s is None or not s.regular_hours:
            continue
        o, cl = s.regular_hours[0][0], s.regular_hours[-1][1]
        if o <= dt < cl and cl <= now:
            days.setdefault(dt.date(), []).append({**c, "dt": dt})
    return days


def _baseline(
    days: dict[date, list[dict]], d: date, minutes: int, after_open: int
) -> tuple[int, int]:
    """(touches, holds) on session `d` of Osler's random levels, by the same rule.

    From `after_open` minutes after the open, as the level they stand beside is counted. 100
    levels evenly spaced (each in the middle of its 1/100 slice) over the open +- the largest
    open-to-high or open-to-low move of a session of the same month.
    """
    o = days[d][0]["open"]
    half = max(
        max(
            max(b["high"] for b in rth) - rth[0]["open"],
            rth[0]["open"] - min(b["low"] for b in rth),
        )
        for e, rth in days.items()
        if (e.year, e.month) == (d.year, d.month)
    )
    start = days[d][0]["dt"] + timedelta(minutes=after_open)
    found = [
        _one_day(days[d], o - half + half * (2 * k + 1) / 100, start, minutes) for k in range(100)
    ]
    return sum(t for t, _h in found), sum(h for _t, h in found)


def _expected(symbol: str, level_of, minutes: int, after_open: int = 0) -> HoldCount:
    """Count a level over the closed sessions, from the raw candles by the stated rule.

    Its baseline is counted over the sessions the level existed, from the level's own start.
    """
    days = _closed_days(symbol, EVENING)
    found = [
        (
            *_one_day(rth, level, rth[0]["dt"] + timedelta(minutes=after_open), minutes),
            *_baseline(days, d, minutes, after_open),
        )
        for d, rth in days.items()
        if (level := level_of(d, rth)) is not None
    ]
    return HoldCount(*(sum(row[i] for row in found) for i in range(4)))


def _one_day(rth: list[dict], level: float, start: datetime, minutes: int) -> tuple[int, int]:
    close_at = {b["dt"]: b["close"] for b in rth}
    touches = holds = 0
    armed = True
    for prev, bar in zip(rth, rth[1:], strict=False):
        if not bar["low"] <= level <= bar["high"]:
            armed = True
        elif bar["dt"] < start or not armed:
            armed = False
        elif prev["close"] != level:
            armed = False
            side = 1 if prev["close"] > level else -1
            later = bar["dt"] + timedelta(minutes=minutes)
            if later in close_at:
                touches += 1
                holds += (close_at[later] - level) * side > 0
    return touches, holds


def _prior_daily(symbol: str, d: date, field: str) -> float | None:
    before = [c for c in _answer(symbol, "1d")["candles"] if et_date(c["datetime"] / 1000) < d]
    return max(before, key=lambda c: c["datetime"])[field] if before else None


def _first_15_high(_d: date, rth: list[dict]) -> float:
    return max(b["high"] for b in rth if b["dt"] < rth[0]["dt"] + timedelta(minutes=15))


@pytest.mark.parametrize("symbol", ["SPY", "TSLA"])
@pytest.mark.parametrize("minutes", [15, 30])
def test_each_level_touch_and_hold_is_counted_by_the_stated_rule(symbol, minutes):
    got = hold_counts(
        bars_from_candles(_candles(symbol, "1m")),
        _candles(symbol, "1d"),
        EVENING,
        sessions=sessions(),
    )
    for lid, field in (("PDH", "high"), ("PDL", "low"), ("PDC", "close")):
        want = _expected(symbol, lambda d, _r, f=field: _prior_daily(symbol, d, f), minutes)
        assert got.counts_by_level[lid][minutes] == want, lid
    want = _expected(symbol, _first_15_high, minutes, after_open=15)
    assert got.counts_by_level["ORB_HIGH"][minutes] == want
    assert got.sessions_counted == len(_closed_days(symbol, EVENING)), (
        "every closed session counted"
    )
    for lid, by in got.counts_by_level.items():
        c = by[minutes]
        assert 0 <= c.holds <= c.touches and 0 <= c.baseline_holds <= c.baseline_touches, lid


@pytest.mark.parametrize("symbol", ["SPY", "TSLA"])
def test_a_level_at_each_price_a_bar_closed_at_is_counted_by_the_stated_rule(symbol):
    """Every closed session, every price one of its bars closed at as the level, 15 minutes.

    Such a level is met exactly: a bar before a touch closing on it is on neither side (no
    touch), and a close on it 15 minutes later is not on the side it came from (no hold).
    INDUCED: each session again with its 12:00 bar missing, as for a minute Schwab sends no bar
    for (no trade in it): a touch with no bar 15 minutes later is not counted, and the session's
    later touches still are.
    """
    by_time = {b[0]: b for b in bars_from_candles(_candles(symbol, "1m"))}
    for rth in _closed_days(symbol, EVENING).values():
        noon = rth[0]["dt"].replace(hour=12, minute=0)
        for tape in (rth, [b for b in rth if b["dt"] != noon]):
            bars = [by_time[b["dt"]] for b in tape]
            for level in sorted({b["close"] for b in tape}):
                alone = level_touches(bars, [level], tape[0]["dt"])[level]
                got = touches_held(alone, level, dict(bars), 15)
                assert got == _one_day(tape, level, tape[0]["dt"], 15), (tape[0]["dt"], level)


@pytest.mark.parametrize("symbol", ["SPY", "TSLA"])
def test_a_sessions_levels_read_together_are_each_counted_by_the_stated_rule(symbol):
    """Every closed session, every price one of its bars closed at, read through it together.

    The hold counts read a session's levels together, a bar reading only the levels its range
    holds (level_touches), from the open and from 15 minutes after it, and count each touch at
    15 and at 30 minutes (touches_held): each level's count is the stated rule's for it alone,
    a level a bar before a touch closed on and one a bar touched before the start among them.
    """
    by_time = {b[0]: b for b in bars_from_candles(_candles(symbol, "1m"))}
    for rth in _closed_days(symbol, EVENING).values():
        bars = [by_time[b["dt"]] for b in rth]
        levels = sorted({b["close"] for b in rth})
        for after_open in (0, 15):
            start = rth[0]["dt"] + timedelta(minutes=after_open)
            together = level_touches(bars, levels, start)
            assert list(together) == levels
            for minutes in (15, 30):
                for level in levels:
                    got = touches_held(together[level], level, dict(bars), minutes)
                    assert got == _one_day(rth, level, start, minutes), (start, level, minutes)


def test_a_session_still_open_is_not_counted():
    """At 12:00 ET on 2026-10-07 that day's session is open: the counts are the evening's."""
    bars, daily = bars_from_candles(_candles("SPY", "1m")), _candles("SPY", "1d")
    held = sessions()
    noon = datetime(2026, 10, 7, 12, 0, tzinfo=ET)
    assert hold_counts(bars, daily, noon, sessions=held) == hold_counts(
        bars, daily, EVENING, sessions=held
    )


def test_a_session_closing_at_now_is_counted_and_its_bars_are_read_to_its_close():
    """At 16:00 ET on 2026-10-06, that session's regular close: it is closed, so it is counted.

    The bars read are each one before that close: the bar of 16:00 itself is not. They begin at
    the oldest counted session's level start: no bar older is read.
    """
    candles, daily = _candles("SPY", "1m"), _candles("SPY", "1d")
    bars = bars_from_candles(candles)
    held = sessions()
    monday = session("2026-10-06")
    assert monday is not None, "Schwab's /markets answer for 2026-10-06 is held"
    close = monday.regular_hours[-1][1]
    assert any(at == close for at, _c in bars), "no bar at the close: the check would be vacuous"
    oldest = sorted(_closed_days("SPY", close))[-HOLD_WINDOW_SESSIONS:][0]
    start = levels_start(daily, oldest, held).timestamp()
    assert hold_window(candles, daily, close, held) == [
        c for c in candles if start <= c.bar_start_ts < close.timestamp()
    ]
    # before the first regular close Schwab's /markets answers hold, no session is closed: no bar
    first = min(s.regular_hours[-1][1] for s in held.values() if s.regular_hours)
    assert hold_window(candles, daily, first - timedelta(minutes=1), held) == []
    assert hold_counts(bars, daily, close, sessions=held) == hold_counts(
        bars, daily, EVENING, sessions=held
    )


def test_the_counts_are_counted_once_per_input_and_a_bar_of_the_open_session_is_no_input():
    """The panel is sent on every new bar; the counts read only closed sessions' bars.

    A bar of the session still open returns the very counts already counted (no recount); a
    changed bar of a closed session is a new input and is counted again.
    """
    candles, daily = _candles("SPY", "1m"), _candles("SPY", "1d")
    bars = bars_from_candles(candles)
    held = sessions()
    newest = max(at for at, _c in bars).date()  # the capture's last day, open at its noon
    noon = datetime(newest.year, newest.month, newest.day, 12, 0, tzinfo=ET)
    cut = noon.timestamp()
    before = [c for c in candles if c.bar_start_ts < cut]
    to_noon = [c for c in candles if c.bar_start_ts <= cut]
    assert len(before) + 1 == len(to_noon), "its noon bar"
    tk = "ZZHOLDONCE"
    try:
        first = price_level_store.materialize_hold_counts(tk, before, daily=daily, now=noon)
        assert first == hold_counts(bars, daily, noon, sessions=held)
        later = noon + timedelta(minutes=1)
        again = price_level_store.materialize_hold_counts(tk, to_noon, daily=daily, now=later)
        assert again is first, "a bar of the open session recounts nothing"
        closed = datetime(newest.year, newest.month, newest.day, 20, 0, tzinfo=ET)
        at_close = price_level_store.materialize_hold_counts(tk, candles, daily=daily, now=closed)
        assert at_close is not first, "once the session closes its bars are counted"
        assert at_close == hold_counts(bars, daily, closed, sessions=held)
        edited = list(before)
        at = next(i for i, c in enumerate(edited) if et_date(c.bar_start_ts) < newest)
        # a closed session's bar
        edited[at] = replace(edited[at], HIGH_PRICE=edited[at].HIGH_PRICE + 50.0)
        recounted = price_level_store.materialize_hold_counts(tk, edited, daily=daily, now=later)
        assert recounted is not first
        assert recounted == hold_counts(bars_from_candles(edited), daily, later, sessions=held)
    finally:
        price_level_store._HOLD_COUNTS.pop(tk, None)


def test_an_ask_that_finds_the_counts_unchanged_reads_no_bar_through():
    """INDUCED: Schwab's captured SPY bars, each counting the reads of its fields.

    The first ask counts, converting every bar it reads. An ask with the same bars finds the
    counts unchanged: it reads only the bars its window's bisects touch, fewer reads than there
    are bars, so no bar is converted or packed to answer it.
    """
    reads = [0]

    class Counted(Candle):
        def __getattribute__(self, name: str) -> object:
            if name in (
                "bar_start_ts",
                "OPEN_PRICE",
                "HIGH_PRICE",
                "LOW_PRICE",
                "CLOSE_PRICE",
                "VOLUME",
            ):
                reads[0] += 1
            return super().__getattribute__(name)

    candles = [Counted(**c.__dict__) for c in _candles("SPY", "1m")]
    daily = _candles("SPY", "1d")
    tk = "ZZHOLDREADS"
    try:
        first = price_level_store.materialize_hold_counts(tk, candles, daily=daily, now=EVENING)
        assert reads[0] > 6 * len(candles) // 2, "the first ask converts the bars it counts"
        reads[0] = 0
        again = price_level_store.materialize_hold_counts(
            tk, list(candles), daily=daily, now=EVENING
        )
        assert again is first
        assert reads[0] < len(candles), f"{reads[0]} reads of {len(candles)} bars: a pass over them"
    finally:
        price_level_store._HOLD_COUNTS.pop(tk, None)


def test_a_bar_older_than_the_counted_sessions_read_is_no_input():
    """INDUCED: the bar store holds one more bar, a minute before every bar the counts read.

    The oldest counted session's level start (levels_start) is the oldest bar its levels read, so
    a bar before it, outside every regular session, is read by no count: the store holding it,
    or letting it go once full (BARS_KEPT), returns the very counts already counted.
    """
    candles, daily = _candles("SPY", "1m"), _candles("SPY", "1d")
    held = sessions()
    oldest = sorted(_closed_days("SPY", EVENING))[-HOLD_WINDOW_SESSIONS:][0]
    start = levels_start(daily, oldest, held).timestamp()
    older = replace(candles[0], bar_start_ts=start - 60)
    with_older = sorted([older, *candles], key=lambda c: c.bar_start_ts)
    tk = "ZZHOLDOLDER"
    try:
        first = price_level_store.materialize_hold_counts(tk, candles, daily=daily, now=EVENING)
        again = price_level_store.materialize_hold_counts(tk, with_older, daily=daily, now=EVENING)
        assert again is first, "a bar no count reads recounts nothing"
        assert first == hold_counts(bars_from_candles(candles), daily, EVENING, sessions=held)
    finally:
        price_level_store._HOLD_COUNTS.pop(tk, None)


def test_a_close_counts_one_session_and_a_later_days_candle_or_answer_counts_none():
    """SPY's 34 sessions, held under a stand-in ticker: each session is counted once.

    With the last session open, 33 are counted. Schwab's daily candle of a later date (the open
    session's own, as a refreshed daily series brings it) and its /markets answer for a later
    date are read by no count: the counts returned are the very ones held. At the last session's
    close that session alone is counted: every earlier session's counts are the very ones kept,
    and the total is the whole count's. INDUCED: the later candle and the later answer, each a
    copy of the newest held under a later date.
    """
    tk = "ZZHOLDCLOSE"
    for series, sent in _SPY_34["answers"].items():
        server._write_price_history(
            {"ticker": tk, "history_series": series, "pricehistory": sent["answer"]}
        )
    candles, daily = bar_store.bars_1m(tk, bar_store.BARS_KEPT), bar_store.series(tk, "1d")
    last = et_date(candles[-1].bar_start_ts)
    noon = datetime(last.year, last.month, last.day, 12, 0, tzinfo=ET)
    close = datetime(last.year, last.month, last.day, 20, 0, tzinfo=ET)
    try:
        first = price_level_store.materialize_hold_counts(tk, candles, daily=daily, now=noon)
        assert first.sessions_counted == 33
        later = replace(daily[-1], bar_start_ts=daily[-1].bar_start_ts + 7 * 86400)
        refreshed = price_level_store.materialize_hold_counts(
            tk, candles, daily=[*daily, later], now=noon
        )
        assert refreshed is first, "a daily candle no counted session reads counted them again"
        held = sessions()
        time_et.HELD.sessions = {**held, "2099-01-05": replace(held[max(held)], date="2099-01-05")}
        answered = price_level_store.materialize_hold_counts(tk, candles, daily=daily, now=noon)
        assert answered is first, "a /markets answer for a later date counted them again"
        kept = dict(price_level_store._HOLD_COUNTS[tk][2])
        assert len(kept) == 33
        at_close = price_level_store.materialize_hold_counts(tk, candles, daily=daily, now=close)
        days = price_level_store._HOLD_COUNTS[tk][2]
        assert at_close.sessions_counted == 34
        assert sorted(days)[:-1] == sorted(kept)
        assert sorted(days)[-1] == last
        assert all(days[d][1] is kept[d][1] for d in kept), "an earlier session was counted again"
        assert at_close == hold_counts(
            bars_from_candles(candles), daily, close, sessions=sessions()
        )
    finally:
        price_level_store._HOLD_COUNTS.pop(tk, None)


def test_ten_days_are_too_few_touches_to_show_a_rate():
    """Schwab's 10 days of minute bars give fewer than HOLD_MIN_TOUCHES on every level: '-'."""
    got = hold_counts(
        bars_from_candles(_candles("SPY", "1m")),
        _candles("SPY", "1d"),
        EVENING,
        sessions=sessions(),
    )
    assert all(by[15].touches < HOLD_MIN_TOUCHES for by in got.counts_by_level.values())
    pdh = got.counts_by_level["PDH"][15]
    assert push_liquidity.hold_text(pdh) == f"- ({pdh.touches} hits)"


def test_the_wilson_interval():
    """Brown, Cai & DasGupta (2001): 0 of n has a lower bound of 0; the interval holds the rate."""
    lo, hi = wilson_interval(0, 120)
    assert lo == pytest.approx(0.0, abs=1e-12) and 0 < hi < 0.04
    lo, hi = wilson_interval(72, 120)
    assert lo < 72 / 120 < hi
    # the interval worked out outside this code, to 40 digits (Python's decimal, the published
    # formula, z the normal distribution's 97.5% quantile)
    assert (lo, hi) == pytest.approx((0.5105602479246307, 0.6832359187916286))


def test_the_liquidity_panel_serves_each_level_types_rate_with_its_note():
    """The console holds Schwab's 1-minute history and daily candles as the daemon pushes them."""
    for series in ("1m", "1d"):
        server._write_price_history(
            {"ticker": "SPY", "history_series": series, "pricehistory": _answer("SPY", series)}
        )
    # a page's read counts nothing (a count takes seconds): the levels loop makes the count,
    # once per input, and the read is of it
    assert push_liquidity.held_counts("SPY", EVENING) is None
    server._count_holds(["SPY"], EVENING)
    held = push_liquidity.held_counts("SPY", EVENING)
    assert held is not None, "SPY's bars are held"
    assert push_liquidity.count_holds("SPY", EVENING) is False  # counted once per input
    assert push_liquidity.held_counts("SPY", EVENING) is held
    rows = push_liquidity.hold_rates(held)
    names = [r["level"] for r in rows]
    assert names[0] == "Prior day high" and "Opening range (15 min) high" in names
    pdh = hold_counts(
        bars_from_candles(bar_store.bars_1m("SPY", bar_store.BARS_KEPT)),
        bar_store.series("SPY", "1d"),
        EVENING,
        sessions=sessions(),
    ).counts_by_level["PDH"]
    assert rows[0]["text"] == (
        push_liquidity.hold_text(pdh[15]) + " [30 min: " + push_liquidity.hold_text(pdh[30]) + "]"
    )
    note = push_liquidity.hold_note(held.sessions_counted)
    assert "Osler 2000" in note and "not a forecast" in note
    assert note.startswith(f"Sessions counted: {len(_closed_days('SPY', EVENING))}, ")


#: SPY's 1m, 1m60 and 1d answers as Schwab sent them, received 2026-11-28 (34 sessions of 1-minute
#: bars from 2026-10-12, read-only from production data/ed.db; the file names its source)
_SPY_34_FILE = "real_spy_pricehistory_34_sessions_2026_11_28.json.gz"
_SPY_34 = json.loads(
    gzip.decompress((Path(__file__).parent / "fixtures" / _SPY_34_FILE).read_bytes())
)


def test_a_level_hit_often_enough_shows_how_often_it_held_against_random_levels():
    """SPY's 34 sessions: the opening range high was hit past HOLD_MIN_TOUCHES in 15 minutes.

    Its card shows how often it held, the random levels' rate, the difference in points and the
    95% interval (Wilson), each from its counts: worked out here from hold_counts' count, the
    interval from the formula tested above. STAND-IN (named): ZZHOLD carries SPY's answers.
    """
    tk, now = "ZZHOLD", datetime(2026, 11, 28, 6, 0, tzinfo=ET)  # every session closed
    for series, sent in _SPY_34["answers"].items():
        server._write_price_history(
            {"ticker": tk, "history_series": series, "pricehistory": sent["answer"]}
        )
    counted = hold_counts(
        bars_from_candles(bar_store.bars_1m(tk, bar_store.BARS_KEPT)),
        bar_store.series(tk, "1d"),
        now,
        sessions=sessions(),
    )
    orb = counted.counts_by_level["ORB_HIGH"]
    # the sessions Schwab's 1-minute answer holds, by its own candles' dates: 34, under the 60
    days = {et_date(c["datetime"] / 1000) for c in _SPY_34["answers"]["1m60"]["answer"]["candles"]}

    def said(c: HoldCount) -> str:
        rate, base = c.holds / c.touches, c.baseline_holds / c.baseline_touches
        lo, hi = wilson_interval(c.holds, c.touches)
        return (
            f"bounced {decimals(rate, 0, 2)}% of {c.touches} hits; random {decimals(base, 0, 2)}%; "
            f"{signed((rate - base) * 100, 0)} points "
            f"(95%: {decimals(lo, 0, 2)}% to {decimals(hi, 0, 2)}%)"
        )

    assert orb[15].touches >= HOLD_MIN_TOUCHES and orb[30].touches >= HOLD_MIN_TOUCHES
    server._count_holds([tk], now)
    held = push_liquidity.held_counts(tk, now)
    assert held is not None, tk
    (row,) = [r for r in push_liquidity.hold_rates(held) if r["level"].endswith(") high")]
    assert row["text"] == f"{said(orb[15])} [30 min: {said(orb[30])}]"
    assert (
        counted.sessions_counted == held.sessions_counted == len(days) == 34 < HOLD_WINDOW_SESSIONS
    )
    assert push_liquidity.hold_note(held.sessions_counted).startswith("Sessions counted: 34, "), (
        "the note says the sessions counted, not the window's 60"
    )


def test_the_levels_loops_start_counts_the_holds_and_a_page_only_reads_them():
    """The levels loop's start counts each watchlist ticker's holds, so no page's request does.

    Through the real start (server._levels_ready) on Schwab's 34 sessions of SPY's bars, held
    under a stand-in ticker. A count takes seconds (measured 2026-12-28 on the live program: 9 s
    of a first matrix frame), so a page's read (push.liquidity.held_counts) makes none. INDUCED:
    the bar writer's read-back said at once.
    """
    # every captured session closed: the counts' input is the same at any later time, the
    # start's own clock included
    tk, after = "ZZLOOPHOLD", datetime(2026, 11, 28, 6, 0, tzinfo=ET)
    for series, sent in _SPY_34["answers"].items():
        server._write_price_history(
            {"ticker": tk, "history_series": series, "pricehistory": sent["answer"]}
        )
    said, server.SERVICES.read_back = server.SERVICES.read_back, threading.Event()
    server.SERVICES.read_back.set()
    try:
        assert push_liquidity.held_counts(tk, after) is None
        assert tk not in price_level_store._HOLD_COUNTS, "a page's read counted"
        assert server._levels_ready([tk], threading.Event()) is True
        held = push_liquidity.held_counts(tk, after)
    finally:
        server.SERVICES.read_back = said
    assert held is not None, "the levels loop's start did not count the holds"
    assert held.sessions_counted == 34
