"""Schwab -> the levels page. Each level's As-of column carries that level's time."""

from __future__ import annotations

from datetime import datetime

import pytest

import server
from push import levels as push_levels
from state import price_level_store
from tests.feed_live_helper import (
    daemon_bars,
    forget_bars,
    hold_schwab_daily,
    stream_daemon_bars,
)
from time_et import ET, ct_label

_BARS = daemon_bars("real_daemon_bars_spy_tsla_2026_10_01_02.json")


def test_the_levels_page_carries_each_levels_time():
    """Saturday 2026-10-03 12:00 ET.

    SPY's VWAP keeps its price, and the time beside its age is
    the snapshot's time. The market being closed does not remove either.
    """
    closed = datetime(2026, 10, 3, 12, 0, tzinfo=ET)
    forget_bars("SPY", "TSLA")
    try:
        stream_daemon_bars(_BARS)
        server._publish_price_levels("SPY", closed)
        body = push_levels.levels_payload("SPY", "1", closed)
        vwap = next(r for r in body["levels"] if r["id"] == "VWAP")
        snap = price_level_store.canonical_price_level_snapshot("SPY", closed)
        assert snap is not None, "SPY's price levels are built"
        held = snap.levels["VWAP"]
        assert vwap["key_level_price"] is not None and held.as_of_ts_utc is not None
        # the level's time is served once, as the text the page shows: no second, raw copy
        assert vwap["staleness"] == {"as_of_time_ct": ct_label(held.as_of_ts_utc)}
    finally:
        forget_bars("SPY", "TSLA")


@pytest.mark.parametrize(
    "now, window",
    [
        (datetime(2026, 10, 3, 12, 0, tzinfo=ET), "2026-10-01 RTH close -> 2026-10-02 RTH open"),
        (datetime(2026, 10, 1, 12, 0, tzinfo=ET), "2026-09-30 RTH close -> 2026-10-01 RTH open"),
    ],
)
def test_the_overnight_levels_name_the_sessions_they_span(now, window):
    """SPY's overnight high and low name the sessions their bars span.

    From the prior session Schwab's daily candles name
    (real_pricehistory_spy_tsla_2026_10_07.json). Saturday 2026-10-03: Thursday's regular close
    to Friday's regular open. Thursday 2026-10-01, the first day the bars hold: Schwab's candle of
    Wednesday 09-30 makes it the prior session, though no bar of it is held.
    """
    forget_bars("SPY", "TSLA")
    try:
        stream_daemon_bars(_BARS)
        hold_schwab_daily("SPY")
        server._publish_price_levels("SPY", now)
        body = push_levels.levels_payload("SPY", "1", now)
        extended = [r for r in body["levels"] if r["family"] == "extended_hours"]
        assert {r["id"] for r in extended} == {"OVERNIGHT_HIGH", "OVERNIGHT_LOW"}
        for row in extended:
            provenance = row["provenance"]
            assert "window" in provenance and provenance["window"] == window
    finally:
        forget_bars("SPY", "TSLA")
