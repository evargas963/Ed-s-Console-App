"""With the market closed, the Confluence matrix reads the next regular session.

Real data, read-only from production on Sunday 2026-12-13, the market closed since Friday
(tests/fixtures/real_spy_closed_market_2026_12_13.json.gz): SPY's close capture of Friday
2026-12-11 (begun 16:15:18 ET), every expiry and row as stored, with the chain's spot; the
LEVELONE_EQUITIES message Schwab sent its subscription on Sunday at 14:56:41 ET, every field;
Schwab's newest /pricehistory answers of the regular sessions' minutes and of the days; and its
/markets answers for 2026-11-12 to 2026-12-14, the weekend's two dates among them. The capture
is stored by the Recorder's writer, read back and published as a start with the market closed
publishes it (the close values stand, valued at the option close), and the matrix is read at
Sunday 15:10 ET, as the operator's screen read it (operator 2026-12-13: with the market closed
the page shows the next session).

INDUCED: the same levels read again on Monday with nothing renewed: a minute before the open,
at the open, and after Monday's close, past the last date whose hours the set holds.
"""

from __future__ import annotations

import gzip
import json
import math
import tempfile
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import live_market_plane as lmp
import server
import time_et
from calc.leveraged_funds import NOT_TRADED_TODAY
from calc.matrix_report import CallSheet
from calc.obligations import NEAR_CLOSED, NO_CLOSE_AHEAD
from db import last_capture_per_day
from live_price_rows import price_row
from push import confluence as push_confluence
from push import report_card as push_report_card
from push.asked import PanelAsk
from push.spot import resolve_spot
from state import level_store, matrix_record_store
from tests.capture_store import store_captures
from tests.feed_live_helper import ROUND_SEC, daemon_status
from tests.test_e2e_panels_two_day_v1 import _clear
from tests.test_order_flow_book_payload_v1 import _same

_FX = Path(__file__).resolve().parent / "fixtures"
_PANELS = Path(__file__).resolve().parent / "e2e" / "fixtures" / "panels_spy_closed_market.json"
REAL = json.loads(gzip.decompress((_FX / "real_spy_closed_market_2026_12_13.json.gz").read_bytes()))
#: the instant the set was read at, a Sunday afternoon
SUNDAY = datetime.fromtimestamp(REAL["at"], time_et.ET)
#: INDUCED, nothing renewed: a minute before Monday's open, the open, and after Monday's close
PRE_MARKET = datetime(2026, 12, 14, 9, 29, tzinfo=time_et.ET)
OPEN = datetime(2026, 12, 14, 9, 30, tzinfo=time_et.ET)
PAST = datetime(2026, 12, 14, 16, 5, tzinfo=time_et.ET)
#: that evening: Monday's expiry has settled, and the page reads the one after it
EVENING = datetime(2026, 12, 14, 20, 0, tzinfo=time_et.ET)
#: from the levels' valuation, the option close of Friday 16:15 ET, to Monday's 16:00 close; and
#: Monday's whole regular session, in days
STANDING_DAYS = (2 * 24 + 23 + 45 / 60) / 24
SESSION_DAYS = 6.5 / 24


def _feed_up(tk: str, at: datetime) -> None:
    """Record the daemon's status at `at`: its Schwab socket open and `tk`'s quote held."""
    lmp.record_feed_heartbeat(
        daemon_status(
            at.timestamp(),
            schwab_socket_open=True,
            held_symbols={"LEVELONE_EQUITIES": [tk]},
            chain_round_sec=ROUND_SEC,
        )
    )


def closed_market_panels(
    folder: Path,
    *instants: datetime,
    call_at: datetime | None = None,
    at_the_call: Callable[[str], None] | None = None,
) -> list[dict]:
    """Return the matrix panel and the price row the page's socket sends at each of `instants`.

    `folder` holds the database the capture is stored in. The set is taken once, as a start on
    that Sunday takes it: Schwab's /markets answers, its quote, its price histories through the
    bar writer, and the stored close capture published at the first instant. `call_at`: an
    instant the matrix's call is made and held at before the panels are read (the record's
    quarter-hour call, push.report_card.call_sheet); the caller lets it go. `at_the_call`: what
    a test reads of the ticker at that instant, with the set still held.
    """
    tk = server.ticker_storage_key(REAL["ticker"])
    db = folder / "ed_console.db"
    store_captures(db, tk, REAL["captures"])
    held = time_et.HELD.sessions
    time_et.HELD.sessions = {}  # the set's own answers, whatever else a test run holds
    _clear(tk)
    try:
        for answer in REAL["markets"]:
            time_et.record_markets(answer["body"])
        quote = REAL["quote"]
        lmp.record_from_level_one_equity(tk, quote["content"], received_ts=quote["ts_recv"])
        _feed_up(tk, instants[0])
        server._write_streamed_bars(
            [(f"pricehistory.{tk}.{row['history_series']}", row) for row in REAL["pricehistory"]],
            instants[0],
        )
        server._publish_levels(tk, captures=last_capture_per_day(db, tk, 2), now=instants[0])
        for now in instants:  # the levels loop's count, which the matrix reads
            server._count_holds([tk], now)
        asked: PanelAsk = {"expirationDate": None, "centre": None}
        if call_at is not None:
            # the page's first view asks for the look-back the call is made over
            asked["lookback"] = push_confluence.FIRST_VIEW_LOOKBACK
            _feed_up(tk, call_at)  # a call is made only at a live price
            # INDUCED: the levels taken as of a chain delivered at the call, the day's first,
            # so they are live then: a call is made only on live levels (call_session)
            stood = level_store.published_levels(tk)
            assert stood is not None
            level_store.publish(tk, replace(stood, computed_ts_utc=call_at.timestamp()))
            sheet = push_report_card.call_sheet(tk, call_at)
            assert sheet is not None
            if at_the_call is not None:
                at_the_call(tk)
            level_store.publish(tk, stood)
            _feed_up(tk, instants[0])
            matrix_record_store.add_call(tk, time_et.et_date(call_at).isoformat(), sheet)
        return json.loads(
            json.dumps(
                [
                    {
                        "confluence": push_confluence.confluence(tk, now, asked),
                        "price_row": price_row(tk, now.timestamp()),
                    }
                    for now in instants
                ]
            )
        )
    finally:
        _clear(tk)
        time_et.HELD.sessions = held


def write_closed_market_panels() -> None:
    """Regeneration utility (never called by a test), then Prettier, which sets a JSON's layout.

    python -c "import tests.conftest, tests.test_matrix_closed_market_v1 as t;
    t.write_closed_market_panels()"
    npx prettier --write tests/e2e/fixtures/panels_spy_closed_market.json
    """
    with tempfile.TemporaryDirectory() as folder:
        (sunday,) = closed_market_panels(Path(folder), SUNDAY)
    _PANELS.write_text(json.dumps(sunday, indent=2) + "\n", encoding="utf-8")


def _move_left(panel: dict) -> float:
    return panel["confluence"]["obligations"]["move_left"]


def test_with_the_market_closed_the_matrix_reads_the_next_session(tmp_path):
    """Sunday's page is scored to Monday's close from Friday's levels, marked with their age."""
    sunday, pre_market, opened, past = closed_market_panels(
        tmp_path, SUNDAY, PRE_MARKET, OPEN, PAST
    )
    # the browser tests' file is this answer; a float to 1e-9 relative (Windows against Linux)
    assert _same(json.loads(_PANELS.read_text(encoding="utf-8")), sunday), (
        "the browser tests' file drifted from the server; regenerate with "
        "write_closed_market_panels()"
    )
    matrix, owed = sunday["confluence"], sunday["confluence"]["obligations"]
    # what the set is: Friday's close values standing, Schwab's last trade not live
    assert matrix["status_text"] == "CLOSE · chain as of Fri 12/11 03:15 PM CT, 47h old"
    assert sunday["price_row"]["LAST_PRICE"] == REAL["quote"]["content"]["LAST_PRICE"] == 708.17
    assert sunday["price_row"]["feed_live"] is False
    # the close the page reads is Monday's, named, with the real time left to it
    assert matrix["to_close_text"] == "24 h 50 m to the close, Mon 12/14 03:00 PM CT"
    assert matrix["into_from_text"] == "Mon 12/14 02:30 PM CT"
    assert matrix["expirationDate_text"] == "12/14/2026"
    # the ruler, the lean and the move left are served, none a dash
    assert matrix["ruler"] is not None and owed["lean_reason"] is None
    assert owed["lean_up"] + owed["lean_down"] == 100.0
    # the lean at 15 minutes is of a regular session's next 15 minutes: none now, and why
    assert (owed["lean_near_up"], owed["lean_near_said"], owed["lean_near_reason"]) == (
        None,
        None,
        NEAR_CLOSED,
    )
    # every strike's odds of a touch by that close, the nearest the price the likeliest; the
    # next 15 minutes are not scored while the regular session is closed, and the cell says why
    rows = matrix["rows"]
    assert all(0.0 < row["touch_close"] <= 100.0 for row in rows)
    nearest = min(rows, key=lambda row: abs(row["strikePrice"] - 708.17))
    assert max(rows, key=lambda row: row["touch_close"]) is nearest
    assert {(row["touch_near"], row["touch_near_reason"]) for row in rows} == {(None, NEAR_CLOSED)}
    # the odds by the close are computed now: a value, and no reason on them
    assert {(row["touch_reason"], row["touch_near_aged"]) for row in rows} == {(None, False)}
    assert {row["hold_if_touched_reason"] for row in rows} == {None}
    # the dealers' trade by that close: Monday's expiry unwinds, the later ones decay; the set
    # holds no leveraged fund's answer, so the net is the dealers' alone
    decay, unwind, funds = (line["owed"] for line in owed["lines"][:3])
    assert owed["lines"][1]["owed_by"] == "Dealers, unwinding hedges on the settling expiry"
    assert decay is not None and unwind is not None and funds is None
    assert math.isclose(owed["by_close"], decay + unwind, rel_tol=1e-12)
    # the levels stand, and so does what they say: a minute before Monday's open the move left
    # is Sunday's, the time to the close alone counted down
    assert _move_left(pre_market) == _move_left(sunday)
    assert pre_market["confluence"]["to_close_text"] == "6 h 31 m to the close"
    assert pre_market["confluence"]["rows"][0]["touch_near_reason"] == NEAR_CLOSED
    # the move runs over the days from the levels' valuation to the close; at the open the clock
    # is now, the session's own length, and the next 15 minutes are scored
    assert math.isclose(
        _move_left(sunday) / _move_left(opened),
        math.sqrt(STANDING_DAYS / SESSION_DAYS),
        rel_tol=1e-12,
    )
    assert opened["confluence"]["to_close_text"] == "6 h 30 m to the close"
    assert all(row["touch_near"] is not None for row in opened["confluence"]["rows"])
    # past the last date whose hours are held no close is ahead: a dash and why, never a guess
    late = past["confluence"]
    assert (late["ruler"], late["to_close_text"], late["into_from_text"]) == (None, None, None)
    assert late["obligations"]["lean_reason"] == NO_CLOSE_AHEAD
    assert {row["touch_reason"] for row in late["rows"]} == {NO_CLOSE_AHEAD}
    assert late["obligations"]["lines"][0]["owed_reason"] == NO_CLOSE_AHEAD


def test_before_the_days_first_regular_trade_the_change_on_the_day_is_not_known(tmp_path):
    """Friday's change is never read as the day's into Monday's close (operator 2026-12-14).

    Schwab's quote of Sunday carries the regular session's change of Friday (+0.254%), its last
    regular trade's time (REGULAR_MARKET_TRADE_MILLIS) Friday 20:00 ET as Schwab stamped it. The
    funds rebalanced it at Friday's close. From Sunday to Monday's open, and at the open before a
    regular trade of the day, the into-the-close line reads no change on the day (the funds' own
    reading of it: tests/test_matrix_obligations_v1.py, NOT_TRADED_TODAY).
    """
    friday = REAL["quote"]["content"]
    assert friday["REGULAR_MARKET_CHANGE_PERCENT"] == 0.254442
    traded = datetime.fromtimestamp(friday["REGULAR_MARKET_TRADE_MILLIS"] / 1000, time_et.ET)
    assert traded == datetime(2026, 12, 11, 20, 0, 0, 32000, tzinfo=time_et.ET)
    for panel in closed_market_panels(tmp_path, SUNDAY, PRE_MARKET, OPEN):
        owed = panel["confluence"]["obligations"]
        assert owed["REGULAR_MARKET_CHANGE_PERCENT"] is None
        assert owed["into_funds_text"] is None
        # the set holds no leveraged fund's answer, yet the reason said is the day's: with no
        # regular trade today the funds owe nothing, whatever Schwab has sent of them
        assert owed["into_funds_reason"] == NOT_TRADED_TODAY
        assert owed["into_verdict_text"] == "one of the three is not known"
        # the header's price row keeps Schwab's field as sent, the last session's
        assert panel["price_row"]["REGULAR_MARKET_CHANGE_PERCENT"] == 0.254442


def test_a_call_a_newer_answer_followed_keeps_no_next_expiry_and_is_else_the_same(tmp_path):
    """The answer at Monday's open, made a call twice: as the newest sent, and as one followed.

    Monday's expiry settles that day. The newest answer sent may be the last call a page reads
    once the session is over, so the next expiry's strikes are kept with it (`next_expiry`): a
    second whole matrix. An answer a newer one of its view followed is never that call
    (push.report_card.answers_due): it keeps none, and the rest of it is the same call.
    """
    made: list[CallSheet | None] = []

    def both(tk: str) -> None:
        read = resolve_spot(tk, now=OPEN.timestamp())
        answer = push_confluence.confluence_payload(
            tk, None, OPEN, push_confluence.FIRST_VIEW_LOOKBACK, priced=read
        )
        of = push_report_card.call_session(tk, OPEN)
        assert of is not None
        made.extend(
            push_report_card.call_of(tk, OPEN, answer, read, None, of[2], followed=followed)
            for followed in (False, True)
        )

    tk = server.ticker_storage_key(REAL["ticker"])
    try:
        closed_market_panels(tmp_path, EVENING, call_at=OPEN, at_the_call=both)
    finally:
        with matrix_record_store._lock:
            matrix_record_store._calls.pop(tk, None)
    newest, followed = made
    assert newest is not None and followed is not None
    assert "next_expiry" in newest
    assert "next_expiry" not in followed
    assert followed == {k: v for k, v in newest.items() if k != "next_expiry"}


def test_after_a_same_day_expiry_settles_the_next_expirys_strikes_stand_as_last_said(tmp_path):
    """The call at Monday's open, then the page after Monday's close: the next expiry's strikes.

    Monday's expiry settles that day, so once its session is over the page reads the expiry
    after it. The call kept that expiry's strikes beside its own (`next_expiry`): each one's
    odds in the next 15 minutes stand as that call said them, marked not live with its time,
    never the settled expiry's at the same strike and never a dash where one was said.
    """
    tk = server.ticker_storage_key(REAL["ticker"])
    try:
        (past,) = closed_market_panels(tmp_path, EVENING, call_at=OPEN)
        _day, (sheet,) = matrix_record_store.calls(tk)
    finally:
        with matrix_record_store._lock:
            matrix_record_store._calls.pop(tk, None)
    late = past["confluence"]
    assert "next_expiry" in sheet
    kept = sheet["next_expiry"]
    assert time_et.expiration_day(sheet["expirationDate"]) == OPEN.date()
    assert late["expirationDate"] == kept["expirationDate"] != sheet["expirationDate"]
    age = time_et.age_text(EVENING.timestamp() - OPEN.timestamp())
    said = f"last value, {time_et.ct_label(OPEN.timestamp())} · {age} old: not live"
    assert late["last_values_text"] == said
    last_rows = {c["strikePrice"]: c["last_row"] for c in kept["strike_calls"] if "last_row" in c}
    own_rows = {c["strikePrice"]: c["last_row"] for c in sheet["strike_calls"] if "last_row" in c}
    assert len(last_rows) == len(kept["strike_calls"])
    stood = [row for row in late["rows"] if row["strikePrice"] in last_rows]
    assert len(stood) >= len(late["rows"]) - 1
    for row in stood:
        last = last_rows[row["strikePrice"]]
        assert last["touch_near"] is not None
        assert (row["touch_near"], row["touch_near_text"]) == (
            last["touch_near"],
            last["touch_near_text"],
        )
        # the last session's call stands in the 15-minute cell alone, marked not live
        assert (row["touch_near_reason"], row["touch_near_aged"]) == (said, True)
        assert row["touch_reason"] != said
    # the two expiries' odds differ at a strike: the settled one's are not what stands
    assert any(
        own_rows[k]["touch_near"] != last_rows[k]["touch_near"] for k in last_rows if k in own_rows
    )
