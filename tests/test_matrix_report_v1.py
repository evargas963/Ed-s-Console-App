"""The Confluence matrix's report card: each call recorded as said, marked against the price.

Operator, messages 281, 282 and 307: every call is recorded when it is made, marked at the close,
forward only; the odds of a touch are judged against the plain odds by the Brier score
(docs/SOURCES.md brier-1950); the report proposes, and a row's grade is from the whole record.

Real data: SPY's regular session of Friday 2026-12-11, as tests/fixtures/
real_spy_matrix_calls_2026_12_11.json holds it: the matrix's call at each quarter hour, made by
the program's own producers from the day's record (its note says how), and the 1-minute bars
Schwab sent for the session; Schwab's /markets answer for the day. What happened is worked out
here from the raw bars (_traded, _brier), never by the code under test.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import math
import tempfile
import threading
from collections.abc import Callable, Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest

import app.options.order_flow.state as ofls
import app.options.order_flow.streaming as ofs
import live_market_plane as lmp
import server
import time_et
from app.market_data.schwab.streaming import capture
from app.options.order_flow.state import OrderFlowState
from calc.expected_move import SESSION_SHUT
from calc.level_read import CAME_BACK, FAILED, HELD, READ_VERSION, WENT_ON, ReadFollowed
from calc.matrix_report import (
    ACT_FROM_DAYS,
    BAR_LAG_SEC,
    CLOSING_SEC,
    ENDED_DOWN,
    ENDED_MISSING,
    ENDED_PENDING,
    ENDED_STALE,
    ENDED_TIED,
    ENDED_UNDETERMINED,
    ENDED_UP,
    FAMILY_CLOSE,
    FAMILY_CLOSING,
    FAMILY_NEAR,
    FAMILY_SCORES,
    FAMILY_WAY,
    FIRST_NEITHER,
    FIRST_TARGET,
    FIRST_UNTOLD,
    FIRST_WRONG,
    HOLDS_FROM,
    NEAR_SEC,
    NO_TRADES,
    SIGN_TEST_LEVEL,
    CallSheet,
    CloseWay,
    DayMark,
    DayTrades,
    Hours,
    LastNow,
    LastRow,
    NearGroup,
    NearWay,
    StrikeCall,
    Way,
    calibration,
    calls_due,
    close_outcome,
    close_ways,
    closed_right,
    closing_call,
    closing_read,
    day_mark,
    family_day,
    family_days,
    first_calls,
    first_day,
    first_of_two,
    firsts_said,
    hourly,
    judged_close,
    judged_near,
    lean_errors,
    marked,
    mean_limits,
    near_end,
    near_read,
    near_way_day,
    near_ways,
    part_out_calls,
    priced_squared_errors,
    quarterly,
    score,
    session_hours,
    session_version,
    settled,
    settled_day,
    settled_group,
    sign_test_tail,
    standing,
    strike_grades,
    strikes_of,
    touched_at,
    touches,
    verified_close,
    way_judged,
    way_right,
    way_squared_error,
    window_touch,
)
from calc.micro_structure import Candle
from calc.obligations import (
    DEALERS,
    FAMILIES,
    IMPACT_CONSTANT,
    INTO_DOWN,
    INTO_UP,
    LEVERAGED_FUNDS,
    ORDER_FLOW,
    REALIZED,
    TRADE_AGED_SEC,
    FamilyPoints,
)
from calc.read_model import MODEL_VERSION
from db import last_capture_per_day, stored_rows
from json_blob_codec import decode_json_blob
from push import confluence as push_confluence
from push import report_card as push_report_card
from push.asked import PanelAsk
from push.spot import resolve_spot
from push.verdict import LEVELS_STALE, terrain_cache_get
from state import bar_store, level_store, matrix_record_store
from stream_spine import (
    CAPTURE_STORED,
    WRITER_DEAD,
    CaptureWriter,
    HealthRegistry,
    LevelOneRecord,
    MessageBus,
    StoredFirst,
)
from tests import feed_live_helper
from tests.capture_store import store_captures
from tests.feed_live_helper import (
    ROUND_SEC,
    apply_record,
    daemon_status,
    on_the_bus,
    publish_capture,
    recorder,
)
from tests.real_chains import SPY_0DTE
from tests.shared_helpers import fixture_json, until
from tests.test_data_path_capture_whole_v1 import (
    _hold_write_lock,
    _running,
    _until_counted,
    refuse_rows,
)
from tests.test_e2e_panels_two_day_v1 import _MARKETS as E2E_MARKETS
from tests.test_e2e_panels_two_day_v1 import AMZN as E2E_AMZN
from tests.test_e2e_panels_two_day_v1 import _clear as e2e_clear
from time_et import ET

DAY = fixture_json("real_spy_matrix_calls_2026_12_11.json")
TK, DATE = DAY["ticker"], DAY["call_et_date"]
#: INDUCED: the day's calls as the model in force would stamp them (the capture's own were
#: made by earlier formulas and carry no version: RECORDED, graded apart)
RECORDED: list[CallSheet] = DAY["sheets"]
SHEETS: list[CallSheet] = [
    cast("CallSheet", {**s, "model_version": MODEL_VERSION}) for s in RECORDED
]
RAW_BARS = DAY["bars"]
BARS = [Candle(*bar) for bar in RAW_BARS]
#: the sheets the matrix said odds on: none while the amplifier at the price had no bound
SAID: list[CallSheet] = [
    s for s in SHEETS if any(c["touch_near"] is not None for c in s["strike_calls"])
]
MARKETS = fixture_json("real_schwab_markets_2026_12_11.json")["body"]
#: SPY's messages of the day that brought a field of the last trade, 09:25 to 16:05 ET: each
#: (our receive time, Schwab's time of the frame, the price, the size, the trade time), a
#: field the message did not bring None
TRADE_ROWS = fixture_json("real_spy_trade_messages_2026_12_11.json")["rows"]
#: how many trades of the day those messages make: counted from them (_trades_by_hand)
TRADES_HELD = 21909
#: Schwab's regular session of the day, 09:30 to 16:00 ET, as epoch seconds
OPENED = datetime(2026, 12, 11, 9, 30, tzinfo=ET).timestamp()
CLOSED = datetime(2026, 12, 11, 16, 0, tzinfo=ET).timestamp()
#: the session read once its last bar has come, and read an hour and a quarter before its close
OVER = Hours(OPENED, CLOSED, CLOSED + BAR_LAG_SEC)
EARLY = Hours(OPENED, CLOSED, CLOSED - 4500.0)
#: the session's last price: the close of its last bar, the bars after the close not read
LAST = max(
    (bar for bar in BARS if bar.bar_start_ts < CLOSED), key=lambda b: b.bar_start_ts
).CLOSE_PRICE
#: SPY's LEVELONE_EQUITIES message at its chain capture (SPY_0DTE)
SPY_QUOTE = next(
    q
    for q in fixture_json("real_spy_tsla_quotes_at_chain_capture_2026_10_07.json")["quotes"]
    if q["ticker"] == "SPY"
)
_E2E = Path(__file__).resolve().parent / "e2e" / "fixtures" / "report_card_spy_2026_12_11.json"
#: INDUCED: the session's official close, the price of the trade Schwab timed 16:00:00.000 ET
#: that day (TRADE_ROWS). The capture holds no daily candle of the day, no
#: REGULAR_MARKET_LAST_PRICE of it and no CLOSE_PRICE of the next morning; the shape is the one
#: recorded for SPY on 2026-12-28: the last regular trade 738.64 timed 16:00:00.494 ET, Schwab's
#: closing print 738.58 timed 16:10:00.000 ET, the daily candle of the date closing at 738.58,
#: and CLOSE_PRICE 738.58 sent at 03:29:01 ET the next morning
OFFICIAL = 705.37
#: how far the last regular trade held just after the bell stood from that close, dollars
BELL_TRADE_OFF = 0.06
#: Schwab's time of that next morning's CLOSE_PRICE, 03:29:02 ET of 2026-12-12, in seconds
CLOSE_SENT = datetime(2026, 12, 12, 3, 29, 2, tzinfo=ET).timestamp()


def _way_said_at(
    sheets: Sequence[CallSheet], at: float, bars: Sequence[Candle] = BARS
) -> Way | None:
    """Return the call of a direction to the close the product issued at `at` (marked)."""
    ways = [w for w in marked(sheets, bars, OVER, NO_TRADES).ways_pending if w.call_ts == at]
    assert len(ways) <= 1
    return ways[0] if ways else None


def _hold_marked(day: DayMark, call_et_date: str, made: int = len(SHEETS)) -> None:
    """Hold `day` as the marked session of `call_et_date`, `made` calls recorded in it.

    INDUCED: Schwab's hours for 2026-12-11 stand for that date's.
    """
    ((product, equity),) = MARKETS["equity"].items()
    time_et.record_markets(
        {**MARKETS, "equity": {product: {**equity, "date": call_et_date}}},
    )
    matrix_record_store.hold_calls_made(TK, call_et_date, made)
    # INDUCED: each of those calls in a quarter hour of its own, as the levels loop makes them
    matrix_record_store.hold_quarters_called(TK, call_et_date, made)
    assert matrix_record_store.add_day(TK, {**day, "call_et_date": call_et_date}) is True


def _traded(strike: float, spot: float, start: float, end: float) -> float | None:
    """Return the start of the first raw bar in [start, end) that traded at `strike`.

    A strike at or above `spot` is reached by a bar's high, one below it by a bar's low.
    """
    for ts, _open, high, low, _close, _volume in RAW_BARS:
        if start <= ts < end and (high >= strike if strike >= spot else low <= strike):
            return ts
    return None


def _window(strike: float, spot: float, start: float, end: float) -> tuple[bool, float | None]:
    """Return (whether the raw bars tell it, the first touch) of `strike` in [start, end].

    The window's rule, by hand (docs/DATA_FLOW.md, The matrix's record): a touch is a bar
    wholly inside the window that traded at the strike (a strike at or above `spot` by its
    high, one below by its low). No touch is told only when every minute wholly inside has
    its bar and no bar that straddles an end traded there: else it is undetermined.
    """
    reached = {
        ts: (high >= strike if strike >= spot else low <= strike)
        for ts, _open, high, low, _close, _volume in RAW_BARS
    }
    minutes = [ts for ts in sorted(reached) if start <= ts and ts + 60.0 <= end]
    for ts in minutes:
        if reached[ts]:
            return True, ts
    edges = [ts for ts in reached if ts < start < ts + 60.0 or ts < end < ts + 60.0]
    due = int(end // 60.0) - int(-(-start // 60.0))
    cut = (start % 60.0 != 0.0) + (end % 60.0 != 0.0)
    told = len(minutes) == due and len(edges) == cut and not any(reached[ts] for ts in edges)
    return told, None


def _brier(pairs: list[tuple[float, bool]]) -> float:
    """Return the Brier score of (odds said in percent, whether it happened) pairs."""
    return sum((said / 100.0 - (1.0 if happened else 0.0)) ** 2 for said, happened in pairs) / len(
        pairs
    )


def _near_all() -> list[tuple]:
    """Return every call of a touch within a whole 15 minutes, with (told, first touch).

    A sheet with fewer than 15 minutes to the close made no such call: left out.
    """
    return [
        (
            sheet["call_ts"],
            call["strikePrice"],
            call["touch_near"],
            call["touch_near_baseline"],
            _window(
                call["strikePrice"],
                sheet["LAST_PRICE"],
                sheet["call_ts"],
                sheet["call_ts"] + NEAR_SEC,
            ),
        )
        for sheet in SHEETS
        if sheet["call_ts"] + NEAR_SEC <= CLOSED
        for call in sheet["strike_calls"]
        if call["touch_near"] is not None and call["touch_near_baseline"] is not None
    ]


def _near_calls() -> list[tuple]:
    """Return the calls of a touch within 15 minutes the bars tell, with the first touch."""
    return [(*call, at) for *call, (told, at) in _near_all() if told]


def test_the_days_calls_are_one_a_quarter_hour_of_schwabs_regular_session():
    """The fixture is the session whole: 26 calls, 09:30 to 15:45 ET, and bars open to close.

    With the two bars Schwab sent after the close, as the program holds them.
    """
    time_et.record_markets(MARKETS)
    held = time_et.session(DATE)
    assert held is not None
    hours = session_hours(held.regular_hours, CLOSED + BAR_LAG_SEC)
    assert hours == OVER
    assert [int((s["call_ts"] - OPENED) // NEAR_SEC) for s in SHEETS] == list(range(26))
    assert all(OPENED <= s["call_ts"] < CLOSED for s in SHEETS)
    starts = [bar[0] for bar in RAW_BARS]
    assert starts[0] == OPENED and CLOSED - 60.0 in starts
    assert [ts for ts in starts if ts >= CLOSED] == [CLOSED, CLOSED + 60.0]
    assert 0 < len(SAID) < len(SHEETS)
    assert session_hours([], CLOSED) is None  # no hours from Schwab: nothing to judge against


def test_a_call_of_a_touch_within_15_minutes_is_judged_against_its_windows_bars():
    """Each strike's call against the bars wholly inside its 15 minutes, and only those.

    A call the bars cannot tell is undetermined: counted, never judged. The last sheet has
    fewer than 15 minutes to the close: it made no such call and is not read.
    """
    judged, undetermined = judged_near(SHEETS, BARS, OVER)
    assert [
        (j.call_ts, j.strikePrice, j.said_odds, j.plain_odds, j.touch_ts) for j in judged
    ] == _near_calls()
    # the capture's calls were made on the minute: every window is whole bars, all told
    assert undetermined == len(_near_all()) - len(judged) == 0
    assert 0 < sum(j.happened for j in judged) < len(judged)  # some touched, some not
    # a touch is never read from a bar outside the window: every one lies wholly inside
    assert all(
        j.call_ts <= j.touch_ts and j.touch_ts + 60.0 <= j.call_ts + NEAR_SEC
        for j in judged
        if j.touch_ts is not None
    )


def test_a_call_the_bars_cannot_tell_is_undetermined_and_one_short_of_15_minutes_is_not_read():
    """INDUCED: the capture's calls 30 seconds later, as the live program makes them.

    The bar a window begins or ends inside holds trades of both sides of that instant: when
    it traded at the strike and no bar wholly inside did, the call is undetermined, counted
    and never judged a touch or a miss. A minute Schwab sent no bar of is the same. The
    last call, 14 minutes 30 seconds before the close, made no 15-minute call.
    """
    late: list[CallSheet] = [{**s, "call_ts": s["call_ts"] + 30.0} for s in SHEETS]
    judged, undetermined = judged_near(late, BARS, OVER)
    assert undetermined > 0 and judged
    assert late[-1]["call_ts"] + NEAR_SEC > CLOSED
    assert late[-1]["call_ts"] not in {j.call_ts for j in judged}
    told = {(j.call_ts, j.strikePrice): j.touch_ts for j in judged}
    seen = 0
    for sheet in late[:-1]:
        for call in sheet["strike_calls"]:
            if call["touch_near"] is None or call["touch_near_baseline"] is None:
                continue
            start, spot = sheet["call_ts"], sheet["LAST_PRICE"]
            known, at = _window(call["strikePrice"], spot, start, start + NEAR_SEC)
            assert ((start, call["strikePrice"]) in told) is known
            if known:
                assert told[start, call["strikePrice"]] == at
            seen += not known
    assert seen == undetermined
    # a touch is a bar wholly inside: never the bar the call was made in, nor the one the
    # window ends in
    assert all(
        j.call_ts <= j.touch_ts and j.touch_ts + 60.0 <= j.call_ts + NEAR_SEC
        for j in judged
        if j.touch_ts is not None
    )
    # a minute with no bar: the windows over it that no held bar touched are undetermined
    gap = SAID[0]["call_ts"] + 300.0
    cut = [bar for bar in BARS if bar.bar_start_ts != gap]
    whole, _none = judged_near(SAID[:1], BARS, OVER)
    holed, unknown = judged_near(SAID[:1], cut, OVER)
    assert unknown == sum(j.touch_ts is None or j.touch_ts >= gap for j in whole) > 0
    assert all(j.touch_ts is not None and j.touch_ts < gap for j in holed)
    # by the close, INDUCED: a bar that begins at the close and trades through every strike
    # (Schwab's 16:00 bar of SPY on 2026-12-15 did) is no touch of the session's
    spike = [
        Candle(b.bar_start_ts, b.OPEN_PRICE, 9e9, 0.0, b.CLOSE_PRICE, b.VOLUME)
        if b.bar_start_ts >= CLOSED
        else b
        for b in BARS
    ]
    read = hourly(SHEETS, OVER)
    assert judged_close(read, spike, OVER) == judged_close(read, BARS, OVER)
    assert judged_near(SHEETS, spike, OVER) == judged_near(SHEETS, BARS, OVER)


def test_the_score_is_the_brier_score_of_the_matrix_and_of_the_plain_odds():
    """The mean squared distance of the odds said from what happened, lower the better."""
    calls = _near_calls()
    scored = score(judged_near(SHEETS, BARS, OVER)[0])
    ours = _brier([(said, at is not None) for _ts, _k, said, _plain, at in calls])
    plain = _brier([(base, at is not None) for _ts, _k, _said, base, at in calls])
    assert scored.calls_judged == len(calls)
    assert scored.brier == pytest.approx(ours, rel=1e-12)
    assert scored.brier_baseline == pytest.approx(plain, rel=1e-12)
    assert scored.better_pct == pytest.approx(100.0 * (1.0 - ours / plain), rel=1e-12)
    assert scored.beat is (ours < plain)
    # no call judged: no score, never a 0
    none = score([])
    assert (none.calls_judged, none.brier, none.brier_baseline, none.better_pct, none.beat) == (
        0,
        None,
        None,
        None,
        None,
    )


def test_a_call_is_judged_only_once_its_window_has_passed():
    """Forward only: a window is read when its last bar has come, never before."""
    third = SAID[2]["call_ts"]
    just_before = Hours(OPENED, CLOSED, third + NEAR_SEC + BAR_LAG_SEC - 1.0)
    just_after = Hours(OPENED, CLOSED, third + NEAR_SEC + BAR_LAG_SEC)
    assert {j.call_ts for j in judged_near(SHEETS, BARS, just_before)[0]} == {
        s["call_ts"] for s in SAID[:2]
    }
    assert {j.call_ts for j in judged_near(SHEETS, BARS, just_after)[0]} == {
        s["call_ts"] for s in SAID[:3]
    }
    # before the close nothing that needs the close is judged
    so_far = marked(SHEETS, BARS, EARLY, NO_TRADES)
    assert so_far.near_judged
    assert (so_far.close_judged, so_far.touches_judged, so_far.ways_pending) == ([], [], [])
    assert day_mark(DATE, SHEETS, BARS, EARLY, NO_TRADES) is None
    assert not marked(
        SHEETS, BARS, None, NO_TRADES
    ).near_judged  # no hours from Schwab: nothing judged


def test_the_calls_by_the_close_are_the_hourly_sheets_judged_to_the_close():
    """The first sheet of each whole hour before the close, each strike against the bars to it."""
    read = hourly(SHEETS, OVER)
    # 10:00 to 15:00 ET, one an hour
    assert [int((s["call_ts"] - OPENED) // NEAR_SEC) for s in read] == [2, 6, 10, 14, 18, 22]
    judged, undetermined = judged_close(read, BARS, OVER)
    every = [
        (
            sheet["call_ts"],
            call["strikePrice"],
            _window(call["strikePrice"], sheet["LAST_PRICE"], sheet["call_ts"], CLOSED),
        )
        for sheet in read
        for call in sheet["strike_calls"]
        if call["touch_close"] is not None and call["touch_baseline"] is not None
    ]
    want = [(ts, strike, at) for ts, strike, (told, at) in every if told]
    assert [(j.call_ts, j.strikePrice, j.touch_ts) for j in judged] == want
    assert want and undetermined == len(every) - len(want)
    # the window ends at the close: a bar that begins at or after it is never a touch
    assert all(j.touch_ts < CLOSED for j in judged if j.touch_ts is not None)


def test_the_dots_of_said_against_happened_hold_every_call_once():
    """Each ten points of odds said is one dot: at its middle, the percent of its calls that hit."""
    calls = _near_calls()
    dots = calibration(judged_near(SHEETS, BARS, OVER)[0])
    assert sum(dot.dot_calls for dot in dots) == len(calls)
    for dot in dots:
        low = dot.said_pct - 5.0
        group = [
            at is not None
            for _ts, _k, said, _plain, at in calls
            if low <= said < low + 10.0 or (low == 90.0 and said == 100.0)
        ]
        assert dot.dot_calls == len(group)
        assert dot.happened_pct == pytest.approx(100.0 * sum(group) / len(group), rel=1e-12)
        # drawn larger by its calls: 4 pixels, and half the square root of them
        assert dot.dot_radius == pytest.approx(4.0 + len(group) ** 0.5 / 2.0, rel=1e-12)


def test_a_touched_strike_held_when_the_price_did_not_reach_the_next_strike_out():
    """Each strike's first touch after a call of it, and whether the next strike out traded."""
    found = touches(SHEETS, BARS, OVER)
    assert found
    assert [t.touch_ts for t in found] == sorted(t.touch_ts for t in found)
    assert len({t.strikePrice for t in found}) == len(found)  # a strike is touched once a day
    for touch in found:
        sheet = next(s for s in SHEETS if s["call_ts"] == touch.call_ts)
        assert touch.call_ts <= touch.touch_ts
        spot = sheet["LAST_PRICE"]
        assert touch.touch_ts == _traded(touch.strikePrice, spot, sheet["call_ts"], CLOSED)
        # the next strike out, away from the price: reached by the close or not
        beyond_hit = _traded(touch.strike_beyond, spot, touch.touch_ts, CLOSED)
        assert touch.strike_held is (beyond_hit is None)
        assert touch.right is ((touch.hold_if_touched >= HOLDS_FROM) == touch.strike_held)


def test_the_card_says_of_each_strike_what_the_score_counts_of_it():
    """What happened at a strike is one outcome, the score's (operator 2026-12-26).

    Every sheet of the day, and INDUCED each 30 seconds later (as the live program makes
    them): each strike's outcome is the window's rule by hand, so a strike only the minute
    of the call traded at is undetermined, never "not reached". INDUCED: the minute ten
    minutes before the close not held. The card says "not known" of every strike of its
    sheet the held bars did not touch, where the score counts the same call undetermined,
    and "not reached" of none; a touch then is judged a break by the bars held, a hold by
    none, for the minute not held may hold the break.
    """
    late: list[CallSheet] = [{**s, "call_ts": s["call_ts"] + 30.0} for s in SHEETS]
    for sheet in (*SHEETS, *late):
        by_hand = {
            k: _window(k, sheet["LAST_PRICE"], sheet["call_ts"], CLOSED) for k in strikes_of(sheet)
        }
        assert touched_at(sheet, BARS, OVER) == (
            {k: at for k, (_known, at) in by_hand.items() if at is not None},
            frozenset(k for k, (known, _at) in by_hand.items() if not known),
        )
    assert any(
        not window_touch(k, s["LAST_PRICE"], BARS, (s["call_ts"], CLOSED))[0]
        for s in late
        for k in strikes_of(s)
    )
    gap = CLOSED - 600.0
    cut = [bar for bar in BARS if bar.bar_start_ts != gap]
    _hold_the_day(cut)
    lines = push_report_card.report_card(TK, datetime.fromtimestamp(CLOSED + 180.0, ET))[
        "strike_lines"
    ]
    shown = next(s for s in SHEETS if s["call_ts"] >= CLOSED - 2 * 3600.0)
    unknown = 0
    for line in lines:
        known, at = window_touch(
            line["strikePrice"], shown["LAST_PRICE"], cut, (shown["call_ts"], CLOSED)
        )
        if known:
            assert at is not None
            assert line["touched_text"] == "yes, " + time_et.ct_dated(at, at)
            assert line["did_text"] != push_report_card.UNDETERMINED["did_text"]
        else:
            assert (line["touched_text"], line["did_text"]) == (
                "not known",
                push_report_card.UNDETERMINED["did_text"],
            )
        unknown += not known
    judged, undetermined = judged_close([shown], cut, OVER)
    odds_said = sum(
        c["touch_close"] is not None and c["touch_baseline"] is not None
        for c in shown["strike_calls"]
    )
    assert 0 < unknown < len(lines) and len(judged) + undetermined == odds_said
    assert all(j.touch_ts is not None for j in judged)
    held = [t for t in touches(SHEETS, BARS, OVER) if t.strike_held and t.touch_ts < gap]
    after_cut = {t.strikePrice: t for t in touches(SHEETS, cut, OVER)}
    assert held and not any(t.strikePrice in after_cut for t in held)
    assert all(t.touch_ts > gap for t in after_cut.values() if t.strike_held)


def test_a_call_that_recorded_its_hold_price_is_graded_against_that_price():
    """INDUCED: each call of the day given the price its hold was said against (Ed, 2026-12-14).

    A call recorded with hold_beyond is graded there, never against the next strike out: 0.40
    past each strike, away from the price, is the price the bars must reach for it to break.
    """
    recorded: list[CallSheet] = []
    for sheet in SHEETS:
        calls: list[StrikeCall] = []
        for call in sheet["strike_calls"]:
            k = call["strikePrice"]
            calls.append({**call, "hold_beyond": k + (0.40 if k >= sheet["LAST_PRICE"] else -0.40)})
        recorded.append({**sheet, "strike_calls": calls})
    found = touches(recorded, BARS, OVER)
    assert found
    for touch in found:
        sheet = next(s for s in recorded if s["call_ts"] == touch.call_ts)
        spot, k = sheet["LAST_PRICE"], touch.strikePrice
        assert touch.strike_beyond == pytest.approx(k + (0.40 if k >= spot else -0.40), abs=1e-12)
        broke = _traded(touch.strike_beyond, spot, touch.touch_ts, CLOSED)
        assert touch.strike_held is (broke is None)


def test_a_direction_is_right_when_the_price_closed_on_the_side_said():
    """The lean said at 14:00 ET against the close; the into-the-close side said at 15:30 ET.

    INDUCED: the 15:30 sheet said with each side in turn, and with none: the day's own line took
    the side the fixture holds, one of the three.
    """
    last = LAST
    at_two = next(s for s in SHEETS if s["call_ts"] >= CLOSED - 2 * 3600.0)
    lean = _way_said_at(SHEETS, at_two["call_ts"])
    if at_two["lean_up"] is None or at_two["lean_up"] == HOLDS_FROM:
        assert lean is None  # no side was said
    else:
        assert lean is not None
        assert (lean.call_ts, lean.said_up) == (at_two["call_ts"], at_two["lean_up"] > HOLDS_FROM)
        assert lean.move_after == pytest.approx(last - at_two["LAST_PRICE"], abs=1e-12)
        # issued, so pending the official close: never right or wrong by the last bar
        assert lean in marked(SHEETS, BARS, OVER, NO_TRADES).ways_pending
    at_half = next(s for s in SHEETS if s["call_ts"] >= CLOSED - CLOSING_SEC)
    assert at_half["call_ts"] < CLOSED - CLOSING_SEC + NEAR_SEC
    moved = last - at_half["LAST_PRICE"]
    assert moved != 0
    for side, up in ((INTO_UP, True), (INTO_DOWN, False)):
        said: list[CallSheet] = [
            {**s, "into_verdict_way": side} if s is at_half else s for s in SHEETS
        ]
        way = _way_said_at(said, at_half["call_ts"])
        assert way is not None
        assert (way.call_ts, way.said_up) == (at_half["call_ts"], up)
        assert way.move_after == pytest.approx(moved, abs=1e-12)
        assert way in marked(said, BARS, OVER, NO_TRADES).ways_pending
    none: list[CallSheet] = [{**s, "into_verdict_way": None} if s is at_half else s for s in SHEETS]
    assert _way_said_at(none, at_half["call_ts"]) is None
    # before the close no direction is judged
    assert marked(SHEETS, BARS, EARLY, NO_TRADES).ways_pending == []


def test_the_session_is_marked_once_it_is_over_and_its_bars_are_held():
    """A day's row of the record: its scores, its tweak numbers, each strike's calls summed."""
    day = day_mark(DATE, SHEETS, BARS, OVER, NO_TRADES)
    assert day is not None
    done = marked(SHEETS, BARS, OVER, NO_TRADES)
    assert (day["call_et_date"], day["scores_judged"], day["scores_beat"]) == (
        DATE,
        len(done.beats),
        sum(done.beats),
    )
    assert 2 <= day["scores_judged"] <= 4
    # each strike's squared errors are its calls' own, summed
    calls = [(j.strikePrice, j.said_odds, j.happened) for j in done.near_judged + done.close_judged]
    for strike in day["strike_days"]:
        own = [(said, hit) for k, said, hit in calls if k == strike["strikePrice"]]
        assert strike["calls_marked"] == len(own)
        assert strike["squared_error"] == pytest.approx(_brier(own) * len(own), rel=1e-9)
    assert sum(s["calls_marked"] for s in day["strike_days"]) == len(calls)
    # the move that happened over the move expected, over the hourly sheets
    last = LAST
    read = [(s["LAST_PRICE"], left) for s in hourly(SHEETS, OVER) if (left := s["move_left"])]
    assert day["tweaks"]["moved_ratio"] == pytest.approx(
        sum(abs(last - spot) for spot, _left in read) / sum(left for _spot, left in read),
        rel=1e-12,
    )
    # the dollars drifted to the close against the dollars the flow said, over the hourly
    # sheets: the least-squares slope through the origin (docs/SOURCES.md ols-through-origin)
    pairs = [
        (last - s["LAST_PRICE"], said) for s in hourly(SHEETS, OVER) if (said := s["drift_dollars"])
    ]
    assert len(pairs) >= 2
    assert day["tweaks"]["drift_slope"] == pytest.approx(
        sum(a * s for a, s in pairs) / sum(s * s for _a, s in pairs), rel=1e-12
    )
    # bars that begin after the open, or end before the close, mark nothing: a touch in the
    # missing bars would read as none
    late = [bar for bar in BARS if bar.bar_start_ts >= OPENED + 1800.0]
    cut = [bar for bar in BARS if bar.bar_start_ts < CLOSED - 1800.0]
    assert day_mark(DATE, SHEETS, late, OVER, NO_TRADES) is None
    assert day_mark(DATE, SHEETS, cut, OVER, NO_TRADES) is None
    assert day_mark(DATE, [], BARS, OVER, NO_TRADES) is None
    assert marked(SHEETS, late, OVER, NO_TRADES).beats == []


def test_the_drift_is_sized_when_the_flows_hourly_calls_cancel():
    """INDUCED: the hourly sheets said drifts that sum to 0, as QQQ's did on 2026-12-14.

    A ratio of the sums divides by about 0 (QQQ read ×-127.11 that day); the slope through the
    origin weighs each hour by what it said, so it stays the size of the drift per dollar said.
    """
    read = hourly(SHEETS, OVER)
    assert len(read) >= 2
    said = [0.5 if k % 2 == 0 else -0.5 for k in range(len(read))]
    if len(read) % 2:
        said[-1] = 0.0  # said nothing: the sums of what was said cancel to exactly 0
    by_ts = dict(zip((s["call_ts"] for s in read), said, strict=True))
    sheets: list[CallSheet] = [
        {**s, "drift_dollars": by_ts[s["call_ts"]]} if s["call_ts"] in by_ts else s for s in SHEETS
    ]
    day = day_mark(DATE, sheets, BARS, OVER, NO_TRADES)
    assert day is not None
    assert sum(said) == 0
    pairs = [(LAST - s["LAST_PRICE"], d) for s, d in zip(read, said, strict=True) if d]
    assert day["tweaks"]["drift_slope"] == pytest.approx(
        sum(a * d for a, d in pairs) / sum(d * d for _a, d in pairs), rel=1e-12
    )


def test_a_move_the_odds_priced_exactly_sits_inside_its_zone():
    """A move the size of one standard deviation's average reads √(2/π) ≈ 0.798, not 1.

    The mean absolute deviation of a normal variable is σ√(2/π) (docs/SOURCES.md
    normal-mean-absolute-deviation): over many days a right expected move, and a right
    amplifier, read it. Each zone is centred on it, so such a day reads OK, never Watch.
    """
    exact = (2.0 / math.pi) ** 0.5
    by_key = {key: (low, high) for _p, _t, key, _scale, low, high in push_report_card.TWEAKS}
    for key in ("moved_ratio", "stretch_ratio"):
        low, high = by_key[key]
        assert low < exact < high
        assert push_report_card._todo(key, [exact] * ACT_FROM_DAYS, low, high)[0] == "OK"
    assert by_key["moved_ratio"] == pytest.approx((0.8 * exact, 1.25 * exact), rel=1e-12)
    assert by_key["stretch_ratio"] == pytest.approx((0.85 * exact, 1.15 * exact), rel=1e-12)


def test_a_session_marked_before_the_slope_shows_no_slope():
    """INDUCED: a session the record kept before 2026-12-15, its drift a ratio of the sums.

    That number is not the slope: the size line shows "-" for it and counts it in no record.
    """
    day = day_mark(DATE, SHEETS, BARS, OVER, NO_TRADES)
    assert day is not None
    kept = {k: v for k, v in day["tweaks"].items() if k != "drift_slope"}
    older = json.loads(json.dumps({**day, "tweaks": {**kept, "drift_ratio": -127.11}}))
    _hold_marked(older, DATE)
    card = push_report_card.report_card(TK, datetime.fromtimestamp(CLOSED + 180.0, ET))
    line = next(t for t in card["tweak_lines"] if t["tweak_part"] == "Net hedging flow, size")
    assert (line["today_text"], line["record_text"], line["tweak_status"]) == (None, None, None)
    move = next(t for t in card["tweak_lines"] if t["tweak_part"] == "Expected move")
    assert move["full_days_text"] == "1"  # the same day's other numbers are counted


def test_a_line_asks_for_action_only_when_its_average_is_outside_by_more_than_chance():
    """INDUCED: a record of days' values, as no record of twenty full days is captured yet.

    The limits are the mean ± 2.093 s/√20 (docs/SOURCES.md nist-mean-confidence-limits).
    """
    spread = [0.0, 100.0] * 10
    reach = 2.093 * math.sqrt(20 * 50.0**2 / 19) / math.sqrt(20)
    assert mean_limits(spread) == pytest.approx((50.0 - reach, 50.0 + reach), rel=1e-12)
    assert mean_limits(spread[:-1]) is None

    def said(values: list[float]) -> tuple[str | None, str | None]:
        return push_report_card._todo("moved_ratio", values, 0.8, 1.25)[:2]

    # nineteen days far outside ask for nothing; the twentieth does
    assert said([2.0] * 19) == ("Proving", None)
    assert said([2.0] * 20) == ("Act", "neg")
    # too high and too low by turns: every day is outside the zone, the average is not
    assert said([0.5, 1.5] * 10) == ("OK", "pos")
    # an average outside the zone, its days so spread that chance would do it
    assert said([0.0, 3.0] * 10) == ("Watch", "warn")
    # the zone holds both its ends
    assert (said([0.8] * 20)[0], said([1.25] * 20)[0]) == ("OK", "OK")


def test_a_day_with_a_call_missing_is_partial_and_left_out_of_the_averages():
    """INDUCED: the marked day under four dates: whole, short a call, an early close, no hours.

    An early close at 13:00 ET (Schwab's on 2026-12-24) is whole with its 14 quarter hours.
    """
    day = day_mark(DATE, SHEETS, BARS, OVER, NO_TRADES)
    assert day is not None
    far: DayMark = {**day, "tweaks": {**day["tweaks"], "hold_right_pct": 0.0}}
    _hold_marked({**day, "tweaks": {**day["tweaks"], "hold_right_pct": 80.0}}, "2026-12-01")
    _hold_marked(far, "2026-12-02", made=len(SHEETS) - 1)
    assert calls_due(Hours(OPENED, OPENED + 3.5 * 3600.0, CLOSED)) == 14
    assert calls_due(OVER) == len(SHEETS)
    assert matrix_record_store.add_day(TK, {**far, "call_et_date": "2026-12-05"}) is True
    card = push_report_card.report_card(TK, datetime.fromtimestamp(CLOSED + 180.0, ET))
    line = next(t for t in card["tweak_lines"] if t["tweak_part"] == "Hold if touched")
    assert (line["record_text"], line["full_days_text"]) == ("80%", "1")
    assert line["todo_text"] == "1 of 20 full days: too few to ask for a change."
    assert "Day 1 of the record: " in card["verdict_rest_text"]
    assert card["verdict_rest_text"].endswith(" Left out: 2 partial days.")
    # a day whose calls earlier formulas made (the capture's own, no version on it) is left
    # out too, said apart from the partial ones: it grades the formulas that made its calls
    earlier = day_mark(DATE, RECORDED, BARS, OVER, NO_TRADES)
    assert earlier is not None
    _hold_marked(earlier, "2026-12-08")
    again = push_report_card.report_card(TK, datetime.fromtimestamp(CLOSED + 180.0, ET))
    assert again["verdict_rest_text"].endswith(
        " Left out: 2 partial days. Left out: 1 day not wholly of the formulas in force."
    )
    old = again["record_days"][3]
    assert old["day_tone"] == "part"
    assert old["day_hover"].endswith(
        "; not every call of it was made by the formulas in force, left out of the averages"
    )
    line = next(t for t in again["tweak_lines"] if t["tweak_part"] == "Hold if touched")
    assert (line["record_text"], line["full_days_text"]) == ("80%", "1")
    whole, short, unknown = card["record_days"][:3]
    assert whole["day_tone"] != "part"
    assert "partial" not in whole["day_hover"]
    assert (short["day_tone"], unknown["day_tone"]) == ("part", "part")
    assert short["day_hover"].endswith("; a partial day, 25 calls made, left out of the averages")
    assert unknown["day_hover"].endswith("; a partial day, 0 calls made, left out of the averages")
    # the measure of a whole day is its quarter hours with a call: said where Schwab's hours
    # for the day are held, a page records many calls a quarter hour
    assert "; a call in 25 of 26 quarter hours; a partial day, 25 calls made" in short["day_hover"]
    assert "quarter hours" not in unknown["day_hover"]


def test_a_strikes_grade_is_a_sign_test_over_the_whole_record_and_proving_from_day_one():
    """The real day marked, then INDUCED records of sessions won and lost (none is captured yet).

    The operator's rule (2026-12-13): a session is a win when the matrix's squared error beats
    the plain odds'; Working or Failing once the exact sign test passes its one-sided 5%, and
    Proving until then, from the first day.
    """
    day = day_mark(DATE, SHEETS, BARS, OVER, NO_TRADES)
    assert day is not None
    first = day["strike_days"][0]
    strike = first["strikePrice"]
    grades = strike_grades([day, day], [strike, 1.0], MODEL_VERSION)
    # a strike with no marked call yet is Proving, and says so
    assert (grades[1.0].record_grade_text, grades[1.0].record_grade_tone) == ("Proving", "")
    assert grades[1.0].record_grade_reason.startswith("0 sessions marked: ")
    graded = grades[strike]
    won = first["squared_error"] < first["squared_error_baseline"]
    lost = first["squared_error"] > first["squared_error_baseline"]
    assert (graded.record_grade_text, graded.record_grade_tone) == ("Proving", "")
    assert graded.record_grade_reason == (
        f"2 sessions marked: the matrix beat the plain odds on {2 * won}, lost on {2 * lost}. "
        "Not yet enough to tell from chance."
    )
    # one session is said as one
    (alone,) = strike_grades([day], [strike], MODEL_VERSION).values()
    assert alone.record_grade_reason.startswith("1 session marked: ")
    # a session whose calls earlier formulas made grades those formulas: counted apart,
    # never in the grade of the model in force (the capture's own day carries no version)
    earlier = day_mark(DATE, RECORDED, BARS, OVER, NO_TRADES)
    assert earlier is not None and earlier.get("model_version") is None
    assert day.get("model_version") == MODEL_VERSION
    (apart,) = strike_grades([day, earlier, earlier], [strike], MODEL_VERSION).values()
    assert apart.record_grade_reason == (
        f"1 session marked: the matrix beat the plain odds on {1 * won}, lost on {1 * lost}. "
        "Not yet enough to tell from chance. "
        "Not counted: 2 sessions not wholly of the formulas in force."
    )
    # INDUCED: a session a deploy changed the model inside (its first call made before the
    # version in force): of no one version, so in no grade of either
    mixed = day_mark(DATE, [RECORDED[0], *SHEETS[1:]], BARS, OVER, NO_TRADES)
    assert mixed is not None and mixed.get("model_version") is None
    assert session_version(SHEETS) == MODEL_VERSION
    assert session_version(RECORDED) is None
    other = cast("CallSheet", {**SHEETS[0], "model_version": "2027-01-01"})
    assert session_version([other, *SHEETS[1:]]) is None
    (left,) = strike_grades([day, mixed], [strike], MODEL_VERSION).values()
    assert left.record_grade_reason.startswith("1 session marked: ")
    assert left.record_grade_reason.endswith(
        "Not counted: 1 session not wholly of the formulas in force."
    )
    # the sign test's line, as the operator set it: 5 of 5, 7 of 8, 8 of 9, 9 of 10, 15 of 20
    passing = ((5, 5), (7, 8), (8, 9), (9, 10), (15, 20))
    assert all(sign_test_tail(wins, of) <= SIGN_TEST_LEVEL for wins, of in passing)
    short = ((4, 4), (6, 8), (7, 9), (8, 10), (14, 20))
    assert all(sign_test_tail(wins, of) > SIGN_TEST_LEVEL for wins, of in short)
    assert sign_test_tail(5, 5) == 1 / 32
    # INDUCED: five sessions the matrix won, five it lost, and four won (not yet enough)
    a_win: DayMark = {**day, "strike_days": [{**first, "squared_error": 0.0}]}
    a_loss: DayMark = {
        **day,
        "strike_days": [{**first, "squared_error": first["squared_error_baseline"] + 1.0}],
    }
    (working,) = strike_grades([a_win] * 5, [strike], MODEL_VERSION).values()
    assert (working.record_grade_text, working.record_grade_tone) == ("Working", "pos")
    assert working.record_grade_reason == (
        "5 sessions marked: the matrix beat the plain odds on 5, lost on 0."
    )
    (failing,) = strike_grades([a_loss] * 5, [strike], MODEL_VERSION).values()
    assert (failing.record_grade_text, failing.record_grade_tone) == ("Failing", "neg")
    (proving,) = strike_grades([a_win] * 4, [strike], MODEL_VERSION).values()
    assert (proving.record_grade_text, proving.record_grade_tone) == ("Proving", "")
    # a win and a loss in turn decide nothing
    (mixed,) = strike_grades([a_win, a_loss] * 5, [strike], MODEL_VERSION).values()
    assert mixed.record_grade_text == "Proving"


def test_a_sessions_scores_stand_ahead_of_the_plain_odds_behind_them_or_even():
    """INDUCED: counts of scores beaten, as one captured session holds one standing."""
    assert [standing(won, 4) for won in range(5)] == [-1, -1, 0, 1, 1]
    assert (standing(1, 1), standing(0, 1), standing(1, 2)) == (1, -1, 0)
    assert standing(0, 0) is None  # none judged: no standing
    day = day_mark(DATE, SHEETS, BARS, OVER, NO_TRADES)
    assert day is not None
    assert standing(day["scores_beat"], day["scores_judged"]) in (1, 0, -1)


NO_RECORD = "No session of the record is marked yet."


@pytest.mark.parametrize(
    ("won", "judged", "over", "lead", "tone", "scores"),
    [
        (3, 4, True, "Beat the plain odds this session", "pos", "on 3 of 4 scores."),
        (1, 4, True, "Behind the plain odds this session", "neg", "on 3 of 4 scores."),
        (2, 4, True, "Even with the plain odds this session", None, "on 2 of 4 scores each way."),
        (0, 1, False, "Behind the plain odds this session", "neg", "on 1 of 1 score so far."),
        (
            1,
            2,
            False,
            "Even with the plain odds this session",
            None,
            "on 1 of 2 scores each way so far.",
        ),
        (0, 0, False, "Not judged yet this session", None, "on any score."),
    ],
)
def test_the_verdict_counts_the_scores_of_the_side_it_names(
    won: int, judged: int, over: bool, lead: str, tone: str | None, scores: str
):
    """INDUCED: counts of scores beaten. A session behind says the scores it lost, not beat.

    A session even with the plain odds, or not judged, has no tone: None, never a colour.
    """
    assert push_report_card.verdict(won, judged, [], over) == (lead, tone, f"{scores} {NO_RECORD}")


def test_the_verdict_says_the_records_days_ahead_behind_and_even():
    """INDUCED: the marked day held under four dates, each with its own count of scores beaten."""
    day = day_mark(DATE, SHEETS, BARS, OVER, NO_TRADES)
    assert day is not None
    days: list[DayMark] = [
        {**day, "call_et_date": f"2026-12-0{n}", "scores_judged": 4, "scores_beat": won}
        for n, won in enumerate((3, 1, 0, 2), start=1)
    ]
    said = [push_report_card.verdict(3, 4, days[:n], True)[2] for n in (1, 3, 4)]
    assert said == [
        "on 3 of 4 scores. Day 1 of the record: 1 day ahead, 0 behind.",
        "on 3 of 4 scores. Day 3 of the record: 1 day ahead, 2 behind.",
        "on 3 of 4 scores. Day 4 of the record: 1 day ahead, 2 behind, 1 even.",
    ]


def _calls_stored(path: Path) -> list[tuple]:
    """Every row of matrix_calls at `path`, read as the record is read."""
    return stored_rows(
        path,
        "matrix_calls",
        "SELECT call_ts, call_et_date, ticker, call_sheet FROM matrix_calls",
    )


def _days_stored(path: Path) -> list[tuple]:
    """Every row of matrix_days at `path`, read as the record is read."""
    return stored_rows(
        path, "matrix_days", "SELECT call_et_date, ticker, marked_ts, day_mark FROM matrix_days"
    )


def _publish_spy(at: datetime) -> None:
    """Publish SPY's captured 0DTE chain (2026-10-07) at `at`, its quote at the capture live."""
    lmp.record_from_level_one_equity("SPY", SPY_QUOTE["content"], received_ts=SPY_QUOTE["ts_recv"])
    lmp.record_feed_heartbeat(
        daemon_status(
            at.timestamp(),
            schwab_socket_open=True,
            held_symbols={"LEVELONE_EQUITIES": ["SPY"]},
            chain_round_sec=ROUND_SEC,
        )
    )
    publish_capture("SPY", SPY_0DTE.chain, at.timestamp(), SPY_0DTE.spot, at.date().isoformat(), at)


def _status_with_spy(at: datetime) -> None:
    """Publish SPY's chain at `at` (_publish_spy), then run the levels loop's record step then."""
    _publish_spy(at)
    server._keep_matrix_records(at.timestamp)


def _the_last_call_stands_after_the_close(
    in_session: push_confluence.MatrixAnswer, after: datetime
) -> None:
    """Check the page at `after`, the session over: its stopped cells show the last call's.

    In the session (`in_session`) nothing is a last value. After it the page says whose values
    the stopped cells show, with that call's time and age (operator 2026-12-13: the last value,
    never a dash). This capture's call said none of them (no quote change, no look-back, no
    funds), so each stays a dash: one never said is never made up. INDUCED then: the call's
    cells given values, as no capture holds a session's stream with its calls yet; each stands
    as said, with the call's time on its hover, and the regime does not read the flow.
    """
    assert (in_session["last_values_text"], in_session["touch_near_head_text"]) == (None, None)
    closed = push_confluence.confluence_payload("SPY", None, after, "open")
    assert closed["available"] is True
    _date, sheets = matrix_record_store.calls("SPY")
    newest = sheets[-1]
    age = time_et.age_text(after.timestamp() - newest["call_ts"])
    said = f"last value, {time_et.ct_label(newest['call_ts'])} · {age} old: not live"
    assert closed["last_values_text"] == said
    assert closed["touch_near_head_text"] == push_confluence.LAST_SESSION == "Last session"
    assert all(row["touch_near"] is None for row in closed["rows"])
    assert all(row["bought_sold"] is None for row in closed["rows"])
    owed = closed["obligations"]
    assert (owed["quote_flow"], owed["price_response"], owed["into_funds_text"]) == (None,) * 3
    real_now = newest.get("last_now")
    assert real_now is not None
    real_rows = [row for c in newest["strike_calls"] if (row := c.get("last_row")) is not None]
    row_said: LastRow = {
        "touch_near": 40.0,
        "touch_near_text": "40",
        "bought_sold": 120.0,
        "bought_sold_text": "+120",
        "bought_sold_from_pct": 50.0,
        "bought_sold_width_pct": 12.0,
        "bought_sold_est": -300.0,
        "bought_sold_est_text": "-300",
        "bought_sold_est_from_pct": 20.0,
        "bought_sold_est_width_pct": 30.0,
    }
    now_said: LastNow = {
        "quote_flow": 1.5e6,
        "quote_flow_text": "+$1.50M bought",
        "quote_flow_from_pct": 50.0,
        "quote_flow_width_pct": 20.0,
        "price_response": 2.1,
        "price_response_text": "2.1× its usual",
        "into_funds_said": "must buy",
        "into_funds_text": "$660.24M",
        "into_funds_tone": "pos",
        "day_move_ratio": 1.07,
        "day_move_ratio_text": "1.07",
        "opening_straddle_said": "the 11/12/2026 757 call 2.10 + put 2.05",
    }
    # the day's move is of a session: with none open the live one is not said
    assert in_session["obligations"]["day_move_reason"] != SESSION_SHUT
    assert (owed["day_move_ratio"], owed["day_move_reason"]) == (None, SESSION_SHUT)
    assert owed["opening_straddle_said"] is None
    try:
        newest["last_now"] = now_said
        for call in newest["strike_calls"]:
            call["last_row"] = row_said
        stood = push_confluence.confluence_payload("SPY", None, after, "open")
        assert stood["available"] is True
        for row in stood["rows"]:
            assert {k: row[k] for k in row_said} == row_said
            assert row["bought_sold_reason"] == said
            # the 15-minute cell is that call's and says so; the odds by the close are
            # computed now and carry no last-value words
            assert (row["touch_near_reason"], row["touch_near_aged"]) == (said, True)
            assert row["touch_reason"] != said
            assert row["bought_sold_est_reason"] == said and row["bought_sold_hover"] is None
        shown = stood["obligations"]
        assert {k: shown[k] for k in now_said} == now_said
        assert shown["quote_flow_reason"] == shown["price_response_reason"] == said
        assert shown["into_funds_reason"] == said
        assert shown["day_move_reason"] == said
        # under another look-back the strikes' cells are not that call's: they stay a dash,
        # while the cells of the ticker itself (the flow, the funds) stand
        other = push_confluence.confluence_payload("SPY", None, after, "5")
        assert other["available"] is True
        assert all(row["touch_near"] is None for row in other["rows"])
        assert all(row["bought_sold_est"] is None for row in other["rows"])
        assert other["obligations"]["quote_flow_text"] == now_said["quote_flow_text"]
        # shown, never read: the regime, the verdict and the lean are what they were without it
        read = [k for k in shown if k.startswith(("gamma_regime", "lean", "into_verdict", "net_"))]
        assert read and {k: shown[k] for k in read} == {k: owed[k] for k in read}
    finally:
        newest["last_now"] = real_now
        for call, real_row in zip(newest["strike_calls"], real_rows, strict=True):
            call["last_row"] = real_row


def test_a_call_is_timed_when_its_own_price_is_read_not_when_the_status_began(recorded):
    """INDUCED: a clock 1 s on at each reading, as a status that keeps several tickers takes.

    The trace of 2026-12-24 (Trading/matrix_sheet_price_trace_2026_12_26_output.txt) found a
    sheet's time 1.1 to 4.1 s before the price it recorded. One reading for the whole status
    does that to every ticker but the first. The record reads the clock for the session's
    mark and again as the call is made, so the call's time, and the start of its 15 minutes,
    is the second reading: the instant its price is read.
    """
    at = SPY_0DTE.now
    readings = iter([at.timestamp(), at.timestamp() + 1.0])
    try:
        _publish_spy(at)
        server._keep_matrix_records(lambda: next(readings))
        ((call_ts, _date, _ticker, blob),) = _calls_stored(recorded)
        assert call_ts == decode_json_blob(blob)["call_ts"] == at.timestamp() + 1.0
        assert next(readings, None) is None, "two readings a ticker: the mark's, the call's"
    finally:
        _forget_spy()


def _sent_to_a_page(
    at: datetime, lookback: str = "open", tk: str = "SPY", expiry: str | None = None
) -> push_confluence.MatrixAnswer:
    """Return `tk`'s matrix as a page is sent it at `at`, the record's thread's work done after.

    The panel's own producer (push.report_card.sent_matrix), then each answer it left for the
    record recorded as the thread does it (server._keep_published's pass), here and now.
    """
    asked: PanelAsk = {"expirationDate": expiry, "lookback": lookback, "centre": None}
    answer = push_report_card.sent_matrix(tk, at, asked)
    waiting = server._published(push_report_card.every_sent(0.0))
    assert server._hold_published(server._handed(waiting)) == []
    assert answer["available"] is True
    return cast("push_confluence.MatrixAnswer", answer)


def _as_recorded(sheet: CallSheet) -> list[tuple]:
    """Return the odds a recorded call holds, strike by strike."""
    return [
        (c["strikePrice"], c["touch_close"], c["touch_near"], c["touch_baseline"])
        for c in sheet["strike_calls"]
    ]


def _as_sent(answer: push_confluence.MatrixAnswer) -> list[tuple]:
    """Return the odds a page was sent, strike by strike."""
    return [
        (r["strikePrice"], r["touch_close"], r["touch_near"], r["touch_baseline"])
        for r in answer["rows"]
    ]


def test_each_forecast_a_page_is_sent_is_the_call_recorded_and_a_refresh_is_none(recorded):
    """SPY's 0DTE chain of 2026-10-07 at 12:32:07 ET, its matrix sent to a page (guideline v1.1).

    The row the Recorder commits is the answer the page was sent, not a second run of it: the
    same strikes and odds, at the price and Schwab's time of it that answer was said at. The
    same answer sent again issues the same forecast (every number of it, at full precision,
    its near window's endpoint among them: push.report_card.issued): a refresh, no row; so does
    another look-back's, which no forecast reads. A second later the endpoint of the next 15
    minutes has moved: another call (the auditor's rule the operator sent 2026-12-27).
    INDUCED: Schwab's last price a dollar higher; the page is sent another
    forecast, and that is a second call in the same quarter hour, which still counts as one
    quarter hour called. INDUCED: the chain and quote held to 15:57:12 ET; the answer sent
    with 168 s left is recorded with that horizon and a near window of those 168 s that ends
    at the close, as sent: this capture has no model then, and why it said none by the
    close. The levels loop's status in a quarter hour that holds a call adds
    none. The report card holds each quarter hour's first call and the newest
    (state.matrix_record_store.add_call), and a start holds those again, every call counted.
    """
    at = SPY_0DTE.now
    push_report_card._said.clear()
    try:
        _publish_spy(at)
        first = _sent_to_a_page(at)
        ((call_ts, call_et_date, ticker, blob),) = _calls_stored(recorded)
        sheet = decode_json_blob(blob)
        assert (call_ts, call_et_date, ticker) == (at.timestamp(), "2026-10-07", "SPY")
        assert _as_recorded(sheet) == _as_sent(first)
        assert sheet["lean_up"] == first["obligations"]["lean_up"]
        assert sheet["LAST_PRICE"] == SPY_QUOTE["content"]["LAST_PRICE"]
        assert sheet["TRADE_TIME_MILLIS"] == SPY_QUOTE["content"]["TRADE_TIME_MILLIS"]
        assert sheet["program_commit"] == server.RUNNING_COMMIT
        # a refresh: the same forecast sent again
        again = _sent_to_a_page(at)
        assert push_report_card.issued(again) == push_report_card.issued(first)
        assert len(_calls_stored(recorded)) == 1
        # another look-back issues the same forecast: no forecast reads the look-back
        _sent_to_a_page(at, "5")
        assert len(_calls_stored(recorded)) == 1
        # a second later the next 15 minutes end a second later: another call, by its endpoint
        owed = first["obligations"]
        assert (owed["near_seconds"], owed["near_end_ts"]) == (900.0, at.timestamp() + 900.0)
        assert owed["near_window_text"] == "15 min"
        later = push_confluence.confluence_payload("SPY", None, at + timedelta(seconds=1), "open")
        assert later["available"] is True
        moved_on = cast("push_confluence.MatrixAnswer", later)
        assert moved_on["obligations"]["near_end_ts"] == at.timestamp() + 901.0
        assert push_report_card.issued(moved_on) != push_report_card.issued(first)
        # a change: the price a dollar higher two seconds after the first call
        moved = at + timedelta(seconds=2)
        higher = {**SPY_QUOTE["content"], "LAST_PRICE": SPY_QUOTE["content"]["LAST_PRICE"] + 1.0}
        lmp.record_from_level_one_equity("SPY", higher, received_ts=moved.timestamp())
        second = _sent_to_a_page(moved)
        assert push_report_card.issued(second) != push_report_card.issued(first)
        rows = _calls_stored(recorded)
        assert [row[0] for row in rows] == [at.timestamp(), moved.timestamp()]
        changed = decode_json_blob(rows[1][3])
        assert _as_recorded(changed) == _as_sent(second) != _as_sent(first)
        assert changed["LAST_PRICE"] == higher["LAST_PRICE"]
        held = matrix_record_store.calls("SPY")
        assert held == ("2026-10-07", [sheet, changed])
        assert matrix_record_store.calls_made("SPY", "2026-10-07") == 2
        assert matrix_record_store.quarters_called("SPY", "2026-10-07") == 1
        # the levels loop's status in that quarter hour adds no call
        server._keep_matrix_records((at + timedelta(minutes=5)).timestamp)
        assert len(_calls_stored(recorded)) == 2
        # inside the final 15 minutes: recorded with the seconds left, no 15-minute odds
        late = at.replace(hour=15, minute=57, second=12, microsecond=0)
        _publish_spy(late)
        closing = _sent_to_a_page(late)
        last = decode_json_blob(_calls_stored(recorded)[-1][3])
        assert len(_calls_stored(recorded)) == 3
        assert (last["call_ts"], last["horizon_sec"]) == (late.timestamp(), 168.0)
        assert last["near_seconds"] == pytest.approx(168.0, abs=1e-6)
        assert last["near_end_ts"] == late.timestamp() + last["near_seconds"]
        assert closing["obligations"]["near_window_text"] == "To close, 2m 48s"
        # held: each quarter hour's first call and the newest; `changed` is neither now
        assert matrix_record_store.calls("SPY") == ("2026-10-07", [sheet, last])
        assert matrix_record_store.calls_made("SPY", "2026-10-07") == 3
        assert _as_recorded(last) == _as_sent(closing)
        assert all(c["touch_near"] is None for c in last["strike_calls"])
        # this capture's at-the-money volatility gives no move over 168 s: said, and kept as said
        why = closing["obligations"]["lean_reason"]
        assert why is not None and f"lean_reason: {why}" in last["inputs_missing"]
        # after Schwab's regular session an answer is no call: none waits for the record, and
        # what the ticker last said stands (no line of the log each refresh)
        after = at.replace(hour=16, minute=5)
        _publish_spy(after)
        said = dict(push_report_card._said)
        _sent_to_a_page(after)
        assert len(_calls_stored(recorded)) == 3 and push_report_card._said == said
        # a start holds them again, each quarter hour counted once
        with matrix_record_store._lock:
            matrix_record_store._calls.clear()
        server._load_stored_matrix_record(recorded)
        assert matrix_record_store.calls("SPY") == ("2026-10-07", [sheet, last])
        assert matrix_record_store._made == {("SPY", "2026-10-07"): 3}
        assert matrix_record_store.quarters_called("SPY", "2026-10-07") == 2
    finally:
        push_report_card._said.clear()
        with level_store._lock:
            level_store._levels.pop("SPY", None)
        lmp._by_ticker.pop("SPY", None)


def test_a_forecast_issued_is_recorded_whatever_arrives_before_the_record_takes_it(recorded):
    """SPY's 0DTE chain of 2026-10-07 at 12:32:07 ET: two forecasts sent before either is recorded.

    INDUCED: two seconds after the first answer is sent, Schwab's last price a dollar higher
    with its trade timed then, and the page sent the answer at it; only then does the
    record's thread take them, both in one pass. Each is a row as it was issued, the first at
    the price and Schwab's time it was said at: what arrived since is no part of it (measured
    2026-12-27 with arrivals that did not wait: 393 of 800 forecasts issued were dropped as
    "not live any more" by a second look at the price, and 9 stored twice).
    """
    at = SPY_0DTE.now
    moved = at + timedelta(seconds=2)
    asked: PanelAsk = {"expirationDate": None, "lookback": "open", "centre": None}
    push_report_card._said.clear()
    try:
        _publish_spy(at)
        first = push_report_card.sent_matrix("SPY", at, asked)
        higher = {
            **SPY_QUOTE["content"],
            "LAST_PRICE": SPY_QUOTE["content"]["LAST_PRICE"] + 1.0,
            "TRADE_TIME_MILLIS": moved.timestamp() * 1000.0,
        }
        lmp.record_from_level_one_equity("SPY", higher, received_ts=moved.timestamp())
        second = push_report_card.sent_matrix("SPY", moved, asked)
        assert first["available"] is True and second["available"] is True
        assert _calls_stored(recorded) == []
        waiting = server._published(push_report_card.every_sent(0.0))
        assert [(tk, said[1]["call_ts"]) for tk, said, _sent, _first, _stored in waiting] == [
            ("SPY", at.timestamp()),
            ("SPY", moved.timestamp()),
        ]
        handed = server._handed(waiting)
        assert all(stored is not None for _tk, _said, _sent, _first, stored in handed)
        assert server._hold_published(handed) == []
        sheets = [decode_json_blob(row[3]) for row in _calls_stored(recorded)]
        assert [sheet["call_ts"] for sheet in sheets] == [at.timestamp(), moved.timestamp()]
        assert sheets[0]["LAST_PRICE"] == SPY_QUOTE["content"]["LAST_PRICE"]
        assert sheets[0]["TRADE_TIME_MILLIS"] == SPY_QUOTE["content"]["TRADE_TIME_MILLIS"]
        assert sheets[1]["LAST_PRICE"] == higher["LAST_PRICE"]
        assert _as_recorded(sheets[0]) == _as_sent(cast("push_confluence.MatrixAnswer", first))
        assert matrix_record_store.calls("SPY") == ("2026-10-07", sheets)
    finally:
        push_report_card._said.clear()
        with level_store._lock:
            level_store._levels.pop("SPY", None)
        lmp._by_ticker.pop("SPY", None)


def _printed(answer: push_confluence.MatrixAnswer) -> list[tuple]:
    """Return each strike's odds as the page prints them."""
    return [
        (r["touch_close_text"], r["touch_near_text"], r["touch_baseline_text"])
        for r in answer["rows"]
    ]


def _view_calls_stored(path: Path) -> list[tuple]:
    """Every row of matrix_view_calls at `path`, read as the record is read."""
    return stored_rows(
        path,
        "matrix_view_calls",
        "SELECT call_ts, call_et_date, ticker, call_sheet FROM matrix_view_calls",
    )


def _published_stored(path: Path, table: str) -> list[dict]:
    """Every answer a page was sent that `table` at `path` holds, oldest first."""
    read = {
        "matrix_calls": "SELECT matrix_answer FROM matrix_calls ORDER BY call_ts",
        "matrix_view_calls": "SELECT matrix_answer FROM matrix_view_calls ORDER BY call_ts",
    }
    return [decode_json_blob(answer) for (answer,) in stored_rows(path, table, read[table])]


def _as_json(answer: push_confluence.MatrixAnswer) -> dict:
    """Return `answer` as JSON holds it, which is how the record and the page hold it."""
    return json.loads(json.dumps(answer))


def test_a_forecast_changed_below_the_printed_digit_and_a_picked_expiry_are_each_recorded(
    recorded, tmp_path
):
    """AMZN's two captured days (2026-11-11, 2026-11-12), its matrix sent to a page.

    INDUCED: the instants, from 14:00:00 ET of 2026-11-12 with nothing received since the
    capture. The answer sent to a second page at one instant is one forecast: one row. A
    second later the dollars that must trade by the close have moved, and two strikes' odds
    by one path of the 4,000, less than the page prints (each printed odds the same): a
    forecast, a row. Four seconds on three strikes' odds have moved, one by a printed digit
    (each second of the day carries its time of day's variance, so the next 15 minutes' odds
    move as the window does: docs/SOURCES.md zhang-intraday-realized-volatility): another
    forecast, a row,
    the odds in it the ones sent at full precision (guideline v1.1; the outside audit of
    2026-12-27: "a distinct published probability survives rounding"). The next expiry picked
    is a forecast of its own: a row of matrix_view_calls, as sent, and none of the report
    card's, whose calls are the front expiry's.
    """
    tk = E2E_AMZN.ticker
    db = tmp_path / "captures.db"
    store_captures(db, tk, E2E_AMZN.captures)
    captures = last_capture_per_day(db, tk, 2)
    done = max(c.sent_at for c in captures[0].capture_contracts if c.sent_at is not None)
    now = datetime.fromtimestamp(max(captures[0].chain_began_ts, done), ET)
    at = now.replace(hour=14, minute=0, second=0, microsecond=0)
    # INDUCED: the daemon's round reported as long as the chain is old when the page is sent
    # it, so the levels are live then (a matrix said on a chain that is not is no call:
    # push.report_card.call_session); no number of the matrix reads the round
    round_sec = (at - now).total_seconds()
    held = time_et.HELD.sessions
    time_et.HELD.sessions = {}
    e2e_clear(tk)
    push_report_card._said.clear()
    try:
        for answer in E2E_MARKETS:
            time_et.record_markets(answer)
        quote = E2E_AMZN.quote["content"]
        lmp.record_from_level_one_equity(tk, quote, received_ts=E2E_AMZN.quote["ts_recv"])
        lmp.record_from_level_one_equity(
            tk,
            {**quote, "TRADE_TIME_MILLIS": at.timestamp() * 1000.0 - 50.0},
            received_ts=at.timestamp(),
        )
        lmp.record_feed_heartbeat(
            daemon_status(
                at.timestamp(),
                schwab_socket_open=True,
                held_symbols={
                    "LEVELONE_EQUITIES": [tk],
                    **{venue: [tk] for venue in E2E_AMZN.venues},
                },
                chain_round_sec=round_sec,
            )
        )
        # the bar writer's own entry: Schwab's price histories, then the day's streamed bars
        server._write_streamed_bars(
            [
                (
                    f"pricehistory.{tk}.{row['history_series']}",
                    {
                        "src": row["src"],
                        "ticker": tk,
                        "history_series": row["history_series"],
                        "ts_recv": row["ts_recv"],
                        "pricehistory": row["pricehistory"],
                    },
                )
                for row in E2E_AMZN.desk["pricehistory"]
            ]
            + [(f"bar1m.{row['key']}", row) for row in E2E_AMZN.desk["bars"]],
            now,
        )
        server._publish_levels(tk, captures=captures, now=now)
        first = _sent_to_a_page(at, tk=tk)
        _sent_to_a_page(at, tk=tk)  # a second page, the same instant
        assert len(_calls_stored(recorded)) == 1
        # a second later a driver has moved, and two strikes' odds by less than is printed
        driver = _sent_to_a_page(at + timedelta(seconds=1), tk=tk)
        assert _printed(driver) == _printed(first)
        sooner = zip(_as_sent(first), _as_sent(driver), strict=True)
        assert [(was, now) for was, now in sooner if was != now] == [
            ((270.0, 74.425, 42.45, 73.525), (270.0, 74.45, 42.475, 73.525)),
            ((267.5, 24.05, 0.725, 23.375), (267.5, 24.05, 0.725, 23.35)),
        ]
        assert driver["obligations"]["by_close"] != first["obligations"]["by_close"]
        rows = _calls_stored(recorded)
        assert [row[0] for row in rows] == [at.timestamp(), at.timestamp() + 1.0]
        assert decode_json_blob(rows[1][3])["by_close"] == driver["obligations"]["by_close"]
        # four seconds on, strike 270's odds within 15 minutes are 42.5, from 42.45: 43% from 42%
        lmp.record_feed_heartbeat(
            daemon_status(
                at.timestamp() + 4.0,
                schwab_socket_open=True,
                held_symbols={"LEVELONE_EQUITIES": [tk]},
                chain_round_sec=round_sec,
            )
        )
        again = _sent_to_a_page(at + timedelta(seconds=4), tk=tk)
        moved = [(was, now) for was, now in zip(_as_sent(first), _as_sent(again)) if was != now]
        assert moved == [
            ((272.5, 5.6, 0.0, 5.3), (272.5, 5.6, 0.0, 5.325)),
            ((270.0, 74.425, 42.45, 73.525), (270.0, 74.425, 42.5, 73.525)),
            ((267.5, 24.05, 0.725, 23.375), (267.5, 24.05, 0.725, 23.35)),
        ]
        reprinted = zip(_printed(first), _printed(again), strict=True)
        assert [(was, now) for was, now in reprinted if was != now] == [
            (("74", "42", "74"), ("74", "43", "74"))
        ]
        rows = _calls_stored(recorded)
        assert [row[0] - at.timestamp() for row in rows] == [0.0, 1.0, 4.0]
        assert _as_recorded(decode_json_blob(rows[2][3])) == _as_sent(again)
        # each row holds the answer the page was sent, whole: the target's odds, the book
        assert _published_stored(recorded, "matrix_calls") == [
            _as_json(first),
            _as_json(driver),
            _as_json(again),
        ]
        owed = first["obligations"]
        assert owed["target_odds"] is not None
        # INDUCED: one value of the answer another, as the outside audit of 2026-12-27 changed
        # them (the target's odds to 55%, the stock trades' dollars, the levels' reads): each
        # is another forecast; the age of the chain alone is the same one
        for part, key, value in (
            ("obligations", "target_odds", 55.0),
            ("obligations", "book_hit_dollars", 1.0),
            (None, "level_reads_reason", "INDUCED"),
        ):
            other = (
                {**first, key: value}
                if part is None
                else {**first, part: {**first[part], key: value}}
            )
            assert push_report_card.issued(cast("push_confluence.MatrixAnswer", other)) != (
                push_report_card.issued(first)
            ), key
        # INDUCED: every word that states an age another, as a second later says them with a
        # book and a trade held: the same forecast
        aged = cast(
            "push_confluence.MatrixAnswer",
            {
                **first,
                "status_text": "INDUCED",
                "obligations": {
                    **owed,
                    "book_age_text": "5s",
                    "book_text": "INDUCED · Schwab's book 5s old",
                    "agree": [{**part, "agree_amount_text": "5s old"} for part in owed["agree"]],
                },
                "rows": [
                    {
                        **row,
                        "option_book_hover": "INDUCED 5s old",
                        "traded_now_age_text": "5s",
                    }
                    for row in first["rows"]
                ],
            },
        )
        assert aged != first
        assert push_report_card.issued(aged) == push_report_card.issued(first)
        # the next expiry, picked: its own record, beside the report card's
        later = push_report_card.expiry_after(tk, first["expirationDate"])
        assert later is not None
        picked = _sent_to_a_page(at + timedelta(seconds=4), tk=tk, expiry=later)
        _sent_to_a_page(at + timedelta(seconds=4), tk=tk, expiry=later)
        assert picked["expirationDate"] == later != first["expirationDate"]
        assert len(_calls_stored(recorded)) == 3
        ((call_ts, call_et_date, ticker, blob),) = _view_calls_stored(recorded)
        assert (call_ts, call_et_date, ticker) == (at.timestamp() + 4.0, "2026-11-12", tk)
        kept = decode_json_blob(blob)
        assert kept["expirationDate"] == later
        assert _as_recorded(kept) == _as_sent(picked)
        assert _published_stored(recorded, "matrix_view_calls") == [_as_json(picked)]
        _day, sheets = matrix_record_store.calls(tk)
        assert {sheet["expirationDate"] for sheet in sheets} == {first["expirationDate"]}
    finally:
        time_et.HELD.sessions = held
        push_report_card._said.clear()
        e2e_clear(tk)


def test_the_newest_forecast_sent_waits_for_a_newer_one_before_its_call_is_made():
    """SPY's 0DTE chain of 2026-10-07 at 12:32:07 ET: two forecasts sent, two seconds apart.

    INDUCED: the second, at a last price a dollar higher. The first was followed by a newer
    answer of its view: its call is made at once, as one no page reads once the session is over.
    The second is the newest and waits: it is made as the last (the call that keeps the next
    expiry's strikes: tests/test_matrix_closed_market_v1.py) once an answer is said
    NEWEST_WAITS_SEC after it (INDUCED: the second again, as another ticker's, said then), or
    when none was sent for that long or the program stops (`every`). Both are the calls they
    always were.
    """
    at = SPY_0DTE.now
    moved = at + timedelta(seconds=2)
    asked: PanelAsk = {"expirationDate": None, "lookback": "open", "centre": None}
    push_report_card._said.clear()
    try:
        _publish_spy(at)
        push_report_card.sent_matrix("SPY", at, asked)
        higher = {
            **SPY_QUOTE["content"],
            "LAST_PRICE": SPY_QUOTE["content"]["LAST_PRICE"] + 1.0,
            "TRADE_TIME_MILLIS": moved.timestamp() * 1000.0,
        }
        lmp.record_from_level_one_equity("SPY", higher, received_ts=moved.timestamp())
        push_report_card.sent_matrix("SPY", moved, asked)
        first, second = push_report_card.every_sent(0.0)
        sent = [first, second]
        assert push_report_card.answers_due(sent, every=False) == ([first], [], [second])
        assert push_report_card.answers_due(sent, every=True) == ([first], [second], [])
        waited = moved + timedelta(seconds=push_report_card.NEWEST_WAITS_SEC)
        soon: push_report_card.Sent = ("ZZOTHER", waited - timedelta(seconds=1), *second[2:])
        later: push_report_card.Sent = ("ZZOTHER", waited, *second[2:])
        assert push_report_card.answers_due([*sent, soon], every=False) == (
            [first],
            [],
            [second, soon],
        )
        assert push_report_card.answers_due([*sent, later], every=False) == (
            [first],
            [second],
            [later],
        )
        calls = server._published([first], followed=True) + server._published([second])
        assert [(tk, said[1]["call_ts"]) for tk, said, _sent, _first, _stored in calls] == [
            ("SPY", at.timestamp()),
            ("SPY", moved.timestamp()),
        ]
        assert calls[0] == server._published([first])[0]
    finally:
        push_report_card._said.clear()
        with level_store._lock:
            level_store._levels.pop("SPY", None)
        lmp._by_ticker.pop("SPY", None)


def test_the_records_thread_records_a_followed_forecast_at_once_and_the_newest_after_its_wait(
    recorded,
):
    """SPY's 0DTE chain of 2026-10-07 at 12:32:07 ET: two forecasts sent, the record's thread run.

    INDUCED: the second at a last price a dollar higher, and nothing sent after it. The first,
    followed by the second, is a row as soon as the Recorder commits it, while the second still
    waits for a newer answer; with none sent for NEWEST_WAITS_SEC the second is a row too, as
    issued, and neither is recorded twice.
    """
    at = SPY_0DTE.now
    moved = at + timedelta(seconds=2)
    asked: PanelAsk = {"expirationDate": None, "lookback": "open", "centre": None}
    stop = threading.Event()
    thread = threading.Thread(target=server._keep_published, args=(stop,))
    push_report_card._said.clear()
    try:
        _publish_spy(at)
        push_report_card.sent_matrix("SPY", at, asked)
        higher = {
            **SPY_QUOTE["content"],
            "LAST_PRICE": SPY_QUOTE["content"]["LAST_PRICE"] + 1.0,
            "TRADE_TIME_MILLIS": moved.timestamp() * 1000.0,
        }
        lmp.record_from_level_one_equity("SPY", higher, received_ts=moved.timestamp())
        push_report_card.sent_matrix("SPY", moved, asked)
        thread.start()
        for _ in range(200):
            if _calls_stored(recorded):
                break
            stop.wait(0.05)
        assert [row[0] for row in _calls_stored(recorded)] == [at.timestamp()]
        for _ in range(400):
            if len(_calls_stored(recorded)) > 1:
                break
            stop.wait(0.05)
        stop.set()
        thread.join(30)
        assert [row[0] for row in _calls_stored(recorded)] == [at.timestamp(), moved.timestamp()]
    finally:
        stop.set()
        thread.join(30)
        server._published_waiting.clear()
        push_report_card._said.clear()
        with level_store._lock:
            level_store._levels.pop("SPY", None)
        lmp._by_ticker.pop("SPY", None)


def test_a_forecast_no_one_took_before_the_stop_is_handed_to_the_recorder_once(recorded):
    """SPY's 0DTE chain of 2026-10-07 at 12:32:07 ET: two forecasts sent, then the stop.

    INDUCED: the record's thread is run with its stop already set, as a stop that comes
    before it takes what a page was sent. It hands the Recorder both before it ends, the
    Recorder writes what it holds, and each is one row, as issued, with the answer sent; run
    again, as a second stop would, it hands nothing twice (the outside audit of 2026-12-27:
    "an issued forecast still in that queue at shutdown can also be lost").
    """
    at = SPY_0DTE.now
    moved = at + timedelta(seconds=2)
    asked: PanelAsk = {"expirationDate": None, "lookback": "open", "centre": None}
    stop = threading.Event()
    stop.set()
    push_report_card._said.clear()
    try:
        _publish_spy(at)
        first = push_report_card.sent_matrix("SPY", at, asked)
        higher = {
            **SPY_QUOTE["content"],
            "LAST_PRICE": SPY_QUOTE["content"]["LAST_PRICE"] + 1.0,
            "TRADE_TIME_MILLIS": moved.timestamp() * 1000.0,
        }
        lmp.record_from_level_one_equity("SPY", higher, received_ts=moved.timestamp())
        second = push_report_card.sent_matrix("SPY", moved, asked)
        assert first["available"] is True and second["available"] is True
        assert _calls_stored(recorded) == []
        server._keep_published(stop)
        handed = server._published_waiting[:]
        assert [stored is not None and stored.outcome(10.0) for *_call, stored in handed] == [
            CAPTURE_STORED,
            CAPTURE_STORED,
        ]
        server._keep_published(stop)
        assert [row[0] for row in _calls_stored(recorded)] == [at.timestamp(), moved.timestamp()]
        assert _published_stored(recorded, "matrix_calls") == [
            _as_json(cast("push_confluence.MatrixAnswer", first)),
            _as_json(cast("push_confluence.MatrixAnswer", second)),
        ]
    finally:
        server._published_waiting.clear()
        push_report_card._said.clear()
        with level_store._lock:
            level_store._levels.pop("SPY", None)
        lmp._by_ticker.pop("SPY", None)


def test_the_scores_read_one_call_a_quarter_hour_however_many_a_page_recorded():
    """A page records every forecast it is sent; the scores read each quarter hour's first.

    INDUCED: after each recorded sheet, two more of the same quarter hour 40 s and 80 s later,
    as a page's forecasts are, each at another price (a cent higher). The session's scores,
    its mark and its tweak list are those of the recorded sheets alone.
    """
    busy: list[CallSheet] = []
    for sheet in SHEETS:
        busy.append(sheet)
        for later in (40.0, 80.0):
            extra: CallSheet = {
                **sheet,
                "call_ts": sheet["call_ts"] + later,
                "LAST_PRICE": sheet["LAST_PRICE"] + 0.01,
            }
            busy.append(extra)
    assert len(busy) == 3 * len(SHEETS) and quarterly(busy) == SHEETS
    assert marked(busy, BARS, OVER, NO_TRADES) == marked(SHEETS, BARS, OVER, NO_TRADES)
    assert day_mark(DATE, busy, BARS, OVER, NO_TRADES) == day_mark(
        DATE, SHEETS, BARS, OVER, NO_TRADES
    )


def test_the_first_status_of_each_quarter_hour_is_recorded_as_said_once(recorded):
    """SPY's 0DTE chain of 2026-10-07 published at 12:32:07 ET, in Schwab's regular session.

    The levels loop's status then makes the call: what the matrix's first view says, at Schwab's
    last price, kept whole by the Recorder; a status later in the same quarter hour records
    nothing, the next quarter hour's records the next, one after the close records none; a start
    holds them again. The publication alone records nothing: the record is the loop's.
    """
    at = SPY_0DTE.now
    try:
        _publish_spy(at)
        assert (_calls_stored(recorded), matrix_record_store.calls("SPY")) == ([], (None, []))
        server._keep_matrix_records(at.timestamp)
        ((call_ts, call_et_date, ticker, blob),) = _calls_stored(recorded)
        sheet = decode_json_blob(blob)
        assert (call_ts, call_et_date, ticker) == (at.timestamp(), "2026-10-07", "SPY")
        assert sheet["call_ts"] == at.timestamp()
        assert sheet["LAST_PRICE"] == SPY_QUOTE["content"]["LAST_PRICE"]
        said = push_confluence.confluence_payload("SPY", None, at, "open")
        assert said["available"] is True
        assert sheet["expirationDate"] == said["expirationDate"]
        assert [
            (c["strikePrice"], c["touch_close"], c["touch_near"], c["hold_if_touched"])
            for c in sheet["strike_calls"]
        ] == [
            (r["strikePrice"], r["touch_close"], r["touch_near"], r["hold_if_touched"])
            for r in said["rows"]
        ]
        assert sheet["lean_up"] == said["obligations"]["lean_up"]
        assert sheet["lean_near_up"] == said["obligations"]["lean_near_up"]
        # the call is kept with its starting price's own time from Schwab, the seconds to
        # the session's close, the model's version, the program's commit, and each reading
        # it did not hold, as the matrix said it (docs/DATA_FLOW.md, The matrix's record)
        assert sheet["TRADE_TIME_MILLIS"] == SPY_QUOTE["content"]["TRADE_TIME_MILLIS"]
        closes = at.replace(hour=16, minute=0, second=0, microsecond=0)
        assert sheet["horizon_sec"] == (closes - at).total_seconds()
        assert sheet["model_version"] == MODEL_VERSION
        assert sheet["program_commit"] == server.RUNNING_COMMIT
        owed = said["obligations"]
        missing = [f"{k}: {owed[k]}" for k in push_report_card.INPUT_REASONS if owed[k]]
        assert missing and sheet["inputs_missing"][: len(missing)] == missing
        # 12:37 ET is the same quarter hour: nothing more; 12:45 ET is the next: one more
        _status_with_spy(at + timedelta(minutes=5))
        assert len(_calls_stored(recorded)) == 1
        _status_with_spy(at + timedelta(minutes=13))
        assert [row[0] for row in _calls_stored(recorded)] == [
            at.timestamp(),
            (at + timedelta(minutes=13)).timestamp(),
        ]
        # after Schwab's regular session: no call
        _status_with_spy(at.replace(hour=16, minute=5))
        assert len(_calls_stored(recorded)) == 2
        _the_last_call_stands_after_the_close(said, at.replace(hour=16, minute=5))
        held = matrix_record_store.calls("SPY")
        assert held[0] == "2026-10-07" and len(held[1]) == 2
        # a restart: the store is empty, then holds what the Recorder kept
        with matrix_record_store._lock:
            matrix_record_store._calls.clear()
        server._load_stored_matrix_record(recorded)
        assert matrix_record_store.calls("SPY") == held
        assert matrix_record_store._made == {("SPY", "2026-10-07"): 2}
        # and a status in the quarter hour it holds again is no second call of it
        _status_with_spy(at + timedelta(minutes=14))
        assert len(_calls_stored(recorded)) == 2
    finally:
        with level_store._lock:
            level_store._levels.pop("SPY", None)
        lmp._by_ticker.pop("SPY", None)


def test_with_no_price_from_schwab_no_call_is_made_until_it_comes(recorded):
    """The same chain published with no SPY price received: nothing was said, nothing recorded.

    The price comes a minute later: the next status of the same quarter hour makes the call.
    """
    at = SPY_0DTE.now
    try:
        publish_capture(
            "SPY", SPY_0DTE.chain, at.timestamp(), SPY_0DTE.spot, at.date().isoformat(), at
        )
        server._keep_matrix_records(at.timestamp)
        assert push_report_card.call_sheet("SPY", at) is None
        assert _calls_stored(recorded) == []
        assert matrix_record_store.calls("SPY") == (None, [])
        late = at + timedelta(minutes=1)
        _status_with_spy(late)
        assert [row[0] for row in _calls_stored(recorded)] == [late.timestamp()]
    finally:
        with level_store._lock:
            level_store._levels.pop("SPY", None)
        lmp._by_ticker.pop("SPY", None)


@pytest.mark.parametrize("down", ["the socket closed", "no status beat"])
def test_while_the_price_is_not_live_no_call_is_made_until_it_is(recorded, down):
    """An outage in the session records nothing: the last price stands on the page, not live.

    As on 2026-12-16, 11:45 to 13:45 ET: Schwab's feed was down and each quarter hour's call was
    recorded at the price from before it. The next quarter hour's status (12:45 ET) finds the
    feed down and makes no call; the feed back a minute later, that quarter hour's call is made.
    INDUCED: the daemon's status says its Schwab socket is closed, or its last one is old.
    """
    at = SPY_0DTE.now
    out = at + timedelta(minutes=13)
    try:
        _status_with_spy(at)
        if down == "the socket closed":
            lmp.record_feed_heartbeat(
                daemon_status(
                    out.timestamp(),
                    schwab_socket_open=False,
                    held_symbols={},
                    chain_round_sec=ROUND_SEC,
                )
            )
        assert resolve_spot("SPY", now=out.timestamp())[0] == SPY_QUOTE["content"]["LAST_PRICE"]
        server._keep_matrix_records(out.timestamp)
        assert push_report_card.call_sheet("SPY", out) is None
        assert [row[0] for row in _calls_stored(recorded)] == [at.timestamp()]
        back = out + timedelta(minutes=1)
        _status_with_spy(back)
        assert [row[0] for row in _calls_stored(recorded)] == [at.timestamp(), back.timestamp()]
    finally:
        with level_store._lock:
            level_store._levels.pop("SPY", None)
        lmp._by_ticker.pop("SPY", None)


def test_while_the_levels_are_not_live_no_call_is_made_until_they_are(recorded):
    """A matrix said on a chain that is not live is shown, and is no forecast to grade.

    As on 2026-12-29 after the 11:52 AM CT start: the matrix stood on the last close's chain
    until the first chain came, and what it said then was recorded as calls and graded beside
    the ones made on the day's own chain. INDUCED: SPY's price live and its chain 16 minutes
    old, past two of the daemon's rounds: the levels' one verdict is STALE. The quarter hour's
    status makes no call and a page sent the matrix records none; the chain delivered a minute
    later, that quarter hour's call is made.
    """
    at = SPY_0DTE.now
    late = at + timedelta(minutes=16)
    try:
        _status_with_spy(at)
        lmp.record_feed_heartbeat(
            daemon_status(
                late.timestamp(),
                schwab_socket_open=True,
                held_symbols={"LEVELONE_EQUITIES": ["SPY"]},
                chain_round_sec=ROUND_SEC,
            )
        )
        assert ofs.price_state("SPY", late.timestamp())[0] == lmp.LIVE
        assert terrain_cache_get("SPY", late.timestamp())[1]["levels_state"] == LEVELS_STALE
        server._keep_matrix_records(late.timestamp)
        assert push_report_card.call_sheet("SPY", late) is None
        _sent_to_a_page(late)  # the page is sent the matrix all the same
        assert [row[0] for row in _calls_stored(recorded)] == [at.timestamp()]
        back = late + timedelta(minutes=1)
        _status_with_spy(back)
        assert [row[0] for row in _calls_stored(recorded)] == [at.timestamp(), back.timestamp()]
    finally:
        with level_store._lock:
            level_store._levels.pop("SPY", None)
        lmp._by_ticker.pop("SPY", None)
        push_report_card._said.clear()


def _schwab_sent(item: dict[str, float], sent_ts: float) -> None:
    """Put one LEVELONE_EQUITIES message of SPY's on the test's bus, then publish its price row.

    INDUCED: `item`'s fields in a frame Schwab stamped `sent_ts`, received then. The bus
    merges it into the symbol's record and the row is built from that record whole, as the
    daemon builds it (capture.Daemon._took_quote).
    """
    bus = feed_live_helper.BUS
    _topic, rec = on_the_bus(
        bus, "LEVELONE_EQUITIES", {"key": TK, **item}, sent_ts, int(sent_ts * 1000)
    )
    lmp.record_from_level_one_equity(TK, rec["content"], received_ts=rec["ts_recv"])


def _session_closed_as_schwab_sends_it() -> None:
    """INDUCED: the session's close as Schwab sends one (OFFICIAL's shape, SPY 2026-12-28).

    The last regular trade timed 494 ms past the bell, BELL_TRADE_OFF above the close, and
    Schwab's daily candle of the date closing at OFFICIAL, over the day's bars.
    """
    _schwab_sent(
        {
            "REGULAR_MARKET_LAST_PRICE": OFFICIAL + BELL_TRADE_OFF,
            "REGULAR_MARKET_TRADE_MILLIS": CLOSED * 1000.0 + 494.0,
        },
        CLOSED + 5.6,
    )
    day = Candle(
        datetime(2026, 12, 11, tzinfo=ET).timestamp(),
        BARS[0].OPEN_PRICE,
        max(bar.HIGH_PRICE for bar in BARS),
        min(bar.LOW_PRICE for bar in BARS),
        OFFICIAL,
    )
    assert bar_store.put_series(TK, "1d", [day]) is True


def _hold_the_day(bars: list[Candle], sheets: list[CallSheet] = SHEETS) -> None:
    """Hold `sheets` of SPY's 2026-12-11 calls (all of them, unless said) and `bars`.

    And Schwab's hours for the day.
    """
    time_et.record_markets(MARKETS)
    for sheet in sheets:
        matrix_record_store.add_call(TK, DATE, sheet)
    bar_store.take_history(TK, bars)


def test_a_session_is_marked_once_after_its_close_and_kept_by_the_recorder(recorded):
    """Nothing before the last bar has come; then one row, the day's mark; never a second."""
    _hold_the_day(BARS)
    server._mark_matrix_day(TK, datetime.fromtimestamp(CLOSED + BAR_LAG_SEC - 1.0, ET))
    assert _days_stored(recorded) == []
    assert matrix_record_store.days(TK) == []
    after = datetime.fromtimestamp(CLOSED + BAR_LAG_SEC, ET)
    server._mark_matrix_day(TK, after)
    want = day_mark(DATE, SHEETS, BARS, OVER, NO_TRADES)
    assert want is not None
    ((call_et_date, ticker, marked_ts, blob),) = _days_stored(recorded)
    assert (call_et_date, ticker, marked_ts) == (DATE, TK, after.timestamp())
    assert decode_json_blob(blob) == json.loads(json.dumps(want))
    assert matrix_record_store.days(TK) == [want]
    # the levels loop's step, each minute after the close, marks every ticker with calls: once
    server._keep_matrix_records((after + timedelta(minutes=30)).timestamp)
    assert len(_days_stored(recorded)) == 1
    assert matrix_record_store.add_day(TK, want) is False
    # a restart holds the marked session again
    with matrix_record_store._lock:
        matrix_record_store._days.clear()
    server._load_stored_matrix_record(recorded)
    assert matrix_record_store.days(TK) == [json.loads(json.dumps(want))]
    # and the session it holds again is not marked a second time
    server._keep_matrix_records((after + timedelta(minutes=31)).timestamp)
    assert len(_days_stored(recorded)) == 1


@pytest.mark.parametrize("dead", [False, True], ids=["no Recorder runs", "its writer is dead"])
def test_a_call_no_recorder_can_keep_is_not_made_and_the_next_status_records_it_once(
    dead, tmp_path, caplog
):
    """INDUCED: no daemon bound, or a Recorder whose writer is dead, at the quarter's first status.

    No call is made or held: the card never shows one the database does not hold (operator
    2026-12-26). Once a Recorder runs, the next status of the same quarter hour makes the
    call, one row; a later status and a restart add none, and the start holds that row.
    """
    path, at = tmp_path / "ed.db", SPY_0DTE.now
    try:
        if dead:
            recorder(path).state = WRITER_DEAD
        with caplog.at_level("WARNING", logger="ed_server"):
            _status_with_spy(at)
        assert (matrix_record_store.calls("SPY"), _calls_stored(path)) == ((None, []), [])
        said = "matrix call of SPY not made: no Recorder runs to record it"
        assert [r.getMessage() for r in caplog.records].count(said) == 1
        recorder(path)
        for minutes in (1, 2):
            _status_with_spy(at + timedelta(minutes=minutes))
        made = (at + timedelta(minutes=1)).timestamp()
        assert [row[0] for row in _calls_stored(path)] == [made]
        held = matrix_record_store.calls("SPY")
        assert (held[0], [sheet["call_ts"] for sheet in held[1]]) == ("2026-10-07", [made])
        with matrix_record_store._lock:
            matrix_record_store._calls.clear()
        server._load_stored_matrix_record(path)
        assert matrix_record_store.calls("SPY") == held
        _status_with_spy(at + timedelta(minutes=3))
        assert [row[0] for row in _calls_stored(path)] == [made]
    finally:
        ofs.bind_daemon(None)
        with level_store._lock:
            level_store._levels.pop("SPY", None)
        lmp._by_ticker.pop("SPY", None)


def _forget_spy() -> None:
    """Drop SPY's published levels, live price and any call still with the Recorder."""
    ofs.bind_daemon(None)
    server._calls_handed.clear()
    server._days_handed.clear()
    with level_store._lock:
        level_store._levels.pop("SPY", None)
    lmp._by_ticker.pop("SPY", None)


@pytest.mark.parametrize("refused", [False, True], ids=["then committed", "then refused"])
def test_a_call_the_database_does_not_take_yet_is_held_once_it_answers_as_it_was_issued(
    refused, tmp_path
):
    """INDUCED: another connection holds the database's write lock while the call is handed.

    The Recorder's thread runs and holds the call (the database refuses writes): the card
    holds none, and a status later in the quarter hour makes no second call. Once the lock
    is released the Recorder commits it; the next status holds it: one row, the call as it
    was issued, at its own time (operator 2026-12-26: held only once committed). INDUCED
    then (`refused`): a trigger refuses the row once the lock is released: the Recorder
    keeps the call as sent, once, and the next statuses hold it and hand it no second time.
    """
    path, at = tmp_path / "ed.db", SPY_0DTE.now
    daemon = capture.Daemon(MessageBus(), HealthRegistry(), [])
    daemon.writer = CaptureWriter(path, timeout_sec=0.05, retry_sec=0.05)
    ofs.bind_daemon(daemon)
    if refused:
        refuse_rows(path, "matrix_calls", "NEW.ticker = 'SPY'")

    def console(writer: CaptureWriter) -> tuple[tuple, float]:
        # held past the console's whole wait for the commit (server.CROSS_WAIT_SEC)
        release, holder = _hold_write_lock(path, 6 * server.CROSS_WAIT_SEC)
        _status_with_spy(at)  # the wait ends: the Recorder holds it
        _status_with_spy(at + timedelta(minutes=1))
        while_held = matrix_record_store.calls("SPY")
        handed = server._calls_handed["SPY"][0][1]["call_ts"]
        release.set()
        holder.join(10)
        _until_counted(writer, "failures" if refused else "rows_written")
        for minutes in (2, 3):
            _status_with_spy(at + timedelta(minutes=minutes))
        return while_held, handed

    try:
        while_held, handed = asyncio.run(_running(daemon.writer, console))
        held = matrix_record_store.calls("SPY")
    finally:
        _forget_spy()
    assert (while_held, handed) == ((None, []), at.timestamp())
    kept = stored_rows(
        path, "stream_write_failures", "SELECT refused_topic FROM stream_write_failures"
    )
    stored = [row[0] for row in _calls_stored(path)]
    assert (stored, kept) == (([], [("matrixcall.SPY",)]) if refused else ([at.timestamp()], []))
    assert (held[0], [sheet["call_ts"] for sheet in held[1]]) == ("2026-10-07", [at.timestamp()])


def test_a_call_refused_as_a_row_is_kept_as_sent_and_held_and_one_lost_is_handed_again(
    tmp_path, caplog
):
    """INDUCED: a trigger refuses SPY's row of matrix_calls, as a damaged table would.

    The Recorder keeps the call as sent (stream_write_failures): it is recorded, so the card
    holds it, said, and the quarter hour gets no second call. INDUCED then, the next quarter
    hour: the Recorder tells the call lost after it was handed (as CaptureWriter._unrecorded
    tells one a dead writer held), and a new Recorder runs on a database of its own: the
    next status hands the same call again, as issued, and that database holds it once.
    """
    path, at = tmp_path / "ed.db", SPY_0DTE.now
    recorder(path)
    refuse_rows(path, "matrix_calls", "NEW.ticker = 'SPY'")
    try:
        with caplog.at_level("WARNING", logger="ed_server"):
            for minutes in (0, 1):
                _status_with_spy(at + timedelta(minutes=minutes))
        kept = stored_rows(
            path, "stream_write_failures", "SELECT refused_topic FROM stream_write_failures"
        )
        held = matrix_record_store.calls("SPY")
        assert (kept, _calls_stored(path)) == ([("matrixcall.SPY",)], [])
        assert [sheet["call_ts"] for sheet in held[1]] == [at.timestamp()]
        said = "matrix call of SPY refused as a row, kept as sent in stream_write_failures"
        assert [r.getMessage() for r in caplog.records].count(said) == 1
        # the next quarter hour's call, handed and then told lost
        ofs.bind_daemon(None)
        later = at + timedelta(minutes=13)
        lost = StoredFirst()
        lost.told(None)
        _publish_spy(later)
        said_then = push_report_card.call_sheet("SPY", later, server.RUNNING_COMMIT)
        assert said_then is not None
        server._calls_handed["SPY"] = (("2026-10-07", said_then), lost)
        again = tmp_path / "again.db"
        recorder(again)
        for minutes in (14, 15):
            _status_with_spy(at + timedelta(minutes=minutes))
        assert [row[0] for row in _calls_stored(again)] == [said_then["call_ts"]]
        assert [sheet["call_ts"] for sheet in matrix_record_store.calls("SPY")[1]] == [
            at.timestamp(),
            said_then["call_ts"],
        ]
    finally:
        _forget_spy()


def test_a_session_no_recorder_can_keep_is_not_marked_and_the_next_status_records_it_once(
    tmp_path, caplog
):
    """INDUCED: no daemon bound when the session is over. No mark is made or held, logged.

    Once a Recorder runs the next status marks it, one row; a later status and a restart
    add none, and the start holds that row.
    """
    path = tmp_path / "ed.db"
    _hold_the_day(BARS)
    after = datetime.fromtimestamp(CLOSED + BAR_LAG_SEC, ET)
    try:
        with caplog.at_level("WARNING", logger="ed_server"):
            server._mark_matrix_day(TK, after)
        assert (matrix_record_store.days(TK), _days_stored(path)) == ([], [])
        said = f"matrix session {DATE} of {TK} not made: no Recorder runs to record it"
        assert [r.getMessage() for r in caplog.records].count(said) == 1
        recorder(path)
        for minutes in (1, 2):
            server._keep_matrix_records((after + timedelta(minutes=minutes)).timestamp)
        want = day_mark(DATE, SHEETS, BARS, OVER, NO_TRADES)
        assert matrix_record_store.days(TK) == [want]
        ((_date, _ticker, marked_ts, blob),) = _days_stored(path)
        assert marked_ts == (after + timedelta(minutes=1)).timestamp()
        assert decode_json_blob(blob) == json.loads(json.dumps(want))
        with matrix_record_store._lock:
            matrix_record_store._days.clear()
        server._load_stored_matrix_record(path)
        server._keep_matrix_records((after + timedelta(minutes=3)).timestamp)
        assert len(_days_stored(path)) == 1
        assert matrix_record_store.days(TK) == [json.loads(json.dumps(want))]
    finally:
        ofs.bind_daemon(None)


def test_a_record_that_cannot_be_kept_is_logged_and_the_next_tickers_is_kept(recorded, caplog):
    """INDUCED: ZZZZ holds a call that carries nothing, as a damaged row of the record would.

    The levels loop's record step (server._keep_matrix_records) logs ZZZZ's failure with its
    ticker and goes on to SPY: SPY's call of the quarter hour is made, and its levels stand as
    they were published.
    """
    at = SPY_0DTE.now
    matrix_record_store.add_call("ZZZZ", at.date().isoformat(), json.loads("{}"))
    try:
        _publish_spy(at)
        published = level_store.published_levels("SPY")
        with caplog.at_level("WARNING", logger="ed_server"):
            server._keep_matrix_records(at.timestamp)
        held_date, sheets = matrix_record_store.calls("SPY")
        assert published is not None and level_store.published_levels("SPY") is published
    finally:
        with level_store._lock:
            level_store._levels.pop("SPY", None)
        lmp._by_ticker.pop("SPY", None)
    assert [r.getMessage() for r in caplog.records if "ZZZZ" in r.getMessage()] == [
        "matrix record of ZZZZ not kept: 'call_ts'"
    ]
    assert (held_date, [sheet["call_ts"] for sheet in sheets]) == ("2026-10-07", [at.timestamp()])
    assert [(row[0], row[2]) for row in _calls_stored(recorded)] == [(at.timestamp(), "SPY")]


def test_nothing_of_the_matrix_record_runs_where_the_levels_are_priced():
    """The record is the levels loop's alone: the pricing job and the levels' producer name none.

    Kept inside the producer of the levels, a failure in the record left the pages untold of the
    levels just published and the chain marked failed (the review of pull request 1763).
    """
    for priced in (server._price_waiting_chain, server._price_chain, server._publish_levels):
        source = inspect.getsource(priced)
        assert "matrix" not in source and "report_card" not in source, priced.__name__


def test_the_levels_loop_keeps_the_record_at_each_status(recorded):
    """The levels loop itself marks SPY's session of 2026-12-11, over long before the test runs.

    INDUCED, as tests/test_data_path_startup_v1.py runs the loop: a status due every 0.05 s,
    where the program's is every STATUS_EVERY_SEC, and a watchlist of one ticker the database
    holds nothing of. The loop's record step reads the store's own tickers, so SPY's session is
    marked though SPY is on no watchlist now, kept by the Recorder and held.
    """
    _hold_the_day(BARS)
    lmp.record_feed_heartbeat(daemon_status(CLOSED, schwab_socket_open=True, watchlist=["ZZZZ"]))
    stop = threading.Event()
    loop = threading.Thread(target=server._terrain_loop, args=(stop, 0.05), name="terrain-loop")
    loop.start()
    try:
        asyncio.run(until(lambda: matrix_record_store.days(TK), 30))
    finally:
        stop.set()
        loop.join(10)
    assert not loop.is_alive(), "the stop did not end the loop's wait"
    assert matrix_record_store.days(TK) == [day_mark(DATE, SHEETS, BARS, OVER, NO_TRADES)]
    assert len(_days_stored(recorded)) == 1


def test_a_session_whose_bars_are_not_held_from_the_open_is_not_marked(recorded):
    """The bars begin half an hour into the session: no row, and the card judges nothing."""
    _hold_the_day([bar for bar in BARS if bar.bar_start_ts >= OPENED + 1800.0])
    after = datetime.fromtimestamp(CLOSED + BAR_LAG_SEC, ET)
    server._mark_matrix_day(TK, after)
    assert _days_stored(recorded) == []
    card = push_report_card.report_card(TK, after)
    assert card["near_tile"]["tile_value_text"] is None
    assert card["near_tile"]["tile_reason"] == push_report_card.NO_BARS
    assert card["chart_dots"] == []
    # what happened at each strike is not known: None, which the page draws as a dash
    assert card["strike_lines"]
    for line in card["strike_lines"]:
        assert (line["touched_text"], line["did_text"], line["did_right_text"]) == (None,) * 3


def test_calls_whose_session_hours_schwab_has_not_answered_are_not_judged(recorded):
    """INDUCED: no /markets answer is held, as in a program that has just started.

    The calls and the bars are held: nothing is judged or marked, and the card says why.
    """
    time_et.HELD.sessions = {}
    for sheet in SHEETS:
        matrix_record_store.add_call(TK, DATE, sheet)
    bar_store.take_history(TK, BARS)
    after = datetime.fromtimestamp(CLOSED + BAR_LAG_SEC, ET)
    server._mark_matrix_day(TK, after)
    assert (_days_stored(recorded), matrix_record_store.days(TK)) == ([], [])
    card = push_report_card.report_card(TK, after)
    unheld = push_report_card.NO_SESSION
    assert (card["session_text"], card["strikes_said_text"]) == (unheld, unheld)
    assert (card["strike_lines"], card["chart_dots"]) == ([], [])
    for tile in (card["near_tile"], card["close_tile"], card["hold_tile"], card["way_tile"]):
        assert (tile["tile_value_text"], tile["tile_tone"], tile["tile_reason"]) == (
            None,
            None,
            unheld,
        )
    assert (card["verdict_lead_text"], card["verdict_tone"]) == (
        "Not judged yet this session",
        None,
    )


def cards() -> dict:
    """Return the report cards the browser test draws, as the program serves them.

    `none`: no call recorded; `so_far`: SPY's 2026-12-11 at 13:15 ET, with the calls and bars
    the program holds by then; `after_close`: the whole session marked after its close
    (server._mark_matrix_day), the record's first day; `record_of_twenty`: INDUCED, that
    marked day held as twenty full days, its touches called right on every other one, each
    with a morning check of the dealer position that matched 13 strikes of 20, and as a
    partial day before the newest, as no such record is captured yet, so the page's Watch and Act
    lines and its partial square are drawn; `direction`: INDUCED, the session's calls made 30
    seconds past each quarter hour with a lean at 15 minutes of 60 up, as no call with one is
    captured yet, graded by SPY's own trades of the day through the live intake;
    `settled`: INDUCED, that session marked, then Schwab's CLOSE_PRICE of the next morning
    equal to its daily candle's close (OFFICIAL), so each call to the close is settled by it.
    """
    at = datetime.fromtimestamp(CLOSED + 180.0, ET)
    out = {"none": push_report_card.report_card(TK, at)}
    early = datetime(2026, 12, 11, 13, 15, tzinfo=ET)
    said = [sheet for sheet in SHEETS if sheet["call_ts"] <= early.timestamp()]
    _hold_the_day([bar for bar in BARS if bar.bar_start_ts < early.timestamp()], said)
    out["so_far"] = push_report_card.report_card(TK, early)
    _hold_the_day(
        [bar for bar in BARS if bar.bar_start_ts >= early.timestamp()], SHEETS[len(said) :]
    )
    with tempfile.TemporaryDirectory() as kept:
        recorder(Path(kept) / "ed.db")  # a session is marked only with a Recorder to keep it
        try:
            server._mark_matrix_day(TK, at)
        finally:
            ofs.bind_daemon(None)
    out["after_close"] = push_report_card.report_card(TK, at)
    (marked_day,) = matrix_record_store.days(TK)
    # INDUCED: each morning's check of the dealer position matched 13 strikes of 20
    day: DayMark = {
        **marked_day,
        "position_check": {"strikes_checked": 20, "strikes_matched": 13},
    }
    with matrix_record_store._lock:
        matrix_record_store._days.clear()
    for n in range(20, 0, -1):
        right = 100.0 if n % 2 else 0.0
        _hold_marked(
            {**day, "tweaks": {**day["tweaks"], "hold_right_pct": right}},
            (date.fromisoformat(DATE) - timedelta(days=n)).isoformat(),
            made=18 if n == 1 else len(SHEETS),
        )
    matrix_record_store.add_day(TK, day)
    out["record_of_twenty"] = push_report_card.report_card(TK, at)
    with matrix_record_store._lock:
        matrix_record_store._days.clear()
        matrix_record_store._calls.clear()
    # INDUCED: each call's near odds of up at 60, the dealers' points on them +10
    _hold_the_day(
        BARS,
        [
            {
                **s,
                "call_ts": s["call_ts"] + 30.0,
                "lean_near_up": 60.0,
                "lean_near_parts": _points(10.0),
            }
            for s in SHEETS
        ],
    )
    ofls.clear_all_live_state()
    _feed_the_trades(lambda record: ofls.push_level_one("LEVELONE_EQUITIES", record))
    out["direction"] = push_report_card.report_card(TK, at)
    # INDUCED: the same lean on each call at its own quarter hour, so the 15:45 call ends at
    # the close; the session marked, Schwab's daily candle of it held, then the next
    # morning's CLOSE_PRICE equal to its close (OFFICIAL): the calls to the close are settled
    with matrix_record_store._lock:
        matrix_record_store._calls.clear()
    _hold_the_day(BARS, [{**s, "lean_near_up": 60.0} for s in SHEETS])
    # the live state cleared above reads no bus: bound again to the one Schwab's messages go on
    ofls.bind_bus(feed_live_helper.BUS.current)
    _session_closed_as_schwab_sends_it()
    mark = day_mark(DATE, matrix_record_store.calls(TK)[1], BARS, OVER, ofls.day_trades(TK, DATE))
    assert mark is not None
    push_report_card.close_record(TK, mark, None)
    _hold_marked(mark, DATE)
    _schwab_sent({"CLOSE_PRICE": OFFICIAL}, CLOSE_SENT)
    out["settled"] = push_report_card.report_card(TK, datetime.fromtimestamp(CLOSE_SENT + 60.0, ET))
    ofls.clear_all_live_state()
    return json.loads(json.dumps(out))


def write_report_card_e2e_fixture() -> None:
    """Regeneration utility (never called by a test), then Prettier, which sets a JSON's layout.

    python -c "import tests.conftest, tests.test_matrix_report_v1 as t
    t.write_report_card_e2e_fixture()"
    """
    _E2E.write_text(json.dumps(cards(), indent=1) + "\n", encoding="utf-8", newline="\n")


def test_the_cards_the_browser_draws_are_the_programs_own():
    """The browser test's report cards are the panel's own on the day's calls and bars."""
    assert json.loads(_E2E.read_text(encoding="utf-8")) == cards(), (
        "drifted from the panel; regenerate with write_report_card_e2e_fixture()"
    )


def test_the_by_strike_heading_tells_a_call_not_made_yet_from_one_never_recorded():
    """The By strike table shows the call of 14:00 ET (1:00 PM CT), two hours before the close.

    INDUCED: the program made no call in that quarter hour, as when it was not running then.
    Until the quarter hour has passed the call is not made yet; after it, none was recorded.
    """
    due = CLOSED - 2 * 3600.0
    _hold_the_day(
        [bar for bar in BARS if bar.bar_start_ts < due + NEAR_SEC],
        [sheet for sheet in SHEETS if sheet["call_ts"] < due],
    )
    waiting = push_report_card.report_card(TK, datetime.fromtimestamp(due + NEAR_SEC - 1.0, ET))
    assert waiting["strikes_said_text"] == "the call of 01:00 PM CT is not made yet"
    missed = push_report_card.report_card(TK, datetime.fromtimestamp(due + NEAR_SEC, ET))
    assert missed["strikes_said_text"] == "no call was recorded at 01:00 PM CT"
    assert (waiting["strike_lines"], missed["strike_lines"]) == ([], [])


def test_after_the_close_a_score_with_nothing_to_judge_counts_what_it_read_and_says_so():
    """INDUCED: the day's sheets with no odds said and no side taken, as the matrix shows "-".

    Each touch score counts the sheets it read and judges none, no hold and no direction was
    called, and the reason is no longer that a window has yet to pass.
    """
    silent: list[CallSheet] = [
        {
            **sheet,
            "lean_up": None,
            "into_verdict_way": None,
            "strike_calls": [
                {**call, "touch_near": None, "touch_close": None, "hold_if_touched": None}
                for call in sheet["strike_calls"]
            ],
        }
        for sheet in SHEETS
    ]
    _hold_the_day(BARS, silent)
    card = push_report_card.report_card(TK, datetime.fromtimestamp(CLOSED + 180.0, ET))
    assert card["near_tile"]["tile_calls_text"] == f"0 calls: 0 of {len(SHEETS)} windows"
    hours_read = len(hourly(SHEETS, OVER))
    assert card["close_tile"]["tile_calls_text"] == f"0 calls: 0 of {hours_read} hours"
    assert card["hold_tile"]["tile_calls_text"] == "0 touches this session"
    for tile in (card["near_tile"], card["close_tile"], card["hold_tile"], card["way_tile"]):
        assert tile["tile_value_text"] is None
        assert tile["tile_reason"] == push_report_card.NOTHING_JUDGED
    assert [line["way_said_text"] for line in card["way_tile"]["way_lines"]] == [
        "Lean at 01:00 PM CT: took no side",
        "Into the close at 02:30 PM CT: took no side",
        "Net by the close at 02:30 PM CT: took no side",
    ]
    # what the price did at each strike is a fact of the bars, said whatever the call said
    shown = next(s for s in SHEETS if s["call_ts"] >= CLOSED - 2 * 3600.0)
    assert card["strike_lines"]
    said = {line["touched_text"]: line["did_text"] for line in card["strike_lines"]}
    assert said["no"] == "not reached"
    assert set(said.values()) == {"not reached", "touched: no hold was called"}
    for line in card["strike_lines"]:
        at = _traded(line["strikePrice"], shown["LAST_PRICE"], shown["call_ts"], CLOSED)
        assert (line["said_touch_text"], line["said_hold_text"]) == (None, None)
        assert (line["touched_text"] == "no") is (at is None)
        assert at is None or line["touched_text"] == "yes, " + time_et.ct_dated(at, at)
        assert (line["did_text"] == "not reached") is (at is None)
        assert (line["did_right_text"], line["did_right_tone"]) == (None, None)


def test_a_touched_strike_with_no_verdict_says_why():
    """The 14:00 ET call said no odds of a hold at two strikes the price then traded at.

    INDUCED: the same call with its strikes from 708 up only, so 708, touched with its hold
    said, is the call's last strike: none past it tells a break from a hold.
    """
    after = datetime.fromtimestamp(CLOSED + 180.0, ET)
    _hold_the_day(BARS)
    unsaid = [
        line
        for line in push_report_card.report_card(TK, after)["strike_lines"]
        if line["said_hold_text"] is None and line["touched_text"] != "no"
    ]
    assert [line["strikePrice"] for line in unsaid] == [707.0, 706.0]
    for line in unsaid:
        assert (line["did_text"], line["did_right_text"]) == ("touched: no hold was called", None)
    at_two = next(s for s in SHEETS if s["call_ts"] >= CLOSED - 2 * 3600.0)
    cut: CallSheet = {
        **at_two,
        "strike_calls": [c for c in at_two["strike_calls"] if c["strikePrice"] >= 708.0],
    }
    _hold_the_day(BARS, [cut if s is at_two else s for s in SHEETS])
    last = push_report_card.report_card(TK, after)["strike_lines"][-1]
    assert (last["strikePrice"], last["said_hold_text"]) == (708.0, "0%")
    at = _traded(708.0, at_two["LAST_PRICE"], at_two["call_ts"], CLOSED)
    assert at is not None
    assert last["touched_text"] == "yes, " + time_et.ct_dated(at, at)
    assert (last["did_text"], last["did_right_text"], last["did_right_tone"]) == (
        "touched: not judged (the call's last strike, or a minute after the touch is not held)",
        None,
        None,
    )


def test_a_lean_to_the_downside_says_the_odds_of_the_side_it_took():
    """INDUCED: the 14:00 ET sheet's lean said as 38.4 up, so it leans down with 61.6."""
    at_two = next(s for s in SHEETS if s["call_ts"] >= CLOSED - 2 * 3600.0)
    said: list[CallSheet] = [{**s, "lean_up": 38.4} if s is at_two else s for s in SHEETS]
    _hold_the_day(BARS, said)
    card = push_report_card.report_card(TK, datetime.fromtimestamp(CLOSED + 180.0, ET))
    line = card["way_tile"]["way_lines"][0]
    assert line["way_said_text"] == "Lean at 01:00 PM CT: down 62 → closed"
    moved = LAST - at_two["LAST_PRICE"]
    assert moved != 0
    assert (line["way_right_text"], line["way_right_tone"]) == ("pending", None)


def test_the_net_by_the_close_is_judged_against_the_last_half_hour():
    """The net said at 15:30 ET, to buy is up and to sell is down, against the move to the close.

    INDUCED: the captured sheets of 2026-12-11 were recorded before a call held the net, so the
    15:30 sheet is given one, each side in turn, then 0 and none: neither takes a side.
    """
    at_half = next(s for s in SHEETS if s["call_ts"] >= CLOSED - 1800.0)
    assert "by_close" not in at_half
    assert _way_said_at(SHEETS, at_half["call_ts"]) is None
    moved = LAST - at_half["LAST_PRICE"]
    assert moved != 0
    for net, up in ((1.2e9, True), (-1.2e9, False)):
        said: list[CallSheet] = [
            {**s, "by_close": net, "by_close_share": 25.4} if s is at_half else s for s in SHEETS
        ]
        way = _way_said_at(said, at_half["call_ts"])
        assert way is not None
        assert (way.call_ts, way.said_up) == (at_half["call_ts"], up)
        assert way.move_after == pytest.approx(moved, abs=1e-12)
        # with no bar of the session held the call is issued all the same, and pending
        assert _way_said_at(said, at_half["call_ts"], ()) == Way(at_half["call_ts"], up, None)
        assert way in marked(said, BARS, OVER, NO_TRADES).ways_pending
        # before the close no direction is judged
        assert marked(said, BARS, EARLY, NO_TRADES).ways_pending == []
        _hold_the_day(BARS, said)
        card = push_report_card.report_card(TK, datetime.fromtimestamp(CLOSED + 180.0, ET))
        line = card["way_tile"]["way_lines"][2]
        side = "up" if up else "down"
        assert line["way_said_text"] == (
            f"Net by the close at 02:30 PM CT: {side} $1.20B, 25% of a normal close "
            "→ last half hour"
        )
        assert (line["way_right_text"], line["way_hover"]) == (
            "pending",
            push_report_card.WAY_PENDING,
        )
    for net in (0.0, None):
        none: list[CallSheet] = [{**s, "by_close": net} if s is at_half else s for s in SHEETS]
        assert _way_said_at(none, at_half["call_ts"]) is None


def test_an_issued_call_to_the_close_stays_pending_on_the_card_with_no_bar_held():
    """SPY's calls of 2026-12-11 after the close, with an empty bar store (INDUCED: no bars).

    The issued lean is on the card, pending, with no move to show; the two lines that took no
    side say so; nothing that reads a bar is judged, and no pending call is in a score.
    """
    _hold_the_day([])
    card = push_report_card.report_card(TK, datetime.fromtimestamp(CLOSED + 180.0, ET))
    said_lean, said_into, said_net = card["way_tile"]["way_lines"]
    assert said_lean["way_said_text"].startswith("Lean at 01:00 PM CT: ")
    assert (said_lean["way_move_text"], said_lean["way_right_text"]) == (None, "pending")
    assert said_into["way_said_text"] == "Into the close at 02:30 PM CT: took no side"
    assert said_net["way_said_text"] == "Net by the close at 02:30 PM CT: took no side"
    tile = card["way_tile"]
    assert (tile["tile_value_text"], tile["tile_reason"]) == (None, push_report_card.WAY_PENDING)
    assert card["near_tile"]["tile_reason"] == push_report_card.NO_BARS
    done = marked(SHEETS, [], OVER, NO_TRADES)
    assert [way.move_after for way in done.ways_pending] == [None]
    assert (done.beats, done.near_judged, done.close_judged) == ([], [], [])
    assert day_mark(DATE, SHEETS, [], OVER, NO_TRADES) is None


def test_the_direction_is_graded_from_calls_clock_and_trades_with_no_bar_held():
    """INDUCED, the audit's three cases through the card: an empty bar store after the close.

    Three issued calls of up 60% from 700.00: 15:15 ET to 15:30, a trade of 700.50 ten seconds
    before its end; 15:45 to the close; 15:55 to the close, the last trade 700.10 at 15:59:58.
    A direction reads the calls, the session's clock and the trades, never a bar: the first is
    graded up and is the one call in the score; the other two are pending the official close.
    What reads a bar says the bars are not held, and the session is not marked.
    """

    def call(hour: int, minute: int, near: float, end: float) -> CallSheet:
        called = _ms(hour, minute, 0) / 1000.0
        return cast(
            "CallSheet",
            {
                **SHEETS[0],
                "call_ts": called,
                "LAST_PRICE": 700.0,
                "lean_near_up": 60.0,
                "near_seconds": near,
                "near_end_ts": end,
                "horizon_sec": CLOSED - called,
            },
        )

    said = [
        call(15, 15, 900.0, _ms(15, 30, 0) / 1000.0),
        call(15, 45, 900.0, CLOSED),
        call(15, 55, 300.0, CLOSED),
    ]
    _hold_the_day([], said)
    bus = MessageBus()
    for at_ms, price in ((_ms(15, 29, 50), 700.5), (_ms(15, 59, 58), 700.1)):
        item = {"key": TK, "LAST_PRICE": price, "LAST_SIZE": 100, "TRADE_TIME_MILLIS": at_ms}
        record = on_the_bus(bus, "LEVELONE_EQUITIES", item, at_ms / 1000.0, int(at_ms))
        ofls.push_level_one("LEVELONE_EQUITIES", record)
    card = push_report_card.report_card(TK, datetime.fromtimestamp(CLOSED + 180.0, ET))
    lines = card["way_tile"]["way_lines"]
    assert lines[3]["way_said_text"] == (
        "Direction at 15 minutes, this session: 2 calls said · 1 graded (50% of them) · 1 right "
        "· error 0.160 against 0.250 for 50% said of the same calls · 1 " + UNSCORED_QUARTER
    )
    hover = str(lines[3]["way_hover"]).split("\n")
    assert hover[0] == (
        "14:15:00 CT: said up 60.0% from 700.00 → 700.50 traded 14:29:50 CT, 10.0 s before the "
        "end: up"
    )
    assert hover[1].startswith("14:45:00 CT: said up 60.0% from 700.00 → 700.10 traded 14:59:58 CT")
    assert hover[1].endswith(push_report_card.ENDED_SAID[ENDED_PENDING])
    assert lines[5]["way_said_text"] == (
        "Direction to the close, called inside the last 15 minutes, this session: 1 call said "
        "· none graded yet · 1 " + push_report_card.UNREAD_CLOSING
    )
    for tile in (card["near_tile"], card["close_tile"], card["hold_tile"]):
        assert (tile["tile_value_text"], tile["tile_reason"]) == (None, push_report_card.NO_BARS)
    done = marked(said, [], OVER, ofls.day_trades(TK, DATE))
    assert [way["ended"] for way in done.near_ways] == [ENDED_UP, ENDED_PENDING]
    assert [way["ended"] for way in done.closing_near["near_ways"]] == [ENDED_PENDING]
    assert (done.beats, done.near_judged, done.touches_judged) == ([], [], [])
    assert day_mark(DATE, said, [], OVER, ofls.day_trades(TK, DATE)) is None
    ofls.clear_all_live_state()


def test_a_direction_call_never_recorded_says_so_once_the_session_is_over():
    """INDUCED: no call in the quarter hour from 15:30 ET, as when the program was not running."""
    due = CLOSED - CLOSING_SEC
    _hold_the_day(BARS, [s for s in SHEETS if not due <= s["call_ts"] < due + NEAR_SEC])
    card = push_report_card.report_card(TK, datetime.fromtimestamp(CLOSED + 180.0, ET))
    said_lean, said_into, said_net = card["way_tile"]["way_lines"]
    assert said_lean["way_said_text"].startswith("Lean at 01:00 PM CT: ")
    assert said_into["way_said_text"] == "Into the close: no call was recorded at 02:30 PM CT"
    assert said_net["way_said_text"] == "Net by the close: no call was recorded at 02:30 PM CT"
    assert (said_into["way_move_text"], said_into["way_right_text"]) == (None, None)


def test_the_card_is_whole_with_no_call_and_fills_as_the_session_goes():
    """No call: every score a dash that says why. So far: the 15-minute score only. Then all."""
    served = cards()
    none, so_far, done = served["none"], served["so_far"], served["after_close"]
    assert none["session_text"] == push_report_card.NO_CALLS
    assert none["near_tile"]["tile_value_text"] is None
    assert none["near_tile"]["tile_reason"] == push_report_card.NO_CALLS
    assert (none["strike_lines"], none["chart_dots"]) == ([], [])
    assert len(none["record_days"]) == push_report_card.RECORD_SQUARES
    assert {line["tweak_status"] for line in none["tweak_lines"]} == {None}
    # 13:15 ET: the windows that have passed are judged; what needs the close is not
    assert so_far["session_text"] == "Fri Dec 11, so far at 12:15 PM CT"
    assert so_far["near_tile"]["tile_value_text"] is not None
    assert so_far["close_tile"]["tile_value_text"] is None
    assert so_far["close_tile"]["tile_reason"] == push_report_card.NOT_OVER
    assert so_far["hold_tile"]["touch_tones"] == []
    assert so_far["verdict_rest_text"].startswith("on ")
    assert " so far. " in so_far["verdict_rest_text"]
    # the By strike table shows the call of 14:00 ET, which at 13:15 is not made yet
    assert so_far["strikes_said_text"] == "the call of 01:00 PM CT is not made yet"
    assert so_far["strike_lines"] == []
    assert done["strikes_said_text"] == "what was called at 01:00 PM CT, and what happened"
    assert (none["verdict_lead_text"], none["verdict_tone"], none["verdict_rest_text"]) == (
        "Not judged yet this session",
        None,
        f"on any score. {NO_RECORD}",
    )
    # after the close: the day is the record's first, every score judged that can be
    assert done["session_text"] == "Fri Dec 11, after the close"
    assert "Day 1 of the record" in done["verdict_rest_text"]
    day, beats = (
        day_mark(DATE, SHEETS, BARS, OVER, NO_TRADES),
        marked(SHEETS, BARS, OVER, NO_TRADES).beats,
    )
    assert day is not None
    assert (done["verdict_lead_text"], done["verdict_tone"], done["verdict_rest_text"]) == (
        push_report_card.verdict(sum(beats), len(beats), [day], True)
    )
    scored = score(judged_near(SHEETS, BARS, OVER)[0])
    assert done["near_tile"]["brier_text"] == f"{scored.brier:.3f}"
    assert done["near_tile"]["brier_baseline_text"] == f"{scored.brier_baseline:.3f}"
    # each touch score counts the sheets it read, those that said no odds among them
    assert 0 < len(SAID) < len(SHEETS)
    assert done["near_tile"]["tile_calls_text"] == (
        f"{scored.calls_judged} calls: {len(SAID)} of {len(SHEETS)} windows × 11 strikes"
    )
    each_hour = hourly(SHEETS, OVER)
    by_close = judged_close(each_hour, BARS, OVER)[0]
    assert done["close_tile"]["tile_calls_text"] == (
        f"{len(by_close)} calls: 11 strikes, "
        f"{len({j.call_ts for j in by_close})} of {len(each_hour)} hours"
    )
    assert 0 < len({j.call_ts for j in by_close}) < len(each_hour)
    assert none["near_tile"]["tile_calls_text"] == "0 calls"
    assert so_far["close_tile"]["tile_calls_text"] == "0 calls"
    # the direction tile names each call: the lean as judged, the other two as taking no side
    ways = marked(SHEETS, BARS, OVER, NO_TRADES).ways_pending
    assert len(ways) == 1
    assert ways[0].call_ts < CLOSED - CLOSING_SEC  # the lean's: no call of the last half hour
    said_lean, said_into, _said_net, lean_record = done["way_tile"]["way_lines"]
    assert said_lean["way_said_text"].startswith("Lean at 01:00 PM CT: ")
    assert said_lean["way_right_text"] == "pending"
    # the lean's record over the marked sessions, its own line after the session's three
    assert lean_record["way_said_text"] == (
        "Lean, this model's record (1 session): 1 call said · 1 pending the official close"
    )
    assert lean_record["way_hover"] == (
        "Fri Dec 11: said up from 709.39 (the lean 52% up): the official close is not verified, "
        "pending"
    )
    assert said_into == {
        "way_said_text": "Into the close at 02:30 PM CT: took no side",
        "way_move_text": None,
        "way_move_tone": None,
        "way_right_text": None,
        "way_right_tone": None,
        "way_hover": None,
    }
    assert so_far["way_tile"]["way_lines"] == []  # before the close no direction is judged
    found = touches(SHEETS, BARS, OVER)
    rights = sum(t.right for t in found)
    assert done["hold_tile"]["tile_value_text"] == f"{rights} of {len(found)} right"
    assert done["hold_tile"]["touch_tones"] == ["pos" if t.right else "neg" for t in found]
    assert [d["day_tone"] for d in done["record_days"]].count(None) == 19
    # the strikes called at 14:00 ET (1:00 PM CT), highest first, each with what happened
    shown = next(s for s in SHEETS if s["call_ts"] >= CLOSED - 2 * 3600.0)
    strikes = sorted((c["strikePrice"] for c in shown["strike_calls"]), reverse=True)
    assert [line["strikePrice"] for line in done["strike_lines"]] == strikes
    for line in done["strike_lines"]:
        at = _traded(line["strikePrice"], shown["LAST_PRICE"], shown["call_ts"], CLOSED)
        said = line["touched_text"]
        assert (said == "no") is (at is None)
        assert at is None or said == "yes, " + time_et.ct_dated(at, at)
        assert line["record_grade_text"] == "Proving"
        assert line["record_grade_reason"].startswith(("1 session marked: ", "0 sessions marked: "))
    # the dealer-position line tests the morning's check of the estimate against Schwab's
    # next open interest: the record's first day has no session before it to check, so a
    # dash that says no day has measured it
    dealer = next(t for t in done["tweak_lines"] if t["tweak_part"] == "Dealer position")
    assert (dealer["today_text"], dealer["tweak_status"], dealer["tweak_tone"]) == (None,) * 3
    assert dealer["todo_text"] == push_report_card.NOT_MEASURED


def test_a_line_outside_its_zone_over_twenty_full_days_asks_for_action_and_changes_nothing():
    """INDUCED: the marked day held as twenty full days (cards). A line far outside reads Act."""
    lines = cards()["record_of_twenty"]["tweak_lines"]
    for line in lines:
        if line["record_text"] is None:
            assert (line["tweak_status"], line["full_days_text"]) == (None, None)
            continue
        assert line["full_days_text"] == "20"
        if line["tweak_status"] == "OK":
            assert line["todo_text"] == "Nothing."
        elif line["tweak_part"] == "Hold if touched":
            assert line["tweak_status"] == "Watch"
            assert line["todo_text"].endswith("by no more than chance.")
        else:
            assert line["tweak_status"] == "Act"
            assert line["todo_text"].endswith("A constant changes only on the operator's yes.")
    assert {line["tweak_status"] for line in lines} >= {None, "Act", "Watch"}
    # the dealer position's line reads each morning's check: 13 of 20 strikes, inside its zone
    dealer = next(line for line in lines if line["tweak_part"] == "Dealer position")
    assert (dealer["today_text"], dealer["record_text"]) == ("65%", "65%")
    assert (dealer["tweak_status"], dealer["tweak_tone"]) == ("OK", "pos")


WAS = f"{IMPACT_CONSTANT:.2f}"
YES = "A constant changes only on the operator's yes."


@pytest.mark.parametrize(
    ("ratio", "sessions", "status", "tone", "todo"),
    [
        (
            0.61,
            ACT_FROM_DAYS,
            "Act",
            "neg",
            f"Lower the impact constant from {WAS} to {IMPACT_CONSTANT * 0.61:.2f} "
            f"({WAS} × 0.61). {YES}",
        ),
        (
            1.4,
            ACT_FROM_DAYS,
            "Act",
            "neg",
            f"Raise the impact constant from {WAS} to {IMPACT_CONSTANT * 1.4:.2f} "
            f"({WAS} × 1.40). {YES}",
        ),
        (
            -9.93,
            ACT_FROM_DAYS,
            "Act",
            "neg",
            f"Its average over {ACT_FROM_DAYS} full days is outside the zone by more than chance: "
            f"review this number. {YES}",
        ),
        (
            0.61,
            ACT_FROM_DAYS - 1,
            "Proving",
            None,
            f"{ACT_FROM_DAYS - 1} of {ACT_FROM_DAYS} full days: too few to ask for a change.",
        ),
    ],
)
def test_the_impact_constants_new_value_is_said_only_when_the_drift_went_the_flows_way(
    ratio: float, sessions: int, status: str, tone: str | None, todo: str
):
    """INDUCED: the marked day held under `sessions` dates, its drift at `ratio` of the flow's.

    Against the flow (a ratio below 0) there is no size to scale the constant by, and before
    the sessions that ask for action no new value is said.
    """
    day = day_mark(DATE, SHEETS, BARS, OVER, NO_TRADES)
    assert day is not None
    for n in range(sessions):
        induced: DayMark = {**day, "tweaks": {**day["tweaks"], "drift_slope": ratio}}
        _hold_marked(induced, f"2026-12-{n + 1:02d}")
    card = push_report_card.report_card(TK, datetime.fromtimestamp(CLOSED + 180.0, ET))
    line = next(t for t in card["tweak_lines"] if t["tweak_part"] == "Net hedging flow, size")
    assert (line["tweak_status"], line["tweak_tone"], line["todo_text"]) == (status, tone, todo)
    assert line["full_days_text"] == str(sessions)


def _feed_the_trades(take: Callable[[LevelOneRecord], None]) -> None:
    """Put SPY's trade messages of the day on a bus of their own, each handed to `take`.

    As the daemon puts them (on_the_bus): each message carries the fields Schwab sent in it.
    """
    bus = MessageBus()
    for ts_recv, stamp, price, size, at_ms in TRADE_ROWS:
        sent = {"LAST_PRICE": price, "LAST_SIZE": size, "TRADE_TIME_MILLIS": at_ms}
        item = {"key": TK, **{name: v for name, v in sent.items() if v is not None}}
        take(on_the_bus(bus, "LEVELONE_EQUITIES", item, ts_recv, stamp))


def _trades_taken() -> OrderFlowState:
    """Return an order-flow state of the test's own after the day's trade messages."""
    state = OrderFlowState()
    _feed_the_trades(lambda record: apply_record(state, "LEVELONE_EQUITIES", record))
    return state


def _trades_by_hand() -> list[tuple[float, float]]:
    """Return SPY's trades of the day straight from the messages: (Schwab's time, the price).

    The record holds the newest price and trade time Schwab has sent; after each message
    that pair is one observation of the last trade, kept once, in the order of Schwab's time.
    """
    _recv, _stamp, price, _size, at_ms = TRADE_ROWS[0]
    seen: dict[tuple[float, float], None] = {}
    for _recv, _stamp, sent_price, _size, sent_ms in TRADE_ROWS:
        price = price if sent_price is None else sent_price
        at_ms = at_ms if sent_ms is None else sent_ms
        seen[(float(at_ms), float(price))] = None
    return sorted(seen, key=lambda trade: trade[0])


#: the words of a call of 15 minutes not scored, as the card says them (operator 2026-12-27:
#: one that ends at the close waits for the official close)
UNSCORED_QUARTER = (
    "not scored (its 15 minutes are not over, run past the close, or end at the close: pending "
    "the official close, not verified)"
)


def _end_by_hand(
    sheet: CallSheet, trades: list[tuple[float, float]]
) -> tuple[str, float | None, float | None]:
    """Return where the price was NEAR_SEC after `sheet`'s call, by a plain look at `trades`.

    (the side, the trade's price, Schwab's time of it): the last trade Schwab timed at or
    before the end; stale when that is more than 30 seconds old at the end, missing with none.
    An end at the session's close is pending: the official close settles it, and which Schwab
    field that is has not been verified (guidelines v1.1; operator 2026-12-27).
    """
    spot, end_ms = sheet["LAST_PRICE"], (sheet["call_ts"] + NEAR_SEC) * 1000.0
    before = [t for t in trades if t[0] <= end_ms]
    if not before:
        return ENDED_MISSING, None, None
    at_ms, price = before[-1]
    if end_ms >= CLOSED * 1000.0:
        return ENDED_PENDING, price, at_ms
    if end_ms - at_ms > 30_000.0:
        return ENDED_STALE, price, at_ms
    return (ENDED_UP if price > spot else ENDED_DOWN if price < spot else ENDED_TIED), price, at_ms


def _ms(hour: int, minute: int, second: int) -> float:
    """Return an ET clock time of 2026-12-11 as epoch milliseconds."""
    return datetime(2026, 12, 11, hour, minute, second, tzinfo=ET).timestamp() * 1000.0


def test_a_call_is_graded_by_the_latest_trade_at_or_before_its_end_never_by_one_after_it():
    """INDUCED, the case the audit named: a call at 10:00:01 ET from 700.00, its end 10:15:01.

    The last trade before the end was below, 699.90 at 10:14:59; the next, 700.20 at
    10:15:05, is above. A minute's bar of 10:15 holds only the trade above and would say up;
    the price at the end was below: down, by the trade 2 s old then. A trade Schwab timed at
    the end itself is the price then. One at the call's own price is a tie; one older than
    30 seconds at the end (TRADE_AGED_SEC, the operator's limit) is not the price then:
    stale, kept with its price, time and age, never an outcome. The audit's second case: one
    trade a second after the call, a cent above it, and silence after, 899 s old at the end,
    is stale, never up. With no trade at or before the end the outcome is missing. A tie, a
    stale end and a missing one are counted and not scored.
    """
    called = _ms(10, 0, 1) / 1000.0
    sheet = cast("CallSheet", {**SHEETS[0], "call_ts": called, "LAST_PRICE": 700.0})
    said: list[CallSheet] = [{**sheet, "lean_near_up": 60.0}]
    end, after = _ms(10, 15, 1), _ms(10, 15, 5)

    def graded(*trades: tuple[float, float]) -> NearWay:
        times, prices = zip(*trades, strict=True)
        (way,) = near_ways(said, DayTrades(times, prices), OVER)
        return way

    way = graded((_ms(10, 14, 59), 699.90), (after, 700.20))
    assert way == {
        "call_ts": called,
        "LAST_PRICE": 700.0,
        "lean_near_up": 60.0,
        "ended": ENDED_DOWN,
        "ended_price": 699.90,
        "ended_trade_ms": _ms(10, 14, 59),
        "ended_age_sec": 2.0,
    }
    assert (way_judged(way), way_right(way)) == (True, False)
    assert way_squared_error(way) == pytest.approx(0.36)
    at_the_end = graded((_ms(10, 14, 59), 699.90), (end, 700.20))
    assert (at_the_end["ended"], at_the_end["ended_age_sec"]) == (ENDED_UP, 0.0)
    assert way_right(at_the_end)
    tied = graded((_ms(10, 14, 59), 700.0), (after, 700.20))
    assert (tied["ended"], way_judged(tied), tied["ended_price"]) == (ENDED_TIED, False, 700.0)
    stale = graded((called * 1000.0, 699.90), (after, 700.20))
    assert (stale["ended"], way_judged(stale)) == (ENDED_STALE, False)
    assert stale["ended_age_sec"] == 900.0
    silent = graded((called * 1000.0 + 1000.0, 700.01), (after, 700.20))
    assert silent == {
        "call_ts": called,
        "LAST_PRICE": 700.0,
        "lean_near_up": 60.0,
        "ended": ENDED_STALE,
        "ended_price": 700.01,
        "ended_trade_ms": called * 1000.0 + 1000.0,
        "ended_age_sec": 899.0,
    }
    assert (way_judged(silent), way_right(silent)) == (False, False)
    # the limit itself: a trade 30 s old at the end is the price then, one older is not
    assert TRADE_AGED_SEC == 30.0
    on_the_limit = graded((end - 30_000.0, 700.01), (after, 699.0))
    assert (on_the_limit["ended"], on_the_limit["ended_age_sec"]) == (ENDED_UP, 30.0)
    past_it = graded((end - 30_001.0, 700.01), (after, 699.0))
    assert past_it["ended"] == ENDED_STALE
    assert past_it["ended_age_sec"] == pytest.approx(30.001, abs=1e-6)
    missing = graded((after, 700.20))
    assert missing == {
        "call_ts": called,
        "LAST_PRICE": 700.0,
        "lean_near_up": 60.0,
        "ended": ENDED_MISSING,
        "ended_price": None,
        "ended_trade_ms": None,
        "ended_age_sec": None,
    }
    assert near_ways(said, NO_TRADES, OVER) == [missing]
    assert near_way_day([way, at_the_end, tied, stale, silent, past_it, missing], 8) == {
        "ways_said": 8,
        "ways_marked": 2,
        "ways_right": 1,
        "ways_squared_error": pytest.approx(0.36 + 0.16),
        "ways_tied": 1,
        "ways_stale": 3,
        "ways_missing": 1,
    }


def test_the_direction_is_judged_against_the_options_own_odds_of_the_same_calls():
    """INDUCED: two calls of 60% up, the options' own odds 52% and 48%; one ended up, one down.

    The model's squared errors are 0.16 and 0.36; the options' own are 0.48^2 and 0.48^2,
    0.2304 each: the baseline of the same calls, in the words beside the model's error. A
    call that holds no such odds (one kept before 2026-12-28) leaves the session with no
    baseline sum, never one over some of its calls, and its words say the coin's 0.250. Several
    sessions sum the baseline only when each with a graded call holds it.
    """
    base = cast("CallSheet", {**SHEETS[0], "LAST_PRICE": 700.0, "lean_near_up": 60.0})
    first: CallSheet = {**base, "call_ts": _ms(10, 0, 1) / 1000.0, "lean_near_priced_up": 52.0}
    second: CallSheet = {**base, "call_ts": _ms(10, 15, 1) / 1000.0, "lean_near_priced_up": 48.0}
    trades = DayTrades((_ms(10, 14, 59), _ms(10, 29, 59)), (700.20, 699.90))
    ways = near_ways([first, second], trades, OVER)
    assert [way["ended"] for way in ways] == [ENDED_UP, ENDED_DOWN]
    assert [way.get("lean_near_priced_up") for way in ways] == [52.0, 48.0]
    assert priced_squared_errors(ways) == pytest.approx(2 * 0.48**2)
    day = near_way_day(ways, 2)
    assert day["ways_squared_error"] == pytest.approx(0.16 + 0.36)
    assert day.get("ways_priced_squared_error") == pytest.approx(0.4608)
    assert push_report_card._ways_words(day) == (
        "2 calls said · 2 graded (100% of them) · 1 right · error 0.260 against 0.230 for the "
        "options' own odds of the same calls"
    )
    # one call with no such odds: no baseline of the session, and the coin is what is said
    old = near_ways([first, {**base, "call_ts": second["call_ts"]}], trades, OVER)
    assert priced_squared_errors(old) is None
    assert priced_squared_errors([]) is None
    mixed = near_way_day(old, 2)
    assert "ways_priced_squared_error" not in mixed
    assert push_report_card._ways_words(mixed).endswith(
        "error 0.260 against 0.250 for 50% said of the same calls"
    )
    # sessions summed: every one with a graded call must hold it; one with none graded need not
    none_graded = near_way_day([], 1)
    both = push_report_card._ways_summed([day, day, none_graded])
    assert both.get("ways_priced_squared_error") == pytest.approx(2 * 0.4608)
    assert "ways_priced_squared_error" not in push_report_card._ways_summed([day, mixed])


def test_the_days_calls_are_graded_by_spys_own_trades_as_the_intake_holds_them():
    """SPY's trade messages of 2026-12-11 through the intake, then the day's calls graded.

    The intake holds the day's trades by Schwab's time of each: the same pairs, in the same
    order, as a plain pass over the messages makes (_trades_by_hand). INDUCED: the capture's
    calls with a lean at 15 minutes of 60 up (no capture holds one yet). Each call's end is
    looked up by hand (_end_by_hand) and is what the grader says, with the trade's price,
    Schwab's time of it and its age at the end. The calls on the minute: 12 ended above the
    call's price and 13 below, and the 15:45 call ends at the close: pending the official
    close, never scored by the last trade. So 12 of 25 right and squared errors of 12 x 0.4^2
    + 13 x 0.6^2 = 6.60. The first, 09:30:00 ET from 702.84: 703.50 traded 1.138 s before 09:45:00,
    up. Made 30 seconds later, as the live program makes them: 11 up and 14 down; the last
    has fewer than 15 minutes to the close and is not read.
    """
    state = _trades_taken()
    trades = state.day_trades(TK, DATE)
    by_hand = _trades_by_hand()
    assert list(zip(trades.trade_times_ms, trades.trade_prices, strict=True)) == by_hand
    assert len(by_hand) == TRADES_HELD
    assert state.day_trades(TK, "2026-12-12") == NO_TRADES
    assert state.day_trades("QQQ", DATE) == NO_TRADES
    # a start in the session replays the day's recorded messages through the same intake
    # (capture.replay_quotes): the trades it then grades by are the day's, by Schwab's times
    restarted = OrderFlowState()
    _feed_the_trades(restarted.take_recorded_quote)
    assert restarted.day_trades(TK, DATE) == trades
    leaning: list[CallSheet] = [{**s, "lean_near_up": 60.0} for s in SHEETS]
    ways = near_ways(leaning, trades, OVER)
    assert [(w["ended"], w["ended_price"], w["ended_trade_ms"]) for w in ways] == [
        _end_by_hand(sheet, by_hand) for sheet in leaning
    ]
    first = ways[0]
    assert (first["LAST_PRICE"], first["ended"], first["ended_price"]) == (702.84, ENDED_UP, 703.5)
    assert first["ended_age_sec"] == pytest.approx(1.138, abs=1e-6)
    assert near_way_day(ways, len(leaning)) == {
        "ways_said": 26,
        "ways_marked": 25,
        "ways_right": 12,
        "ways_squared_error": pytest.approx(6.60, abs=1e-9),
        "ways_tied": 0,
        "ways_stale": 0,
        "ways_missing": 0,
    }
    late: list[CallSheet] = [{**s, "call_ts": s["call_ts"] + 30.0} for s in leaning]
    inside = near_ways(late, trades, OVER)
    assert [(w["ended"], w["ended_price"], w["ended_trade_ms"]) for w in inside] == [
        _end_by_hand(sheet, by_hand) for sheet in late[:-1]
    ]
    assert [sum(w["ended"] == side for w in inside) for side in (ENDED_UP, ENDED_DOWN)] == [11, 14]
    # a lean of exactly 50 takes no side: scored, never right; a call with none said is none
    even: list[CallSheet] = [{**s, "lean_near_up": 50.0} for s in SHEETS]
    assert near_way_day(near_ways(even, trades, OVER), 26)["ways_right"] == 0
    assert near_ways(SHEETS, trades, OVER) == []
    assert near_ways([{**s, "lean_near_up": None} for s in SHEETS], trades, OVER) == []
    # a window not yet over is not read
    assert len(near_ways(leaning, trades, EARLY)) == len(near_read(leaning, EARLY)) < 26
    # INDUCED: the feed silent for the last 31 s of the first call's 15 minutes: its end is
    # stale, never an outcome, and the trade that was the latest is kept with its age
    end_ms = (leaning[0]["call_ts"] + NEAR_SEC) * 1000.0
    quiet = [t for t in by_hand if not end_ms - 31_000.0 < t[0] <= end_ms]
    times, prices = zip(*quiet, strict=True)
    (silent,) = near_ways(leaning[:1], DayTrades(times, prices), OVER)
    assert silent["ended"] == ENDED_STALE
    assert (silent["ended"], silent["ended_price"], silent["ended_trade_ms"]) == _end_by_hand(
        leaning[0], quiet
    )
    assert silent["ended_age_sec"] is not None and silent["ended_age_sec"] >= 31.0
    assert silent["ended_price"] is not None
    # the record keeps the day's sums and each call as graded; a day whose trades are not held
    # has every call missing
    mark = day_mark(DATE, late, BARS, OVER, trades)
    assert mark is not None and mark.get("near_ways") == inside
    assert mark is not None and mark.get("near_way_day") == {
        "ways_said": 26,
        "ways_marked": 25,
        "ways_right": 11,
        "ways_squared_error": pytest.approx(11 * 0.16 + 14 * 0.36, abs=1e-9),
        "ways_tied": 0,
        "ways_stale": 0,
        "ways_missing": 0,
    }
    unheld = day_mark(DATE, late, BARS, OVER, NO_TRADES)
    assert unheld is not None and unheld.get("near_way_day") == {
        "ways_said": 26,
        "ways_marked": 0,
        "ways_right": 0,
        "ways_squared_error": 0,
        "ways_tied": 0,
        "ways_stale": 0,
        "ways_missing": 25,
    }


@pytest.mark.usefixtures("feed")
def test_the_card_says_the_directions_session_and_record_and_each_calls_trade_on_its_hover():
    """INDUCED lean of 60 up on the day's calls, made 30 s past each quarter hour, as live.

    The live program holds the day's trades from its own intake. The direction tile's fourth
    line is the session: 26 calls said, 25 graded (96%), 11 right, squared error 6.80 / 25 =
    0.272 against 0.250 for 50% said of the same calls, 1 not read. Its hover has each call
    with the trade that graded it. The fifth is the record under the model's version now:
    this session with an earlier one (INDUCED: the same day's mark held as 2026-12-10's), 52
    said and 50 graded. The tile's own count stays the calls by the close.
    """
    late: list[CallSheet] = [
        {**s, "call_ts": s["call_ts"] + 30.0, "lean_near_up": 60.0} for s in SHEETS
    ]
    _hold_the_day(BARS, late)
    _feed_the_trades(lambda record: ofls.push_level_one("LEVELONE_EQUITIES", record))
    at = datetime.fromtimestamp(CLOSED + 180.0, ET)
    lines = push_report_card.report_card(TK, at)["way_tile"]["way_lines"]
    session = (
        "26 calls said · 25 graded (96% of them) · 11 right · error 0.272 against 0.250 for 50% "
        "said of the same calls · 1 " + UNSCORED_QUARTER
    )
    assert len(lines) == 5
    assert lines[3]["way_said_text"] == "Direction at 15 minutes, this session: " + session
    assert lines[4] == {
        "way_said_text": "Direction at 15 minutes, this model's record (1 session): " + session,
        "way_move_text": None,
        "way_move_tone": None,
        "way_right_text": None,
        "way_right_tone": None,
        "way_hover": None,
    }
    hover = str(lines[3]["way_hover"]).split("\n")
    assert len(hover) == 25
    assert hover[0] == (
        "08:30:30 CT: said up 60.0% from 702.84 → 702.65 traded 08:45:29 CT, 0.3 s before the "
        "end: down"
    )
    mark = day_mark(DATE, late, BARS, OVER, ofls.day_trades(TK, DATE))
    assert mark is not None
    _hold_marked(mark, "2026-12-10")
    # once the session has its mark it is read from it: a later day's start holds no trade of it
    _hold_marked(mark, DATE)
    ofls.clear_all_live_state()
    card = push_report_card.report_card(TK, at)
    # the lean's record over the two marked sessions has its line after the session's three
    assert card["way_tile"]["way_lines"][3]["way_said_text"] == (
        "Lean, this model's record (2 sessions): 2 calls said · 2 pending the official close"
    )
    assert card["way_tile"]["way_lines"][4] == lines[3]
    assert card["way_tile"]["way_lines"][5]["way_said_text"] == (
        "Direction at 15 minutes, this model's record (2 sessions): 52 calls said · 50 graded "
        "(96% of them) · 22 right · error 0.272 against 0.250 for 50% said of the same calls · 2 "
        + UNSCORED_QUARTER
    )
    # the tile counts none right: the calls by the close are pending the official close
    assert marked(late, BARS, OVER, NO_TRADES).ways_pending
    assert (card["way_tile"]["tile_value_text"], card["way_tile"]["tile_reason"]) == (
        None,
        push_report_card.WAY_PENDING,
    )
    ofls.clear_all_live_state()


@pytest.mark.usefixtures("feed")
def test_a_running_session_two_versions_made_is_none_of_this_models_record():
    """INDUCED: a session not marked yet, its first call made by the version before this one.

    On the live card, 2026-12-30 12:47 PM CT, four minutes after a deploy changed the model:
    "this model's record (1 session): 18 calls said", 17 of them the version before's. The
    session is graded and said whole; it is none of this model's record, as once it is marked.
    """
    late: list[CallSheet] = [
        {**s, "call_ts": s["call_ts"] + 30.0, "lean_near_up": 60.0, "lean_near_parts": _points(5.0)}
        for s in SHEETS
    ]
    _hold_the_day(
        BARS, [cast("CallSheet", {**late[0], "model_version": "2026-11-23.1"}), *late[1:]]
    )
    _feed_the_trades(lambda record: ofls.push_level_one("LEVELONE_EQUITIES", record))
    card = push_report_card.report_card(TK, datetime.fromtimestamp(CLOSED + 180.0, ET))
    said = [str(line["way_said_text"]) for line in card["way_tile"]["way_lines"]]
    assert [text for text in said if text.startswith("Direction at 15 minutes, this session: 26 ")]
    assert not [text for text in said if "this model's record" in text]
    assert card["family_lines"] == []
    ofls.clear_all_live_state()


@pytest.mark.usefixtures("feed")
def test_a_session_other_versions_made_is_read_from_its_mark_and_is_none_of_this_models_record():
    """INDUCED: the day's mark holds no one version of the model, read on a later day's start.

    On the record, 2026-12-29: the model changed inside the session, so the day's mark holds
    no version; a start after the ET day turned holds no trade of that day, and the card
    graded QQQ's 25 calls of the direction at 15 minutes again from nothing, "none graded
    yet · 25 with no trade held at the end", under "this model's record (1 session)", where
    the mark held 24 graded and 12 right. A session shown is read from its own mark, as it
    was graded, whatever version made its calls, and is of this model's record only when its
    mark is of the model's version now: a day another version made grades the formulas that
    made it (operator 2026-12-26). Here the record is the earlier session alone (INDUCED:
    the same day's mark held as 2026-12-10's, under the model's version).
    """
    late: list[CallSheet] = [
        {**s, "call_ts": s["call_ts"] + 30.0, "lean_near_up": 60.0} for s in SHEETS
    ]
    _hold_the_day(BARS, late)
    _feed_the_trades(lambda record: ofls.push_level_one("LEVELONE_EQUITIES", record))
    at = datetime.fromtimestamp(CLOSED + 180.0, ET)
    graded = push_report_card.report_card(TK, at)["way_tile"]["way_lines"][3]
    session = (
        "26 calls said · 25 graded (96% of them) · 11 right · error 0.272 against 0.250 for 50% "
        "said of the same calls · 1 " + UNSCORED_QUARTER
    )
    assert graded["way_said_text"] == "Direction at 15 minutes, this session: " + session
    mark = day_mark(DATE, late, BARS, OVER, ofls.day_trades(TK, DATE))
    assert mark is not None and mark.get("model_version") == MODEL_VERSION
    _hold_marked(mark, "2026-12-10")
    _hold_marked(cast("DayMark", {**mark, "model_version": None}), DATE)
    ofls.clear_all_live_state()
    card = push_report_card.report_card(TK, at)
    lines = card["way_tile"]["way_lines"]
    assert graded in lines
    said = [str(line["way_said_text"]) for line in lines]
    assert "Direction at 15 minutes, this model's record (1 session): " + session in said
    assert "Lean, this model's record (1 session): 1 call said · 1 pending the official close" in (
        said
    )
    assert not [text for text in said if "(2 sessions)" in text]
    assert not [text for text in said if "no trade held at the end" in text]
    ofls.clear_all_live_state()


@pytest.mark.usefixtures("feed")
def test_the_card_grades_the_order_flow_as_a_family_of_the_models_run():
    """INDUCED: each call's lean is 60 up, the order flow's push +20 points of it (40 without).

    The model's lines stand as they are: 25 graded, 11 right, error 0.272, and no line of a
    forecast beside the model's is drawn. The order flow is graded as every family is, by
    the same 25 calls with it against without it: without it each call said 40, so the
    other side, and its squared error is (11 x 0.36 + 14 x 0.16) / 25 = 0.248 against 0.272
    with it. The dealers and today's realized variance moved no odds: the same error.
    """
    late: list[CallSheet] = [
        {
            **s,
            "call_ts": s["call_ts"] + 30.0,
            "lean_near_up": 60.0,
            "lean_near_parts": _points(0.0, (20.0, 0.5)),
            "flow_push": 0.01,
        }
        for s in SHEETS
    ]
    _hold_the_day(BARS, late)
    _feed_the_trades(lambda record: ofls.push_level_one("LEVELONE_EQUITIES", record))
    at = datetime.fromtimestamp(CLOSED + 180.0, ET)
    card = push_report_card.report_card(TK, at)
    lines = card["way_tile"]["way_lines"]
    assert len(lines) == 5
    assert lines[3]["way_said_text"] == (
        "Direction at 15 minutes, this session: 26 calls said · 25 graded (96% of them) · 11 "
        "right · error 0.272 against 0.250 for 50% said of the same calls · 1 " + UNSCORED_QUARTER
    )
    assert not [line for line in lines if "order flow" in str(line["way_said_text"])]
    same = "25 graded calls · error 0.272 with it, 0.272 without it · the same on 1"
    assert [line["way_said_text"] for line in card["family_lines"]] == [
        f"Dealer positions, direction at 15 minutes, this model's record (1 session): {same}",
        "Today's realized variance, direction at 15 minutes, this model's record (1 session): "
        + same,
        "Order flow, direction at 15 minutes, this model's record (1 session): 25 graded calls "
        "· error 0.272 with it, 0.248 without it · lower with it on 0 of 1 session (a coin "
        "gives 0 or more 100% of the time)",
    ]
    assert card["family_lines"][2]["way_hover"] == (
        "Fri Dec 11: 25 calls · error 0.272 with it, 0.248 without it"
    )
    ofls.clear_all_live_state()


def test_every_minute_of_the_last_15_keeps_its_first_call_for_the_grade():
    """INDUCED (the audit's case): calls each 20 s from 15:46:00 to 15:59:40 ET, as a page sends.

    What holds the session's calls keeps each closing minute's first, so the grade reads one
    call a minute of the 14 minutes left: 14 said, none lost to the quarter hour's first.
    Each ends at the close: pending the official close, none scored by the last trade.
    Before, the 15:45 quarter hour kept its first call and the newest alone.
    """
    made = 0
    for second in range(15 * 3600 + 46 * 60, 16 * 3600, 20):
        called = _ms(second // 3600, second % 3600 // 60, second % 60) / 1000.0
        sheet = cast(
            "CallSheet",
            {
                **SHEETS[0],
                "call_ts": called,
                "LAST_PRICE": 700.0,
                "lean_near_up": 60.0,
                "near_seconds": CLOSED - called,
                "near_end_ts": CLOSED,
            },
        )
        matrix_record_store.add_call(TK, DATE, sheet)
        made += 1
    assert made == 42
    _day, held = matrix_record_store.calls(TK)
    minutes = [s["call_ts"] for s in held if s["call_ts"] % 60.0 == 0.0]
    assert len(minutes) == 14
    assert len(held) == 15  # and the newest, 15:59:40
    trades = DayTrades((_ms(15, 59, 58),), (700.10,))
    done = marked(held, BARS, OVER, trades)
    assert done.closing_near["near_way_day"]["ways_said"] == 14
    assert done.closing_near["near_way_day"]["ways_marked"] == 0
    assert [way["ended"] for way in done.closing_near["near_ways"]] == [ENDED_PENDING] * 14


def test_a_call_still_pending_30_days_after_it_was_said_is_undetermined_and_the_card_says_so():
    """INDUCED: a call at 15:55:22 ET to the close, read 30 days later and a second past that.

    The call is kept as it was graded, pending; how it stands is told from its time: pending
    through the 30th day, undetermined after it (operator 2026-12-27). The card counts it
    undetermined on both lines and says so on the call's hover; before the deadline it is
    pending. A call that ended up is as it ended whenever it is read.
    """
    called = _ms(15, 55, 22) / 1000.0
    sheet = cast(
        "CallSheet",
        {
            **SHEETS[0],
            "call_ts": called,
            "LAST_PRICE": 700.0,
            "lean_near_up": 60.0,
            "near_seconds": CLOSED - called,
            "near_end_ts": CLOSED,
        },
    )
    trades = DayTrades((_ms(15, 59, 58),), (700.10,))
    (way,) = near_ways([sheet], trades, OVER, closing_read)
    deadline = called + 30 * 86400.0
    assert way["ended"] == ENDED_PENDING
    # with no trade of the day held it is pending all the same, never missing
    (bare,) = near_ways([sheet], NO_TRADES, OVER, closing_read)
    assert (bare["ended"], bare["ended_price"]) == (ENDED_PENDING, None)
    assert close_outcome(way, deadline) == ENDED_PENDING
    assert close_outcome(way, deadline + 1.0) == ENDED_UNDETERMINED
    assert close_outcome({**way, "ended": ENDED_UP}, deadline + 1.0) == ENDED_UP
    day = near_way_day([way], 1)
    said = ("Direction to the close", push_report_card.UNREAD_CLOSING)
    early = push_report_card._group_lines(said, (day, [way]), [], deadline)
    assert early[0]["way_said_text"].endswith(
        "none graded yet · 1 " + push_report_card.UNREAD_CLOSING
    )
    late = push_report_card._group_lines(said, (day, [way]), [(day, [way])], deadline + 1.0)
    lapsed = "undetermined (the official close was not verified within 30 days of the session)"
    assert late[0]["way_said_text"] == (
        f"Direction to the close, this session: 1 call said · none graded yet · 1 {lapsed}: "
        "never scored"
    )
    assert late[1]["way_said_text"] == (
        "Direction to the close, this model's record (2 sessions): 2 calls said · none graded "
        f"yet · 2 {lapsed}: never scored"
    )
    assert late[0]["way_hover"] is not None and late[0]["way_hover"].endswith(
        f"{lapsed}: never scored"
    )


def test_a_restart_holds_every_closing_minutes_first_call_again(tmp_path):
    """INDUCED: the same 42 calls stored by the Recorder, then a start reads them back.

    The start holds what the running program held: each of the 14 closing minutes' first
    call and the newest, by the store's one rule. Before, the reload kept a quarter hour's
    first and the newest alone, so a restart lost 13 of the 14 for the grade.
    """
    path = tmp_path / "ed.db"
    writer = recorder(path)
    handed = []
    # and the quarter hour's own call at 15:45:00, of 15 whole minutes, with the first of the
    # time left to the close a second after it: one clock minute, two horizons, both held
    seconds = [15 * 3600 + 45 * 60, 15 * 3600 + 45 * 60 + 1]
    for second in [*seconds, *range(15 * 3600 + 46 * 60, 16 * 3600, 20)]:
        called = _ms(second // 3600, second % 3600 // 60, second % 60) / 1000.0
        sheet = {
            **SHEETS[0],
            "call_ts": called,
            "horizon_sec": CLOSED - called,
            "near_seconds": min(CLOSED - called, NEAR_SEC),
            "near_end_ts": min(CLOSED, called + NEAR_SEC),
        }
        matrix_record_store.add_call(TK, DATE, cast("CallSheet", sheet))
        handed.append(
            writer.store_matrix_call(
                {
                    "call_ts": called,
                    "call_et_date": DATE,
                    "ticker": TK,
                    "call_sheet": sheet,
                    "matrix_answer": None,
                }
            )
        )
    assert all(one.done_event.wait(30.0) for one in handed)
    held = matrix_record_store.calls(TK)
    assert len(held[1]) == 17
    assert [closing_call(s) for s in held[1][:2]] == [False, True]
    with matrix_record_store._lock:
        matrix_record_store._calls.clear()
    server._load_stored_matrix_record(path)
    assert matrix_record_store.calls(TK) == held


def test_a_call_inside_the_final_15_minutes_is_kept_apart_and_waits_for_the_official_close():
    """INDUCED: a call at 15:55:22 ET from 700.00, 4m 38s to the close (guidelines v1.1).

    Its near window is those 278 seconds and ends at the close. It said 60% up, the order
    flow's push +10 points of it. The last trade before the close, 700.10 at 15:59:58, is kept
    as the candidate; one after the close (699.00 at 16:00:03) is never read. It is no call
    of a whole 15 minutes (near_read holds none of it) and is read with its like once the
    close can be judged (closing_read). Its direction is the official close's to settle
    (guidelines v1.1), and which Schwab field that is has not been verified, so it is
    pending and never scored by that trade (operator 2026-12-27); so the order flow, a
    family of its run, has no graded call of the direction to the close until the close
    settles it: then 1, (0.60 - 1)^2 = 0.16 with it against (0.50 - 1)^2 = 0.25 without.
    A call of 15 whole minutes is not a closing call.
    """
    called = _ms(15, 55, 22) / 1000.0
    base = cast("CallSheet", {**SHEETS[0], "call_ts": called, "LAST_PRICE": 700.0})
    sheet: CallSheet = {
        **base,
        "lean_near_up": 60.0,
        "lean_near_parts": _points(0.0, (10.0, 0.5)),
        "near_seconds": CLOSED - called,
        "near_end_ts": CLOSED,
    }
    assert sheet["near_seconds"] == 278.0
    assert closing_call(sheet)
    assert near_end(sheet) == CLOSED
    assert near_read([sheet], OVER) == []
    assert closing_read([sheet], OVER) == [sheet]
    assert closing_read([sheet], Hours(OPENED, CLOSED, CLOSED)) == []
    trades = DayTrades((_ms(15, 59, 58), _ms(16, 0, 3)), (700.10, 699.0))
    assert near_ways([sheet], trades, OVER) == []
    (way,) = near_ways([sheet], trades, OVER, closing_read)
    assert (way["ended"], way["ended_price"], way["ended_age_sec"]) == (ENDED_PENDING, 700.10, 2.0)
    assert not way_judged(way)
    assert way.get("lean_near_parts") == _points(0.0, (10.0, 0.5))
    # the session's mark keeps each group apart: the model's whole-window calls hold neither
    done = marked([sheet], BARS, OVER, trades)
    assert done.near_ways == [] and done.near_ways_said == 0
    assert done.closing_near["near_way_day"]["ways_said"] == 1
    assert done.closing_near["near_way_day"]["ways_marked"] == 0
    assert done.closing_near["near_way_day"]["ways_squared_error"] == 0
    waiting = {
        day["family_graded"]: day
        for day in family_days(done)
        if day["family_score"] == FAMILY_CLOSING
    }
    assert set(waiting) == set(FAMILIES)
    assert waiting[ORDER_FLOW]["family_calls"] == 0
    mark = day_mark(DATE, [sheet], BARS, OVER, trades)
    assert mark is not None
    settled_families = settled_day(mark, 700.44).get("family_days")
    assert settled_families is not None
    closed_up = {
        day["family_graded"]: day
        for day in settled_families
        if day["family_score"] == FAMILY_CLOSING
    }
    assert closed_up[ORDER_FLOW]["family_calls"] == 1
    assert closed_up[ORDER_FLOW]["family_squared_error"] == pytest.approx(0.16)
    assert closed_up[ORDER_FLOW]["family_without_squared_error"] == pytest.approx(0.25)
    assert closed_up[LEVERAGED_FUNDS]["family_calls"] == 0
    whole: CallSheet = {
        **base,
        "call_ts": _ms(10, 0, 1) / 1000.0,
        "lean_near_up": 60.0,
        "near_seconds": 900.0,
        "near_end_ts": _ms(10, 15, 1) / 1000.0,
    }
    assert not closing_call(whole)
    assert near_read([whole], OVER) == [whole]
    assert closing_read([whole], OVER) == []
    # a call the model made without the leveraged funds is graded with every call and,
    # apart, with its own kind; one made with them, or kept before the field, is in no such group
    alone: CallSheet = {
        **whole,
        "call_ts": _ms(10, 20, 1) / 1000.0,
        "near_end_ts": _ms(10, 35, 1) / 1000.0,
        "lean_without_said": "without funds",
    }
    assert part_out_calls([whole, {**whole, "lean_without_said": None}, alone]) == [alone]
    both = marked([whole, alone], BARS, OVER, trades)
    assert both.near_ways_said == 2
    assert both.part_out_near["near_way_day"]["ways_said"] == 1
    assert [way["call_ts"] for way in both.part_out_near["near_ways"]] == [alone["call_ts"]]
    assert marked([whole], BARS, OVER, trades).part_out_near["near_way_day"]["ways_said"] == 0


def _beside(sheet: CallSheet) -> tuple[float, float]:
    """Return the strikes beside the one nearest `sheet`'s price: (the upper, the lower)."""
    strikes = sorted(strikes_of(sheet))
    at = strikes.index(min(strikes, key=lambda k: abs(k - sheet["LAST_PRICE"])))
    return strikes[at + 1], strikes[at - 1]


def _setups(priced: float | None = 52.0) -> list[CallSheet]:
    """INDUCED: the day's calls, each saying the strike above its price's own is touched first.

    60% said of it against the strike below, the options' own odds `priced`: the capture's
    calls were made before the first-touch call was kept with a call (2026-12-28).
    """
    return [
        {
            **sheet,
            "target_strike": _beside(sheet)[0],
            "wrong_if_strike": _beside(sheet)[1],
            "target_odds": 60.0,
            "target_priced_odds": priced,
        }
        for sheet in SHEETS
    ]


def test_the_setup_is_graded_by_which_of_its_two_strikes_the_bars_show_traded_first():
    """SPY's 26 calls of 2026-12-11 on its own 1-minute bars: the upper strike first in 13.

    By hand, each strike apart: the first raw bar from the call to the close whose high
    reached the upper strike, and the first whose low reached the lower one; the earlier
    tells the call. The 09:45 call (703.50, 704 before 702) is right at 09:50; the 10:15
    call (703.9057, 705 before 703) is wrong at 10:16. 60% said of each: 13 x 0.16 + 13 x
    0.36 = 6.76; the options' own 52%: 13 x 0.2304 + 13 x 0.2704 = 6.5104.
    """
    sheets = _setups()
    calls = first_calls(sheets, BARS, OVER)
    by_hand = []
    for sheet in sheets:
        upper, lower = _beside(sheet)
        rose = _traded(upper, sheet["LAST_PRICE"], sheet["call_ts"], CLOSED)
        fell = _traded(lower, sheet["LAST_PRICE"], sheet["call_ts"], CLOSED)
        touched = [(at, first) for at, first in ((rose, FIRST_TARGET), (fell, FIRST_WRONG)) if at]
        assert touched and rose != fell, "each call is told: not vacuous"
        by_hand.append(min(touched)[::-1])
    assert [(c["first_touched"], c["first_touch_ts"]) for c in calls] == by_hand
    at = {datetime.fromtimestamp(c["call_ts"], ET).strftime("%H:%M"): c for c in calls}
    assert (at["09:45"]["LAST_PRICE"], at["09:45"]["target_strike"]) == (703.5, 704.0)
    assert at["09:45"]["first_touched"] == FIRST_TARGET
    assert at["09:45"]["first_touch_ts"] == at["09:45"]["call_ts"] + 300.0
    assert (at["10:15"]["target_strike"], at["10:15"]["wrong_if_strike"]) == (705.0, 703.0)
    assert at["10:15"]["first_touched"] == FIRST_WRONG
    assert at["10:15"]["first_touch_ts"] == at["10:15"]["call_ts"] + 60.0
    day = first_day(calls, firsts_said(sheets))
    assert day == {
        "firsts_said": 26,
        "firsts_marked": 26,
        "firsts_right": 13,
        "firsts_squared_error": pytest.approx(6.76),
        "firsts_priced_squared_error": pytest.approx(6.5104),
        "firsts_neither": 0,
        "firsts_untold": 0,
    }
    # a call kept before the field said none: it is no call of the setup, and is not counted
    assert first_calls(SHEETS, BARS, OVER) == [] and firsts_said(SHEETS) == 0
    # one graded call with no options' own odds: no baseline of the session, never one over some
    mixed = first_day([*calls[:1], {**calls[1], "target_priced_odds": None}], 2)
    assert "firsts_priced_squared_error" not in mixed
    done = marked(sheets, BARS, OVER, NO_TRADES)
    assert (list(done.first_calls), done.firsts_said) == (calls, 26)
    mark = day_mark(DATE, sheets, BARS, OVER, NO_TRADES)
    assert mark is not None
    assert (mark.get("first_day"), mark.get("first_calls")) == (day, calls)


def test_a_setup_the_bars_cannot_tell_is_counted_and_one_still_open_waits():
    """The 12:30 call (708.73: 710 before 708) on the day's bars: 710 traded first, at 13:10.

    Not told, each on the same real bars: said 30 s into 10:30, whose own bar traded at 706
    (the touch may lie before the call); both strikes inside one bar (INDUCED strikes: the
    12:30 bar's own high and low); a minute before the touch not held (the 12:45 bar left
    out). With strikes no bar reached (INDUCED: 720 and 690) neither traded by the close:
    counted, never scored. Read at 12:50 with the bars to then, the call still waits: it is
    said, and no grade is made of it.
    """
    sheets = {datetime.fromtimestamp(s["call_ts"], ET).strftime("%H:%M"): s for s in _setups()}
    noon = sheets["12:30"]
    strikes = (noon.get("target_strike"), noon.get("wrong_if_strike"))
    assert (noon["LAST_PRICE"], strikes) == (708.73, (710.0, 708.0))
    assert first_of_two(noon["call_ts"], (710.0, 708.0), BARS, OVER) == (
        FIRST_TARGET,
        noon["call_ts"] + 2400.0,
    )
    # the wrong strike named as the target is the same touch, read as wrong
    assert first_of_two(noon["call_ts"], (708.0, 710.0), BARS, OVER) == (
        FIRST_WRONG,
        noon["call_ts"] + 2400.0,
    )
    half = sheets["10:30"]
    assert first_of_two(half["call_ts"], (706.0, 704.0), BARS, OVER) == (
        FIRST_TARGET,
        half["call_ts"],
    )
    assert first_of_two(half["call_ts"] + 30.0, (706.0, 704.0), BARS, OVER) == (FIRST_UNTOLD, None)
    own = next(bar for bar in BARS if bar.bar_start_ts == noon["call_ts"])
    assert first_of_two(noon["call_ts"], (own.HIGH_PRICE, own.LOW_PRICE), BARS, OVER) == (
        FIRST_UNTOLD,
        None,
    )
    gap = [bar for bar in BARS if bar.bar_start_ts != noon["call_ts"] + 900.0]
    assert first_of_two(noon["call_ts"], (710.0, 708.0), gap, OVER) == (FIRST_UNTOLD, None)
    assert first_of_two(noon["call_ts"], (720.0, 690.0), BARS, OVER) == (FIRST_NEITHER, None)
    # read at 12:50, 40 minutes before the touch: the call waits, and is one of those said
    then = Hours(OPENED, CLOSED, noon["call_ts"] + 1200.0)
    so_far = [bar for bar in BARS if bar.bar_start_ts < noon["call_ts"] + 1200.0]
    assert first_of_two(noon["call_ts"], (710.0, 708.0), so_far, then) is None
    assert first_calls([noon], so_far, then) == []
    odd: list[CallSheet] = [
        {**noon, "target_strike": 720.0, "wrong_if_strike": 690.0},
        {**half, "call_ts": half["call_ts"] + 30.0},
        noon,
    ]
    day = first_day(first_calls(odd, BARS, OVER), firsts_said(odd))
    assert (day["firsts_said"], day["firsts_marked"], day["firsts_right"]) == (3, 1, 1)
    assert (day["firsts_neither"], day["firsts_untold"]) == (1, 1)
    assert push_report_card._firsts_words(day) == (
        "3 calls said · 1 graded (33% of them) · 1 right · error 0.160 against 0.230 for the "
        "options' own odds of the same calls · 1 with neither strike traded by the close "
        "(counted, never scored) · 1 " + push_report_card.FIRST_UNTOLD_SAID
    )
    waiting = first_day(first_calls([noon], so_far, then), 1)
    assert push_report_card._firsts_words(waiting) == (
        "1 call said · none graded yet · 1 waiting for a touch"
    )


def test_the_card_says_the_setups_session_and_record_and_each_calls_touch_on_its_hover():
    """INDUCED setups of 60% on the day's calls (_setups): the card's two lines after the rest.

    The session: 26 said, 26 graded, 13 right, error 6.76 / 26 = 0.260 against 6.5104 / 26 =
    0.250 for the options' own odds. Its hover has each call with the strike that traded
    first and when. The record is the sessions marked under the model's version now, as one
    (INDUCED: the same day's mark held as 2026-12-10's): 52 said, 26 right. A day whose calls
    said no setup has neither line.
    """
    _hold_the_day(BARS, _setups())
    at = datetime.fromtimestamp(CLOSED + 180.0, ET)
    lines = push_report_card.report_card(TK, at)["way_tile"]["way_lines"]
    name = "Setup: the target strike traded before the strike that proves it wrong"
    session = (
        "26 calls said · 26 graded (100% of them) · 13 right · error 0.260 against 0.250 for "
        "the options' own odds of the same calls"
    )
    assert [line["way_said_text"] for line in lines[-2:]] == [
        f"{name}, this session: {session}",
        f"{name}, this model's record (1 session): {session}",
    ]
    hover = str(lines[-2]["way_hover"]).split("\n")
    assert len(hover) == 26 and lines[-1]["way_hover"] is None
    assert hover[1] == (
        "08:45:00 CT: said 704 before 702 60.0% from 703.50 → 08:50:00 CT, 704 traded first: right"
    )
    assert hover[3] == (
        "09:15:00 CT: said 705 before 703 60.0% from 703.91 → 09:16:00 CT, 703 traded first: wrong"
    )
    mark = day_mark(DATE, _setups(), BARS, OVER, NO_TRADES)
    assert mark is not None
    _hold_marked(mark, "2026-12-10")
    record = push_report_card.report_card(TK, at)["way_tile"]["way_lines"][-1]
    assert record["way_said_text"] == (
        f"{name}, this model's record (2 sessions): 52 calls said · 52 graded (100% of them) · "
        "26 right · error 0.260 against 0.250 for the options' own odds of the same calls"
    )
    ofls.clear_all_live_state()


def test_a_sessions_mark_keeps_each_read_with_what_followed():
    """INDUCED: a held READ that went on and a failed one that came back, as the day's.

    The mark keeps each as handed, and their sum under the rule's version; a session with no
    READ keeps none and a sum of none.
    """
    held: ReadFollowed = {
        "read_ts": OPENED + 600.0,
        "read_level": 704.0,
        "read_state": HELD,
        "read_side": "above",
        "read_opposed": False,
        "read_mid": 704.06,
        "read_beyond": 704.12,
        "read_followed": WENT_ON,
        "read_followed_ms": (OPENED + 606.0) * 1000.0,
        "read_followed_price": 704.13,
    }
    failed: ReadFollowed = {**held, "read_state": FAILED, "read_followed": CAME_BACK}
    mark = day_mark(DATE, SHEETS, BARS, OVER, NO_TRADES, [held, failed])
    assert mark is not None
    assert mark.get("reads_followed") == [held, failed]
    assert mark.get("reads_day") == {
        "read_version": READ_VERSION,
        "reads_said": 2,
        "reads_went_on": 1,
        "reads_came_back": 1,
    }
    none = day_mark(DATE, SHEETS, BARS, OVER, NO_TRADES)
    assert none is not None
    assert none.get("reads_followed") == []
    assert none.get("reads_day") == {
        "read_version": READ_VERSION,
        "reads_said": 0,
        "reads_went_on": 0,
        "reads_came_back": 0,
    }


#: INDUCED: a call's family points, the dealers adding `dealers` points to the odds said,
#: today's realized variance a measured 0, the leveraged funds no family of the run, and
#: the order flow's (points, error) `flow`: no family of it while no push is known
def _points(dealers: float, flow: tuple[float | None, float | None] = (None, None)) -> FamilyPoints:
    return {
        "dealer_points": dealers,
        "realized_points": 0.0,
        "funds_points": None,
        "flow_points": flow[0],
        "dealer_points_error": 0.5,
        "realized_points_error": 0.0,
        "funds_points_error": None,
        "flow_points_error": flow[1],
    }


def test_a_family_is_graded_by_the_same_calls_with_it_against_without_it():
    """INDUCED calls, each by hand: the odds said, the family's points on them, what happened.

    60% said and it happened, the dealers +5 points of it: without them 55%. 40% said and it
    did not, the dealers -10: without them 50%. A third call holds no points and is no call
    of any family's grade. With the dealers (0.6 - 1)² + (0.4 - 0)² = 0.32; without them
    (0.55 - 1)² + (0.5 - 0)² = 0.4525. Today's realized variance moved neither odds: its two
    errors are the same number. The funds had no run: no call, never a 0 of their own.
    """
    calls: list[tuple[float, FamilyPoints | None, bool]] = [
        (60.0, _points(5.0), True),
        (40.0, _points(-10.0), False),
        (70.0, None, True),
    ]
    dealers = family_day(DEALERS, FAMILY_WAY, calls)
    assert (dealers["family_graded"], dealers["family_score"], dealers["family_calls"]) == (
        DEALERS,
        FAMILY_WAY,
        2,
    )
    assert dealers["family_squared_error"] == pytest.approx(0.32, abs=1e-12)
    assert dealers["family_without_squared_error"] == pytest.approx(0.4525, abs=1e-12)
    realized = family_day(REALIZED, FAMILY_WAY, calls)
    assert realized["family_calls"] == 2
    assert realized["family_squared_error"] == realized["family_without_squared_error"]
    assert family_day(LEVERAGED_FUNDS, FAMILY_WAY, calls) == {
        "family_graded": LEVERAGED_FUNDS,
        "family_score": FAMILY_WAY,
        "family_calls": 0,
        "family_squared_error": 0,
        "family_without_squared_error": 0,
    }


def test_a_sessions_mark_grades_each_family_in_the_direction_and_in_both_touches():
    """INDUCED points on the day's calls: +10 from the dealers on the near odds of up (60).

    And on each strike's two odds of a touch, +4 and +2. The session's mark holds a FamilyDay
    a family a score, read from the calls each score graded: the direction's 25 graded calls
    (6.80 with the dealers; without them 50% said of each, 25 × 0.25 = 6.25), the near
    touches and the touches by the close, each judged call with the window's own points
    (said less 4, said less 2), recomputed here from the judged calls themselves. A call
    kept before the field holds no points and is graded for no family.
    """
    late: list[CallSheet] = [
        {
            **s,
            "call_ts": s["call_ts"] + 30.0,
            "lean_near_up": 60.0,
            "lean_near_parts": _points(10.0),
            "strike_calls": [
                {**call, "touch_near_parts": _points(4.0), "touch_close_parts": _points(2.0)}
                for call in s["strike_calls"]
            ],
        }
        for s in SHEETS
    ]
    trades = _trades_taken().day_trades(TK, DATE)
    done = marked(late, BARS, OVER, trades)
    assert all(way.get("lean_near_parts") == _points(10.0) for way in done.near_ways)
    assert done.near_judged and done.close_judged
    assert {j.family_points["dealer_points"] for j in done.near_judged if j.family_points} == {4.0}
    assert {j.family_points["dealer_points"] for j in done.close_judged if j.family_points} == {2.0}
    mark = day_mark(DATE, late, BARS, OVER, trades)
    assert mark is not None
    kept = mark.get("family_days")
    assert kept is not None
    days = {(day["family_graded"], day["family_score"]): day for day in kept}
    assert set(days) == {(f, s) for f in FAMILIES for s in FAMILY_SCORES}
    way = days[DEALERS, FAMILY_WAY]
    assert way["family_calls"] == 25
    assert way["family_squared_error"] == pytest.approx(6.80, abs=1e-9)
    assert way["family_without_squared_error"] == pytest.approx(6.25, abs=1e-9)
    for graded_in, judged, points in (
        (FAMILY_NEAR, done.near_judged, 4.0),
        (FAMILY_CLOSE, done.close_judged, 2.0),
    ):
        day = days[DEALERS, graded_in]
        assert day["family_calls"] == len(judged) > 0
        assert day["family_squared_error"] == pytest.approx(
            sum(j.error(j.said_odds) for j in judged), abs=1e-9
        )
        assert day["family_without_squared_error"] == pytest.approx(
            sum(j.error(j.said_odds - points) for j in judged), abs=1e-9
        )
        assert day["family_squared_error"] != day["family_without_squared_error"]
        assert days[LEVERAGED_FUNDS, graded_in]["family_calls"] == 0
    # the day's calls as recorded, before the field: no family is graded, never a 0 error read
    plain = day_mark(DATE, SHEETS, BARS, OVER, trades)
    assert plain is not None
    bare = plain.get("family_days")
    assert bare is not None and {day["family_calls"] for day in bare} == {0}


@pytest.mark.usefixtures("feed")
def test_the_card_says_each_familys_record_with_it_against_without_it():
    """INDUCED points of +10 from the dealers on the day's near calls of up, said at 60.

    The card's family lines, one a family a score that has a graded call: the dealers in the
    direction at 15 minutes, 25 graded calls, error 6.80 / 25 = 0.272 with them against 6.25
    / 25 = 0.250 without (50% said of each): lower with them on 0 of 1 session. Today's
    realized variance moved no odds: the same error, the same on 1 session. The funds had no
    run and the strikes' calls hold no points (kept before the field): no line of either.
    The record is that session with every other marked under the model's version now
    (INDUCED: the same day's mark held as 2026-12-10's), each session on the line's hover.
    """
    late: list[CallSheet] = [
        {
            **s,
            "call_ts": s["call_ts"] + 30.0,
            "lean_near_up": 60.0,
            "lean_near_parts": _points(10.0),
        }
        for s in SHEETS
    ]
    at = datetime.fromtimestamp(CLOSED + 180.0, ET)
    _hold_the_day(BARS, late)
    _feed_the_trades(lambda record: ofls.push_level_one("LEVELONE_EQUITIES", record))
    card = push_report_card.report_card(TK, at)
    assert card["family_rule_text"] == push_report_card.FAMILY_RULE
    assert [line["way_said_text"] for line in card["family_lines"]] == [
        "Dealer positions, direction at 15 minutes, this model's record (1 session): 25 graded "
        "calls · error 0.272 with it, 0.250 without it · lower with it on 0 of 1 session (a "
        "coin gives 0 or more 100% of the time)",
        "Today's realized variance, direction at 15 minutes, this model's record (1 session): "
        "25 graded calls · error 0.272 with it, 0.272 without it · the same on 1",
    ]
    assert card["family_lines"][0]["way_hover"] == (
        "Fri Dec 11: 25 calls · error 0.272 with it, 0.250 without it"
    )
    mark = day_mark(DATE, late, BARS, OVER, ofls.day_trades(TK, DATE))
    assert mark is not None
    _hold_marked(mark, "2026-12-10")
    record = push_report_card.report_card(TK, at)["family_lines"][0]
    assert record["way_said_text"] == (
        "Dealer positions, direction at 15 minutes, this model's record (2 sessions): 50 graded "
        "calls · error 0.272 with it, 0.250 without it · lower with it on 0 of 2 sessions (a "
        "coin gives 0 or more 100% of the time)"
    )
    assert str(record["way_hover"]).split("\n") == [
        "Thu Dec 10: 25 calls · error 0.272 with it, 0.250 without it",
        "Fri Dec 11: 25 calls · error 0.272 with it, 0.250 without it",
    ]
    # INDUCED: the session shown marked under no one version of the model (the model changed
    # inside it, as on 2026-12-29): it is none of this model's record, the earlier one alone is
    _hold_marked(cast("DayMark", {**mark, "model_version": None}), DATE)
    alone = push_report_card.report_card(TK, at)["family_lines"][0]
    assert alone["way_said_text"] == (
        "Dealer positions, direction at 15 minutes, this model's record (1 session): 25 graded "
        "calls · error 0.272 with it, 0.250 without it · lower with it on 0 of 1 session (a "
        "coin gives 0 or more 100% of the time)"
    )
    assert alone["way_hover"] == "Thu Dec 10: 25 calls · error 0.272 with it, 0.250 without it"
    ofls.clear_all_live_state()


@pytest.mark.usefixtures("feed")
def test_the_card_says_no_family_of_this_version_is_graded_when_another_version_made_the_session():
    """INDUCED: the one marked session holds its families' points under no one version.

    As 2026-12-29 stood on 2026-12-30: its calls hold each family's points and were graded,
    but more than one version of the model made them, so no line of this model's record
    counts them, and the card says so in place of "no graded call holds a family's points".
    """
    late: list[CallSheet] = [
        {
            **s,
            "call_ts": s["call_ts"] + 30.0,
            "lean_near_up": 60.0,
            "lean_near_parts": _points(10.0),
        }
        for s in SHEETS
    ]
    at = datetime.fromtimestamp(CLOSED + 180.0, ET)
    _hold_the_day(BARS, late)
    _feed_the_trades(lambda record: ofls.push_level_one("LEVELONE_EQUITIES", record))
    assert push_report_card.report_card(TK, at)["family_lines"]
    mark = day_mark(DATE, late, BARS, OVER, ofls.day_trades(TK, DATE))
    assert mark is not None and mark.get("family_days")
    _hold_marked(cast("DayMark", {**mark, "model_version": None}), DATE)
    card = push_report_card.report_card(TK, at)
    assert (card["family_lines"], card["family_rule_text"]) == (
        [],
        "No graded call of this model's version holds a family's points yet: they are kept "
        "with each call from 2026-12-28 and graded as its window passes, and a session another "
        "version of the model made is none of this record.",
    )
    ofls.clear_all_live_state()


@pytest.mark.usefixtures("feed")
def test_the_card_says_why_no_family_is_graded_while_no_call_holds_its_points():
    """The day's calls as recorded, kept before the field: no family line, and why is said."""
    _hold_the_day(BARS)
    card = push_report_card.report_card(TK, datetime.fromtimestamp(CLOSED + 180.0, ET))
    assert (card["family_lines"], card["family_rule_text"]) == (
        [],
        push_report_card.NO_FAMILY_GRADED,
    )
    ofls.clear_all_live_state()


def test_the_official_close_settles_each_call_that_waited_for_it():
    """INDUCED: a call at 15:55:22 ET from 700.00, 60% up, to the close; closes by hand.

    A close above the call's price tells it up, below it down, at it a tie, and the close is
    kept beside it; with no close verified it is as graded, and so is a call a trade already
    told. Its group is summed again: 1 graded, right, squared error (0.60 - 1)^2 = 0.16. A
    call's side is right when the price moved to the close on that side, and a move of 0 is
    neither.
    """
    called = _ms(15, 55, 22) / 1000.0
    sheet = cast(
        "CallSheet",
        {
            **SHEETS[0],
            "call_ts": called,
            "LAST_PRICE": 700.0,
            "lean_near_up": 60.0,
            "near_seconds": CLOSED - called,
            "near_end_ts": CLOSED,
        },
    )
    (way,) = near_ways([sheet], DayTrades((_ms(15, 59, 58),), (700.10,)), OVER, closing_read)
    assert way["ended"] == ENDED_PENDING
    assert settled(way, None) is way
    up = settled(way, 700.44)
    assert (up["ended"], up.get("CLOSE_PRICE")) == (ENDED_UP, 700.44)
    assert settled(way, 699.90)["ended"] == ENDED_DOWN
    assert settled(way, 700.0)["ended"] == ENDED_TIED
    assert way["ended"] == ENDED_PENDING  # the call as graded is never changed
    told = cast("NearWay", {**way, "ended": ENDED_DOWN})
    assert settled(told, 700.44) is told
    group = cast(
        "NearGroup",
        {
            "near_way_day": near_way_day([way], 1),
            "near_ways": [way],
            "strike_days": [],
            "calls_undetermined": 0,
        },
    )
    assert settled_group(group, None) is group
    summed = settled_group(group, 700.44)["near_way_day"]
    assert (summed["ways_said"], summed["ways_marked"], summed["ways_right"]) == (1, 1, 1)
    assert summed["ways_squared_error"] == pytest.approx(0.16)
    assert group["near_way_day"]["ways_marked"] == 0
    assert [closed_right(True, 0.44), closed_right(True, -0.10)] == [True, False]
    assert [closed_right(False, -0.10), closed_right(False, 0.44)] == [True, False]
    assert closed_right(True, 0.0) is None


def test_schwabs_close_is_a_sessions_only_when_sent_after_it_and_equal_to_its_daily_candles_close():
    """INDUCED: Schwab's daily candle of the day closing at OFFICIAL.

    CLOSE_PRICE sent after the session closed and equal to that close is the session's
    official close. One sent at or before the close is the session before's; one that
    differs is not verified (another session's, or a correction: never a guess); with none
    sent, no daily candle of the date held, or two of the date that differ, there is none.
    RECORDED, SPY 2026-12-28: the daily candle closed at 738.58 and CLOSE_PRICE 738.58 was
    sent the next morning; the last regular trade held at the mark, 738.64, is no part of it.
    """
    assert verified_close(set(), OFFICIAL, CLOSE_SENT, CLOSED) is None  # no candle held
    kept = {OFFICIAL}
    assert verified_close(kept, OFFICIAL, CLOSE_SENT, CLOSED) == OFFICIAL
    assert verified_close(kept, OFFICIAL, CLOSED, CLOSED) is None
    assert verified_close(kept, OFFICIAL - 0.01, CLOSE_SENT, CLOSED) is None
    assert verified_close(kept, None, CLOSE_SENT, CLOSED) is None
    assert verified_close(kept, OFFICIAL, None, CLOSED) is None
    two = {OFFICIAL, OFFICIAL + BELL_TRADE_OFF}
    assert verified_close(two, OFFICIAL, CLOSE_SENT, CLOSED) is None
    assert verified_close({738.58}, 738.58, CLOSE_SENT, CLOSED) == 738.58
    assert verified_close({738.58}, 738.64, CLOSE_SENT, CLOSED) is None


def test_a_sessions_mark_keeps_its_calls_to_the_close_and_the_close_settles_the_lean():
    """The day's lean at 14:00 ET said up from 709.39; the other two calls took no side.

    The mark keeps the lean as said, and no call that took no side. Read with a verified
    close below the lean's price (OFFICIAL, 705.37: down 4.02) the lean was wrong; above it,
    right; at it, neither. The mark itself is as it was graded: its lean is not judged.
    """
    mark = day_mark(DATE, SHEETS, BARS, OVER, NO_TRADES)
    assert mark is not None
    (lean,) = marked(SHEETS, BARS, OVER, NO_TRADES).ways_pending
    assert lean.close_verified is False
    said = next(s for s in SHEETS if s["call_ts"] == lean.call_ts)["lean_up"]
    assert said is not None and said == pytest.approx(51.94293523876765, abs=1e-9)
    kept: CloseWay = {
        "way_call": "Lean",
        "call_ts": lean.call_ts,
        "LAST_PRICE": 709.39,
        "said_up": True,
        "lean_up": said,
        "lean_priced_up": None,
    }
    assert mark.get("close_ways") == [kept]
    # the lean's odds graded by the verified close, 1 up and 0 down: it said up and was wrong
    # (OFFICIAL is under its price), so down; the capture's sheets were recorded before a
    # call held the options' own odds, so no baseline is theirs
    assert lean_errors([(kept, False)]) == (1, pytest.approx((said / 100.0) ** 2), None)
    # INDUCED: the options' own odds said as 45 up on the same call; wrong, then right
    priced: CloseWay = {**kept, "lean_priced_up": 45.0}
    assert lean_errors([(priced, False), (priced, True)]) == (
        2,
        pytest.approx((said / 100.0) ** 2 + (said / 100.0 - 1.0) ** 2),
        pytest.approx(0.45**2 + 0.55**2),
    )
    # one call of the two holds no such odds: a sum over some is not the baseline of all
    assert lean_errors([(priced, False), (kept, False)])[::2] == (2, None)
    # a lean that said down and was wrong closed up
    assert lean_errors([({**kept, "said_up": False}, False)])[1] == pytest.approx(
        (said / 100.0 - 1.0) ** 2
    )
    # a mark made before the odds were kept grades none
    before: CloseWay = {
        "way_call": "Lean",
        "call_ts": lean.call_ts,
        "LAST_PRICE": 709.39,
        "said_up": True,
    }
    assert lean_errors([(before, False)]) == (0, 0, None)
    assert close_ways(SHEETS, EARLY) == []  # before the close no call to it is issued
    assert settled_day(mark, None) is mark
    assert settled_day(mark, OFFICIAL)["tweaks"]["lean_right"] is False
    assert settled_day(mark, 709.40)["tweaks"]["lean_right"] is True
    assert settled_day(mark, 709.39)["tweaks"]["lean_right"] is None
    assert settled_day(mark, OFFICIAL).get("CLOSE_PRICE") == OFFICIAL
    assert mark["tweaks"]["lean_right"] is None and "CLOSE_PRICE" not in mark
    # the session's own line is settled by the same close: the move to it, never the last bar
    (settled_lean,) = marked(SHEETS, BARS, OVER, NO_TRADES, OFFICIAL).ways_pending
    assert settled_lean == Way(lean.call_ts, True, OFFICIAL - 709.39, True)


@pytest.mark.usefixtures("feed")
def test_the_card_settles_the_calls_to_the_close_once_schwab_sends_the_sessions_close():
    """INDUCED lean of 60 up on the day's calls, each on its quarter hour, and OFFICIAL.

    The session is marked with Schwab's daily candle of it held, its last regular trade
    just after the bell BELL_TRADE_OFF above the close. Until Schwab sends
    the next morning's CLOSE_PRICE every call to the close is pending: the lean's line, its
    record, and the 15:45 call of the direction at 15 minutes, whose window ends at the
    close. A CLOSE_PRICE that differs from the daily candle's close settles nothing, the one
    equal to that last regular trade too. Once the
    one equal to it is sent (03:29:02 ET the next morning) the lean, said up from 709.39,
    was wrong by the close at 705.37, down 4.02; its record counts it; and the 15:45 call,
    said up from 707.12, is graded down by the close. By a plain look at the day's trades
    (_end_by_hand) 12 of the other 25 calls ended up and 13 down: 12 right, squared error
    (12 x 0.16 + 13 x 0.36) / 25 = 0.264 before, and (6.60 + 0.36) / 26 = 0.268 with the
    26th. The mark
    of the session after keeps that close, so it stands once Schwab moves CLOSE_PRICE on.
    """
    said: list[CallSheet] = [{**s, "lean_near_up": 60.0} for s in SHEETS]
    ends = [_end_by_hand(sheet, _trades_by_hand())[0] for sheet in said]
    assert (ends.count(ENDED_UP), ends.count(ENDED_DOWN), ends[-1]) == (12, 13, ENDED_PENDING)
    _hold_the_day(BARS, said)
    _feed_the_trades(lambda record: ofls.push_level_one("LEVELONE_EQUITIES", record))
    _session_closed_as_schwab_sends_it()
    mark = day_mark(DATE, said, BARS, OVER, ofls.day_trades(TK, DATE))
    assert mark is not None
    push_report_card.close_record(TK, mark, None)
    assert "official_close" not in mark
    _hold_marked(mark, DATE)
    morning = datetime.fromtimestamp(CLOSE_SENT + 60.0, ET)
    pending = push_report_card.report_card(TK, morning)["way_tile"]
    # a pending call is counted in nothing: the tile says no count, and why on its hover
    assert (pending["tile_value_text"], pending["tile_tone"]) == (None, None)
    assert pending["tile_reason"] == push_report_card.WAY_PENDING
    assert pending["way_lines"][0]["way_right_text"] == "pending"
    assert pending["way_lines"][3]["way_said_text"] == (
        "Lean, this model's record (1 session): 1 call said · 1 pending the official close"
    )
    assert pending["way_lines"][4]["way_said_text"] == (
        "Direction at 15 minutes, this session: 26 calls said · 25 graded (96% of them) · 12 "
        "right · error 0.264 against 0.250 for 50% said of the same calls · 1 " + UNSCORED_QUARTER
    )
    # a close that is not the session's daily candle's settles nothing
    _schwab_sent({"CLOSE_PRICE": OFFICIAL - 0.01}, CLOSE_SENT - 3600.0)
    assert push_report_card.official_closes(TK, matrix_record_store.days(TK)) == {}
    _schwab_sent({"CLOSE_PRICE": OFFICIAL + BELL_TRADE_OFF}, CLOSE_SENT - 1800.0)
    assert push_report_card.official_closes(TK, matrix_record_store.days(TK)) == {}
    assert push_report_card.report_card(TK, morning)["way_tile"] == pending
    _schwab_sent({"CLOSE_PRICE": OFFICIAL}, CLOSE_SENT)
    assert push_report_card.official_closes(TK, matrix_record_store.days(TK)) == {DATE: OFFICIAL}
    tile = push_report_card.report_card(TK, morning)["way_tile"]
    # the tile counts the calls the official close settled: the lean alone took a side, wrong
    assert (tile["tile_value_text"], tile["tile_tone"]) == ("0 of 1 right", "neg")
    assert tile["tile_reason"] == push_report_card.WAY_SETTLED
    lean = tile["way_lines"][0]
    assert lean["way_said_text"] == "Lean at 01:00 PM CT: up 52 → closed"
    assert (lean["way_move_text"], lean["way_right_text"], lean["way_right_tone"]) == (
        "down 4.02",
        "wrong",
        "neg",
    )
    assert lean["way_hover"] == push_report_card.WAY_SETTLED
    assert tile["way_lines"][3] == {
        "way_said_text": (
            "Lean, this model's record (1 session): 1 call said · 1 graded · 0 right (a coin "
            "gives 0 or more 100% of the time) · error 0.270 against 0.250 for 50% said of the "
            "same calls"
        ),
        "way_move_text": None,
        "way_move_tone": None,
        "way_right_text": None,
        "way_right_tone": None,
        "way_hover": (
            "Fri Dec 11: said up from 709.39 (the lean 52% up) → official close 705.37: wrong"
        ),
    }
    session = tile["way_lines"][4]
    assert session["way_said_text"] == (
        "Direction at 15 minutes, this session: 26 calls said · 26 graded (100% of them) · 12 "
        "right · error 0.268 against 0.250 for 50% said of the same calls"
    )
    assert str(session["way_hover"]).split("\n")[-1] == (
        "14:45:00 CT: said up 60.0% from 707.12 → official close 705.37: down"
    )
    # the record keeps the mark as it was graded: the close is read with it each time
    (held,) = matrix_record_store.days(TK)
    kept_ways = held.get("near_ways")
    assert kept_ways is not None and kept_ways[-1]["ended"] == ENDED_PENDING
    # the next session's mark keeps the close of the one before, verified the same way
    fresh = day_mark(DATE, said, BARS, OVER, ofls.day_trades(TK, DATE))
    assert fresh is not None
    after = cast("DayMark", {**fresh, "call_et_date": "2026-12-14"})
    push_report_card.close_record(TK, after, held)
    assert after.get("official_close") == {"call_et_date": DATE, "CLOSE_PRICE": OFFICIAL}
    # INDUCED: 2026-12-14's hours as 2026-12-11's, the mark held as that session's; Schwab
    # then moves CLOSE_PRICE on to that session's close, and the first still stands
    _hold_marked(after, "2026-12-14")
    _schwab_sent({"CLOSE_PRICE": 707.0}, CLOSE_SENT + 3 * 86400.0)
    closes = push_report_card.official_closes(TK, matrix_record_store.days(TK))
    assert closes == {DATE: OFFICIAL}
    ofls.clear_all_live_state()
