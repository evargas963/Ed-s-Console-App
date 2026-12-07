"""The day's change on the price row, one producer for every screen and every ticker.

The rule (operator, message 593): the change for the day, which starts again at 0 each day and,
like a balance, shows its last value until a new one comes: Schwab's
REGULAR_MARKET_CHANGE_PERCENT, as sent, 0 a value. NET_CHANGE_PERCENT, the last price's change
with extended hours, is served beside it under its own name.

Real data: SPY's LEVELONE_EQUITIES message of 2026-10-23 15:59:01 ET
(real_spy_level_one_2026_10_23.json, both fields -0.509189); $VIX's of Saturday 2026-11-07
23:05:37 ET (real_vix_level_one_zero_change_2026_11_07.json: NET_CHANGE_PERCENT 0, the regular
session's -9.013485); and SPY's and $SPX's from Thursday 2026-12-03's close through Friday
2026-12-04's open, with SPY's and the three indexes' at Saturday's start
(real_day_change_2026_12_03_05.json), each as Schwab sent it.
"""

from __future__ import annotations

import json
from pathlib import Path

import live_market_plane as lmp
import live_price_rows
from stream_spine import MessageBus
from tests.feed_live_helper import mark_feed_down, mark_feed_live, on_the_bus

_FX = Path(__file__).resolve().parent / "fixtures"
_SPY = json.loads((_FX / "real_spy_level_one_2026_10_23.json").read_text(encoding="utf-8"))[
    "messages"
][1]
(_VIX,) = json.loads(
    (_FX / "real_vix_level_one_zero_change_2026_11_07.json").read_text(encoding="utf-8")
)["messages"]
_DAYS = json.loads((_FX / "real_day_change_2026_12_03_05.json").read_text(encoding="utf-8"))[
    "messages"
]


def _forget(*tickers: str) -> None:
    for tk in tickers:
        lmp._by_ticker.pop(tk, None)


def test_a_message_with_no_field_read_or_no_symbol_changes_no_row():
    """SPY's real LEVELONE_EQUITIES message of 2026-10-23, then three it is not.

    INDUCED: an empty message, a message carrying only its key, and the real one under a blank
    ticker or a "$" alone each change no row (the intake says False), and SPY's row stands as
    the real message made it.
    """
    _forget("SPY")
    try:
        assert lmp.record_from_level_one_equity("SPY", _SPY["content"], received_ts=_SPY["ts_recv"])
        row = live_price_rows.price_row("SPY", _SPY["ts_recv"])
        later = _SPY["ts_recv"] + 1
        for ticker, item in (
            ("SPY", {}),
            ("SPY", {"key": "SPY"}),
            (" ", _SPY["content"]),
            ("$", _SPY["content"]),
        ):
            assert lmp.record_from_level_one_equity(ticker, item, received_ts=later) is False
        assert live_price_rows.price_row("SPY", _SPY["ts_recv"]) == row
    finally:
        _forget("SPY")


def test_the_price_row_serves_schwabs_day_change_as_sent_a_flat_day_with_no_sign():
    """The day's change is REGULAR_MARKET_CHANGE_PERCENT; its 0 has no direction: 0.00%, no sign.

    $VIX on a Saturday: NET_CHANGE_PERCENT 0 against a CLOSE_PRICE Schwab moved to Friday's close,
    the day's change -9.01%; the screen shows the day's (the 0.00% it showed before this, message
    591). SPY at Friday 2026-12-04's open: Schwab set the day's change to 0. Operator, message
    461: a value keeps its true direction when it rounds to zero, and a measure with no direction
    carries no sign (numeric_contract._signed).
    """
    (at_open,) = [m for m in _DAYS if m["received_et"].startswith("2026-12-04T09:29:58")]
    mark_feed_live("SPY", "$VIX", "ZZNEVER")
    _forget("SPY", "$VIX")
    try:
        lmp.record_from_level_one_equity("SPY", _SPY["content"], received_ts=_SPY["ts_recv"])
        assert (
            live_price_rows.price_row("SPY", _SPY["ts_recv"])["REGULAR_MARKET_CHANGE_PERCENT"]
            == _SPY["content"]["REGULAR_MARKET_CHANGE_PERCENT"]
            == -0.509189
        )
        assert (_VIX["content"]["NET_CHANGE_PERCENT"], _VIX["content"]["SECURITY_STATUS"]) == (
            0,
            "Closed",
        )
        lmp.record_from_level_one_equity("$VIX", _VIX["content"], received_ts=_VIX["ts_recv"])
        vix = live_price_rows.price_row("$VIX", _VIX["ts_recv"])
        assert (vix["REGULAR_MARKET_CHANGE_PERCENT"], vix["NET_CHANGE_PERCENT"]) == (-9.013485, 0.0)
        assert (vix["REGULAR_MARKET_CHANGE_PERCENT_text"], vix["NET_CHANGE_PERCENT_text"]) == (
            "-9.01%",
            "0.00%",
        )
        assert (
            live_price_rows.price_row("ZZNEVER", _SPY["ts_recv"])["REGULAR_MARKET_CHANGE_PERCENT"]
            is None
        )  # Schwab sent nothing
        # each as the screen shows it: signed, two decimals; nothing sent, no text
        texts = {
            tk: live_price_rows.price_row(tk, _SPY["ts_recv"])["REGULAR_MARKET_CHANGE_PERCENT_text"]
            for tk in ("SPY", "$VIX", "ZZNEVER")
        }
        assert texts == {"SPY": "-0.51%", "$VIX": "-9.01%", "ZZNEVER": None}
        lmp.record_from_level_one_equity("SPY", at_open["content"], received_ts=at_open["ts_recv"])
        flat = live_price_rows.price_row("SPY", at_open["ts_recv"])
        assert (  # a flat day is a value
            flat["REGULAR_MARKET_CHANGE_PERCENT"],
            flat["REGULAR_MARKET_CHANGE_PERCENT_text"],
        ) == (0.0, "0.00%")
    finally:
        _forget("SPY", "$VIX")
        mark_feed_down()


def test_the_day_change_holds_its_last_value_until_schwab_starts_the_next_day_at_0():
    """SPY and $SPX from Thursday's close to Friday's open and Saturday's start, as Schwab sent.

    After Thursday's close the day's change holds Thursday's (SPY +0.04%, $SPX +0.06%) through
    the night, while Schwab moves CLOSE_PRICE to Thursday's close and NET_CHANGE_PERCENT reads the
    move since (an index, which trades no extended hours, 0); at the open Schwab sets the day's
    change to 0 (SPY 09:29:58 ET), then it moves with Friday's session; on Saturday it holds
    Friday's (SPY -1.50%, $SPX -1.47%, $NDX -2.59%, $VIX +17.39%) while NET_CHANGE_PERCENT reads
    -0.66% for SPY and 0 for each index.
    """
    tickers = ("SPY", "$SPX", "$NDX", "$VIX")
    mark_feed_live(*tickers)
    _forget(*tickers)
    bus = MessageBus()  # the daemon's: it merges each message into the symbol's record
    shown: dict[str, list[tuple[str, str | None]]] = {tk: [] for tk in tickers}
    try:
        for m in _DAYS:
            tk = m["content"]["key"]
            _topic, rec = on_the_bus(bus, "LEVELONE_EQUITIES", m["content"], m["ts_recv"])
            assert lmp.record_from_level_one_equity(tk, rec["content"], received_ts=rec["ts_recv"])
            row = live_price_rows.price_row(tk, m["ts_recv"])
            shown[tk].append((m["received_et"][:19], row["REGULAR_MARKET_CHANGE_PERCENT_text"]))
        assert shown == {
            "SPY": [
                ("2026-12-03T16:10:00", "+0.04%"),
                ("2026-12-04T03:29:02", "+0.04%"),  # NET_CHANGE_PERCENT alone: the day's stands
                ("2026-12-04T07:40:51", "+0.04%"),
                ("2026-12-04T09:29:58", "0.00%"),  # the open: a new day starts at 0
                ("2026-12-04T09:30:47", "-0.71%"),
                ("2026-12-05T04:37:46", "-1.50%"),  # Saturday: Friday's last value
            ],
            "$SPX": [
                ("2026-12-03T16:04:41", "+0.06%"),
                ("2026-12-04T00:05:10", "+0.06%"),  # CLOSE_PRICE moved, NET_CHANGE_PERCENT 0
                ("2026-12-04T07:40:51", "+0.06%"),
                ("2026-12-04T09:30:47", "-0.79%"),
                ("2026-12-05T04:37:46", "-1.47%"),
            ],
            "$NDX": [("2026-12-05T04:37:46", "-2.59%")],
            "$VIX": [("2026-12-05T04:37:46", "+17.39%")],
        }
        saturday = {
            tk: live_price_rows.price_row(tk, _DAYS[-1]["ts_recv"])
            for tk in ("$SPX", "$NDX", "$VIX")
        }
        assert {
            tk: (r["REGULAR_MARKET_CHANGE_PERCENT"], r["NET_CHANGE_PERCENT"])
            for tk, r in saturday.items()
        } == {
            "$SPX": (-1.470568, 0.0),
            "$NDX": (-2.591742, 0.0),
            "$VIX": (17.388949, 0.0),
        }
    finally:
        _forget(*tickers)
        mark_feed_down()
