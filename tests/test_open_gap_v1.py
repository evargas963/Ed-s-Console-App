"""The open-gap record, EXPERIMENTAL, as the operator's approved design shows it (2026-11-15).

Real data: TSLA's two Schwab /pricehistory answers of 2026-11-15, 5-minute bars a year back, the
regular session alone (5m365r) and with extended hours (5m365), as production recorded them
(tests/fixtures/real_tsla_5m365_answers_2026_11_15.json). Schwab's regular series marks each
day's session (AGENTS.md rule 8): its first bar of every one of its 180 days is 09:30 ET.

The expected values were worked outside this code, by a script of their own over production's
record the same day (the design's numbers): 85 of 139 opens called; up gaps followed 43 of 74,
down gaps 42 of 65; the last 10 opens below. The interval is Wilson's formula, worked by hand.
"""

from __future__ import annotations

import json
import math
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any

import live_market_plane as lmp
import server
import time_et
from calc.liquidity_value_engine import wilson_interval
from calc.micro_structure import Candle
from feed.chain_sweep import price_history_message
from open_gap import (
    FLAT_OPEN,
    NO_PRE_MARKET,
    OPEN_BAR_NOT_CLOSED,
    OpenGapRecord,
    open_gap_record,
    today_open,
)
from push import experimental as push_experimental
from push.experimental import ExperimentalTab, TodayCard
from state import bar_store
from stream_spine import PriceHistoryMessage
from tests.conftest import MARKETS_ANSWERS
from tests.feed_live_helper import daemon_status, quote_on_the_bus
from tests.page_on_socket import pages
from tests.shared_helpers import et_ts
from time_et import Session, record_markets, session

#: TSLA's two answers as Schwab sent them
SENT = json.loads(
    (Path(__file__).parent / "fixtures" / "real_tsla_5m365_answers_2026_11_15.json").read_text(
        encoding="utf-8"
    )
)
#: each answer's candles, Schwab's fields as sent: start in epoch seconds, open, high, low, close
#: and volume
TSLA = {
    k: [
        Candle(c["datetime"] / 1000, c["open"], c["high"], c["low"], c["close"], c["volume"])
        for c in SENT[k]
    ]
    for k in ("regular", "extended")
}
#: TSLA's last 10 opens to 2026-11-13: (day, gap, first five, called), from the script above
LAST_10 = [
    ("Fri Nov 13", "▲ +1.10%", "▼ -1.11%", False),
    ("Thu Nov 12", "▼ -1.17%", "▲ +1.49%", False),
    ("Wed Nov 11", "▲ +1.80%", "▲ +1.14%", True),
    ("Tue Nov 10", "▼ -1.97%", "▲ +1.64%", False),
    ("Mon Nov 09", "▲ +0.52%", "▲ +2.06%", True),
    ("Fri Nov 06", "▲ +1.65%", "▼ -0.06%", False),
    ("Thu Nov 05", "▼ -2.94%", "▼ -2.37%", True),
    ("Wed Nov 04", "▼ -4.57%", "▼ -0.85%", True),
    ("Tue Nov 03", "▲ +0.60%", "▼ -0.94%", False),
    ("Mon Nov 02", "▲ +1.22%", "▲ +0.96%", True),
]


def _record(regular: list[Candle], extended: list[Candle]) -> OpenGapRecord:
    """Return the record over `regular` and `extended`, which count at least one open."""
    record = open_gap_record(regular, extended)
    assert record is not None
    return record


def _session(day: str) -> Session:
    """`day`'s sessions as Schwab's /markets answered them (tests/conftest.py holds the answer)."""
    held = session(day)
    assert held is not None, day
    return held


def test_the_record_splits_the_opens_by_the_gaps_direction():
    record = _record(TSLA["regular"], TSLA["extended"])
    up, down = record.up_gaps, record.down_gaps
    assert up is not None and down is not None
    assert (len(record.opens), sum(o.called for o in record.opens)) == (139, 85)
    first, last = record.opens[0].open_date, record.opens[-1].open_date
    assert (first, last) == (date(2026, 4, 29), date(2026, 11, 13))
    assert (up.opens_counted, up.opens_followed) == (74, 43)
    assert (down.opens_counted, down.opens_followed) == (65, 42)
    p, n, z = 43 / 74, 74, 1.959963984540054  # the two-sided 95% normal quantile
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    assert (up.wilson_low, up.wilson_high) == (centre - half, centre + half)
    assert wilson_interval(42, 65) == (down.wilson_low, down.wilson_high)


def test_a_direction_with_no_open_counted_is_none_never_a_rate_of_nothing():
    """TSLA's candles cut to 2026-11-03 to 11-05 (INDUCED: the cut), real bars inside it.

    The two opens counted, Nov 4 and Nov 5, both gapped down (LAST_10): the down gaps have their
    count and rate, and the up gaps, none counted, are None, never 0 of 0.
    """
    lo, hi = et_ts("2026-11-03 00:00"), et_ts("2026-11-06 00:00")
    cut = {k: [c for c in TSLA[k] if lo <= c.bar_start_ts < hi] for k in ("regular", "extended")}
    record = open_gap_record(cut["regular"], cut["extended"])
    assert record is not None
    assert [o.open_date for o in record.opens] == [date(2026, 11, 4), date(2026, 11, 5)]
    down = record.down_gaps
    assert record.up_gaps is None and down is not None
    assert (down.opens_counted, down.opens_followed) == (2, 2)


def test_no_counted_open_is_no_record():
    """Without the extended-hours bars there is no pre-market, so no gap: absent, never 0."""
    assert open_gap_record(TSLA["regular"], []) is None


def test_an_open_with_no_gap_or_no_move_has_no_direction_and_is_not_counted():
    """TSLA's 2026-11-03 to 11-05 (the cut above), each open's bars changed (INDUCED).

    Nov 4's first five minutes closed where they opened (no move), and Nov 5's last pre-market
    close is Nov 4's last close (no gap): neither has a direction, so neither is counted, and
    with no open counted there is no record.
    """
    lo, hi = et_ts("2026-11-03 00:00"), et_ts("2026-11-06 00:00")
    regular = [c for c in TSLA["regular"] if lo <= c.bar_start_ts < hi]
    extended = [c for c in TSLA["extended"] if lo <= c.bar_start_ts < hi]
    nov4, nov5_day, nov5 = (
        et_ts(t) for t in ("2026-11-04 09:30", "2026-11-05 00:00", "2026-11-05 09:30")
    )
    nov4_close = max(
        (c for c in regular if c.bar_start_ts < nov5_day), key=lambda c: c.bar_start_ts
    )
    pre = max(
        (c for c in extended if nov5_day <= c.bar_start_ts < nov5), key=lambda c: c.bar_start_ts
    )
    regular = [
        replace(c, CLOSE_PRICE=c.OPEN_PRICE) if c.bar_start_ts == nov4 else c for c in regular
    ]
    extended = [replace(c, CLOSE_PRICE=nov4_close.CLOSE_PRICE) if c is pre else c for c in extended]
    assert open_gap_record(regular, extended) is None


def test_today_s_open_is_the_record_s_own_once_its_bar_has_closed_else_why_there_is_none():
    """2026-10-07, a day whose /markets answer tests/conftest.py holds, and 2026-10-06 before it.

    Schwab's 5-minute bars with extended hours as the console's `5m` series holds them: the open
    read from them equals the record's own for that day; before the bar has closed, with no
    pre-market bar, or with an open bar that did not move, the reason there is none.
    """
    candles = TSLA["extended"]
    today, prior = _session("2026-10-07"), _session("2026-10-06")
    (recorded,) = [
        o
        for o in _record(TSLA["regular"], TSLA["extended"]).opens
        if o.open_date == date(2026, 10, 7)
    ]
    assert today_open(candles, today, prior, et_ts("2026-10-07 09:40")) == recorded
    at = et_ts("2026-10-07 09:33")
    assert today_open(candles, today, prior, at) == OPEN_BAR_NOT_CLOSED, "bar not closed"
    # INDUCED: the open's bar closed where it opened, so its first five minutes did not move and
    # the open has no direction to count
    opened = today.regular_hours[0][0].timestamp()
    flat = [
        replace(c, CLOSE_PRICE=c.OPEN_PRICE) if c.bar_start_ts == opened else c for c in candles
    ]
    assert flat != candles
    assert today_open(flat, today, prior, et_ts("2026-10-07 09:40")) == FLAT_OPEN
    # INDUCED: the day's bars before the open taken out: no pre-market, so no gap is known
    day = today.regular_hours[0][0].date()
    pre = [c for c in candles if c.bar_start_ts < opened and time_et.et_date(c.bar_start_ts) == day]
    assert pre
    rest = [c for c in candles if c not in pre]
    assert today_open(rest, today, prior, et_ts("2026-10-07 09:40")) == NO_PRE_MARKET


def answer(series: str, candles: list) -> PriceHistoryMessage:
    """TSLA's /pricehistory answer of `series` as the daemon publishes it."""
    return price_history_message("TSLA", series, {"candles": candles}, 1794806000.0)[1]


def _forget_tsla() -> None:
    for key in [k for k in bar_store._open_gap_answers if k[0] == "TSLA"]:
        del bar_store._open_gap_answers[key]
    bar_store._open_gap.pop("TSLA", None)
    bar_store._series.pop(("TSLA", "5m"), None)


def test_a_candle_schwab_sent_without_a_price_is_not_read_as_one():
    """INDUCED: TSLA's last pre-market candle of 2026-11-05 sent with close -999.

    -999 is Schwab's code for no value. The record reads each candle once, as every
    /pricehistory series is read (server._schwab_bar): a candle whose price is not a number is
    not kept, so Nov 5's gap is the last pre-market close Schwab sent as a number over Nov 4's
    last close, never -999 over it.
    """
    nov5_day, nov5 = et_ts("2026-11-05 00:00") * 1000, et_ts("2026-11-05 09:30") * 1000
    extended = [dict(c) for c in SENT["extended"]]
    pre = sorted(
        (c for c in extended if nov5_day <= c["datetime"] < nov5), key=lambda c: c["datetime"]
    )
    pre[-1]["close"] = -999
    regular = SENT["regular"]
    nov4 = max((c for c in regular if c["datetime"] < nov5_day), key=lambda c: c["datetime"])
    _forget_tsla()
    try:
        server._write_price_history(answer("5m365", extended))
        server._write_price_history(answer("5m365r", SENT["regular"]))
        record = bar_store.open_gap("TSLA")
    finally:
        _forget_tsla()
    assert record is not None
    (nov5_open,) = [o for o in record.opens if o.open_date == date(2026, 11, 5)]
    assert nov5_open.gap == pre[-2]["close"] / nov4["close"] - 1


#: the Trade Desk's Experimental view's browser fixture: the panel as the server answers it
E2E_EXPERIMENTAL = Path(__file__).parent / "e2e" / "fixtures" / "experimental_tsla.json"


def experimental_after_the_open() -> ExperimentalTab:
    """TSLA's Experimental panel at 2026-10-07 09:40 ET: its record and its open's bar closed."""
    _forget_tsla()
    try:
        server._write_price_history(answer("5m365", SENT["extended"]))
        server._write_price_history(answer("5m365r", SENT["regular"]))
        bar_store.put_series("TSLA", "5m", TSLA["extended"])
        return push_experimental.experimental("TSLA", et_ts("2026-10-07 09:40"))
    finally:
        _forget_tsla()


def write_experimental_e2e() -> None:
    """Regeneration utility (never called by a test).

    python -c "import tests.conftest, tests.test_open_gap_v1 as t; t.write_experimental_e2e()"

    Schwab's /markets answers held as the tests hold them (tests/conftest.py) first.
    """
    for a in json.loads(MARKETS_ANSWERS.read_text(encoding="utf-8"))["answers"].values():
        if a["status"] == 200:
            record_markets(json.loads(a["body"]))
    body = {"type": "experimental", **experimental_after_the_open()}
    E2E_EXPERIMENTAL.write_text(json.dumps(body, indent=2, ensure_ascii=False) + "\n", "utf-8")


def test_the_browser_tests_experimental_panel_is_the_producers_own():
    stored = json.loads(E2E_EXPERIMENTAL.read_text(encoding="utf-8"))
    assert stored == {"type": "experimental", **experimental_after_the_open()}, (
        "the browser test's file drifted from the server; regenerate with write_experimental_e2e()"
    )
    assert stored["today_open"]["gap_text"] == "▼ -0.58%" and len(stored["records"]) == 1


def test_a_record_is_pushed_to_the_pages_showing_its_ticker_and_served_as_designed():
    _forget_tsla()
    try:
        with pages() as on_socket:
            page = on_socket.open("TSLA", "experimental")
            other = on_socket.open("SPY", "experimental")
            assert server._write_price_history(answer("5m365", SENT["extended"])) is None
            assert on_socket.told(page) == set(), "one answer is not the record"
            assert server._write_price_history(answer("5m365r", SENT["regular"])) is None
            assert on_socket.told(page, 0.5) == {"experimental"}, "the page is told at once"
            assert on_socket.told(other) == set(), "a page showing another ticker is not"
            assert server._write_price_history(answer("5m365r", SENT["regular"])) is None
            assert on_socket.told(page, 0.2) == set(), "the same answer again tells nothing"
        assert ("TSLA", "5m365") not in bar_store._series  # their candles are not held as series
        weekend = push_experimental.experimental("TSLA", et_ts("2026-10-10 12:00"))
        before_open = push_experimental.experimental("TSLA", et_ts("2026-10-07 09:00"))
        spy = push_experimental.experimental("SPY", et_ts("2026-10-07 09:00"))
    finally:
        _forget_tsla()
    assert server.PAGE_PANELS["experimental"]
    assert weekend["today_open"]["when_text"] == "no regular session today in Schwab's market hours"
    assert before_open["today_open"]["label"] == "Today's gap · before the open"
    (rec,) = before_open["records"]
    # no gap yet today: up gaps first, down gaps for reference
    assert (rec["main"]["share_text"], rec["main"]["count_text"]) == ("58%", "43 of 74 opens")
    assert rec["main"]["range_text"] == "95% range 47%-69%"
    (down,) = rec["others"]
    assert down["reference_said"] == "Down gaps, for reference: down 42 of 65 (65%, range 52%-75%)"
    assert [
        (o["day_text"], o["gap_text"], o["five_text"], o["called"]) for o in rec["last_opens"]
    ] == LAST_10
    assert rec["last_opens_text"] == "Last 10 opens · the gap called 5 of 10"
    assert spy["records"] == [] and spy["ticker"] == "SPY"  # each ticker its own


def test_a_page_showing_the_tab_is_told_again_with_each_price_row_of_its_ticker():
    """Today's card is the live gap before the open and the open's bar after it.

    Both change with the ticker's price, not with the record, so a page left open is sent the
    tab again with each of its ticker's price rows (live_ui.on_row), as the levels are.
    """
    with pages() as on_socket:
        page = on_socket.open("TSLA", "experimental")
        other = on_socket.open("SPY", "experimental")
        on_socket.server.on_row("TSLA")
        assert on_socket.told(page) == {"experimental"}
        assert on_socket.told(other) == set(), "a page showing another ticker is not"


def _pre_open_card(
    socket_open: bool, change: float | None = None, *, untimed: bool = False
) -> tuple[list[dict[str, Any]], TodayCard]:
    """TSLA's Schwab trades of 2026-11-11 taken in, and its card at 08:00 ET, before the open.

    tests/fixtures/real_premarket_first_prints_2026_11_11.json, with /markets for that date as
    sent: the evening's last trade, then the day's first, 04:00:01 ET. The daemon's beat at 08:00
    holds TSLA on LEVELONE_EQUITIES, Schwab's socket open or not (`socket_open`). INDUCED when
    given: the newest message's NET_CHANGE_PERCENT set to `change`; with `untimed`, every
    message without its TRADE_TIME_MILLIS. Returns the messages taken and the card.
    """
    sent = Path(__file__).parent / "fixtures" / "real_premarket_first_prints_2026_11_11.json"
    fx = json.loads(sent.read_text(encoding="utf-8"))
    taken = [m for m in fx["messages"] if m["ticker"] == "TSLA"]
    if change is not None:
        taken[-1] = {**taken[-1], "content": {**taken[-1]["content"], "NET_CHANGE_PERCENT": change}}
    if untimed:
        taken = [
            {**m, "content": {k: v for k, v in m["content"].items() if k != "TRADE_TIME_MILLIS"}}
            for m in taken
        ]
    held = time_et.HELD.sessions
    at = et_ts("2026-11-11 08:00")
    try:
        record_markets(fx["markets"])
        for m in taken:
            quote_on_the_bus(m["content"], m["ts_recv"])
        lmp.record_feed_heartbeat(
            daemon_status(
                at, schwab_socket_open=socket_open, held_symbols={"LEVELONE_EQUITIES": ["TSLA"]}
            )
        )
        return taken, push_experimental.experimental("TSLA", at)["today_open"]
    finally:
        time_et.HELD.sessions = held
        time_et.HELD.first_trade = {}
        lmp._by_ticker.pop("TSLA", None)


def test_today_s_card_before_the_open_is_schwabs_live_change_with_its_trade_time():
    """2026-11-11 before the open: TSLA's trades as Schwab streamed them, its feed live.

    The card is Schwab's NET_CHANGE_PERCENT as sent with the newest (1.71415, against the prior
    close), the price row's state and that trade's time in Central Time.
    """
    taken, card = _pre_open_card(socket_open=True)
    assert taken[-1]["content"]["NET_CHANGE_PERCENT"] == 1.71415
    assert card == {
        "label": "Today's gap · before the open",
        "gap_text": "▲ +1.71%",
        "gap_up": True,
        "when_text": "vs. prior close · Schwab, live · Wed 11/11 03:00 AM CT",
        "results": [],
    }


def test_today_s_card_before_the_open_says_the_price_rows_own_state():
    """INDUCED: the same trades, the daemon's beat with Schwab's socket not open.

    The change stands with its trade time, and the card says the price row's state, never "live"
    while the row is not (AGENTS.md rule 3: whether a price is live is the price row's).
    """
    _taken, card = _pre_open_card(socket_open=False)
    assert card["gap_text"] == "▲ +1.71%"
    assert card["when_text"] == "vs. prior close · Schwab, offline · Wed 11/11 03:00 AM CT"


def test_today_s_card_before_the_open_without_schwabs_trade_time_says_no_time():
    """INDUCED: the same messages without their TRADE_TIME_MILLIS.

    The change stands with the price row's state, and the card says no trade time: one Schwab
    did not send is left out, never a time of ours put in its place.
    """
    _taken, card = _pre_open_card(socket_open=True, untimed=True)
    assert card["gap_text"] == "▲ +1.71%"
    assert card["when_text"] == "vs. prior close · Schwab, live"


def test_a_pre_open_change_of_0_is_unchanged_and_points_neither_way():
    """INDUCED: TSLA's newest pre-open message with NET_CHANGE_PERCENT 0, a reported 0.

    A change of 0 has no direction: "unchanged", never "▼ +0.00%", and the gap points neither up
    nor down, so the record shows the up gaps first, as with no gap yet.
    """
    _taken, card = _pre_open_card(socket_open=True, change=0)
    assert (card["gap_text"], card["gap_up"]) == ("unchanged", None)


def test_today_s_card_after_the_open_waits_for_the_bar_then_serves_its_result():
    """2026-10-07, after 09:30 ET: Schwab's 5-minute bars as the console's `5m` series holds them.

    Until the 09:30 bar has closed the card says it waits; after, it serves the gap and the first
    five minutes the record holds for that day: a -0.58% gap, a +0.35% first five minutes.
    """
    candles = TSLA["extended"]
    try:
        bar_store.put_series("TSLA", "5m", candles)
        waiting = push_experimental.experimental("TSLA", et_ts("2026-10-07 09:33"))
        closed = push_experimental.experimental("TSLA", et_ts("2026-10-07 09:40"))
    finally:
        bar_store._series.pop(("TSLA", "5m"), None)
    assert waiting["today_open"]["when_text"] == "waiting for Schwab's open bar to close"
    today = closed["today_open"]
    assert (today["gap_text"], today["gap_up"]) == ("▼ -0.58%", False)
    (result,) = today["results"]
    assert result["label"] == "Today 08:30 AM CT–08:35 AM CT"  # the 09:30 ET bar, as shown
    assert (result["five_text"], result["called"]) == ("▲ +0.35%", False)
    assert result["called_text"] == "✗ the gap pointed down, the open went up"


def test_today_s_card_with_an_open_bar_that_did_not_move_says_so_never_that_it_waits():
    """INDUCED: TSLA's 2026-10-07 09:30 ET bar closed where it opened, the card read at 09:40.

    The bar has closed, so the card says it did not move (no direction to count), never that it
    still waits for the bar to close.
    """
    opened = _session("2026-10-07").regular_hours[0][0].timestamp()
    flat = [
        replace(c, CLOSE_PRICE=c.OPEN_PRICE) if c.bar_start_ts == opened else c
        for c in TSLA["extended"]
    ]
    try:
        bar_store.put_series("TSLA", "5m", flat)
        card = push_experimental.experimental("TSLA", et_ts("2026-10-07 09:40"))["today_open"]
    finally:
        bar_store._series.pop(("TSLA", "5m"), None)
    assert (card["gap_text"], card["results"]) == (None, [])
    assert card["when_text"] == "the open bar closed where it opened: no direction"
