"""The watchlist: the one list both processes hold."""

from __future__ import annotations

import pytest

import live_market_plane as lmp
import time_et
from app.market_data.schwab.streaming import capture
from app.market_data.schwab.streaming.capture import stored_watchlist
from stream_spine import CaptureWriter, HealthRegistry, MessageBus
from tests.feed_live_helper import beat_with_no_page

#: the operator's watchlist: no Schwab value reaches it
pytestmark = pytest.mark.no_schwab_value


def test_the_console_and_the_daemon_hold_one_watchlist(tmp_path):
    """ONE-13 (2026-09-28 audit), and one list (2026-10-07).

    The console carries the daemon's watchlist from its heartbeat, and the daemon starts from
    the newest list its writer stored (stream_watchlist), in its order.
    """
    db = tmp_path / "stream_capture.db"
    now = time_et.now()
    writer = CaptureWriter(db)
    writer._write_alone(
        capture.watchlist_message(
            ["SPY", "TSLA"], outcome=capture.ADDED, ticker="TSLA", request_id=1, handled_ts=now
        )
    )
    writer._write_alone(
        capture.watchlist_message(
            ["SPY", "TSLA", "$SPX"],
            outcome=capture.ADDED,
            ticker="$SPX",
            request_id=2,
            handled_ts=now,
        )
    )
    d = capture.Daemon(MessageBus(), HealthRegistry(), capture.stored_watchlist(db))
    lmp.record_feed_heartbeat(beat_with_no_page(d.status(now)))
    assert d.watchlist == lmp.watchlist() == ["SPY", "TSLA", "$SPX"]


def test_a_first_run_with_no_database_starts_with_an_empty_watchlist(tmp_path):
    """2026-10-01 audit: the daemon read its list read-only before the database existed.

    So on a first run it died before its Schwab connection.
    """
    assert stored_watchlist(tmp_path / "not_created_yet.db") == []
