"""The streamed percent change (NET_CHANGE_PERCENT) on the price row, the same for every ticker.

The rule: Schwab's value as sent, 0 a value, its feed live.

Real data: SPY's LEVELONE_EQUITIES message of 2026-10-23 15:59:01 ET
(real_spy_level_one_2026_10_23.json, NET_CHANGE_PERCENT -0.509189) and $VIX's of 2026-11-07
23:05:37 ET (real_vix_level_one_zero_change_2026_11_07.json, NET_CHANGE_PERCENT sent as 0), each
as Schwab sent it.
"""

from __future__ import annotations

import json
from pathlib import Path

import live_market_plane as lmp
import live_price_rows
from tests.feed_live_helper import mark_feed_down, mark_feed_live

_FX = Path(__file__).resolve().parent / "fixtures"
_SPY = json.loads((_FX / "real_spy_level_one_2026_10_23.json").read_text(encoding="utf-8"))[
    "messages"
][1]
(_VIX,) = json.loads(
    (_FX / "real_vix_level_one_zero_change_2026_11_07.json").read_text(encoding="utf-8")
)["messages"]


def _forget(*tickers: str) -> None:
    for tk in tickers:
        lmp._by_ticker.pop(tk, None)
        lmp._fields_by_ticker.pop(tk, None)


def test_a_message_with_no_field_read_or_no_symbol_changes_no_row():
    """SPY's real LEVELONE_EQUITIES message of 2026-10-23, then three it is not.

    INDUCED: an empty message, a message carrying only its key, and the real one under a blank
    ticker or a "$" alone each change no row (the intake says False), and SPY's row stands as
    the real message made it.
    """
    _forget("SPY")
    try:
        assert lmp.record_from_level_one_equity("SPY", _SPY["item"], received_ts=_SPY["ts_recv"])
        row = live_price_rows.price_row("SPY", _SPY["ts_recv"])
        later = _SPY["ts_recv"] + 1
        for ticker, item in (
            ("SPY", {}),
            ("SPY", {"key": "SPY"}),
            (" ", _SPY["item"]),
            ("$", _SPY["item"]),
        ):
            assert lmp.record_from_level_one_equity(ticker, item, received_ts=later) is False
        assert live_price_rows.price_row("SPY", _SPY["ts_recv"]) == row
    finally:
        _forget("SPY")


def test_the_price_row_serves_schwabs_percent_change_as_sent_a_flat_day_with_no_sign():
    """$VIX's NET_CHANGE_PERCENT of exactly 0 has no direction, so it reads 0.00% with no sign.

    Operator, message 461: a value keeps its true direction when it rounds to zero, and a
    measure with no direction carries no sign (numeric_contract._signed).
    """
    mark_feed_live("SPY", "$VIX", "ZZNEVER")
    _forget("SPY", "$VIX")
    try:
        lmp.record_from_level_one_equity("SPY", _SPY["item"], received_ts=_SPY["ts_recv"])
        assert (
            live_price_rows.price_row("SPY", _SPY["ts_recv"])["chg_pct"]
            == _SPY["item"]["NET_CHANGE_PERCENT"]
            == -0.509189
        )
        assert _VIX["item"]["NET_CHANGE_PERCENT"] == 0
        lmp.record_from_level_one_equity("$VIX", _VIX["item"], received_ts=_VIX["ts_recv"])
        assert (
            live_price_rows.price_row("$VIX", _VIX["ts_recv"])["chg_pct"] == 0.0
        )  # a flat day is a value
        assert (
            live_price_rows.price_row("ZZNEVER", _SPY["ts_recv"])["chg_pct"] is None
        )  # Schwab sent nothing
        # each as the screen shows it: signed, two decimals; nothing sent, no text
        texts = {
            tk: live_price_rows.price_row(tk, _SPY["ts_recv"])["chg_pct_text"]
            for tk in ("SPY", "$VIX", "ZZNEVER")
        }
        assert texts == {"SPY": "-0.51%", "$VIX": "0.00%", "ZZNEVER": None}
    finally:
        _forget("SPY", "$VIX")
        mark_feed_down()
