"""The index futures are streamed and recorded as Schwab sends them (operator 2026-12-25).

"Add the futures": /ES, /NQ and /RTY on Schwab's LEVELONE_FUTURES and CHART_FUTURES services,
whatever the watchlist holds, each item to the bus and the Recorder with nothing of ours between.

INDUCED: no futures frame of Schwab's stream is captured yet (the services were never asked for
before this change, and CME is shut on 2026-12-25). The two frames here have the shape Schwab's
Streamer API gives them (docs/schwab/schwab_streamer_api.pdf: LEVELONE_FUTURES and CHART_FUTURES,
Response Field Definitions): numbered fields under the contract's key. A capture replaces them
once Schwab has sent one.
"""

from __future__ import annotations

import json

from app.market_data.schwab.streaming import capture
from feed import connection
from stream_spine import CaptureWriter, HealthRegistry, MessageBus, writer_connection

#: INDUCED: one LEVELONE_FUTURES entry and one CHART_FUTURES entry, in the documented shape
QUOTE = {"key": "/ES", "1": 6950.25, "2": 6950.5, "3": 6950.25, "8": 120345, "23": 1860629}
QUOTE_NEXT = {"key": "/ES", "3": 6951.0, "9": 2}
BAR = {
    "key": "/ES",
    "1": 1798214400000,
    "2": 6950.0,
    "3": 6951.5,
    "4": 6949.75,
    "5": 6951.0,
    "6": 812,
}
FRAME_MS = 1798214460123


def _taken(*frames: dict) -> MessageBus:
    """Return the bus after the stream's own reader took `frames` (Connection._dispatch)."""
    bus, health = MessageBus(), HealthRegistry()
    publishers = {s: connection._publisher(s, bus, health) for s in connection.SERVICES}
    for n, frame in enumerate(frames):
        connection._dispatch(publishers, json.loads(json.dumps(frame)), 1798214460.5 + n)
    return bus


def _frame(service: str, item: dict, at: int = FRAME_MS) -> dict:
    return {"data": [{"service": service, "timestamp": at, "command": "SUBS", "content": [item]}]}


def test_the_daemon_asks_for_the_index_futures_whatever_the_watchlist_holds():
    """Each futures service is asked for the three contracts, in one order, on any watchlist."""
    for watchlist in ([], ["SPY"], ["AMZN", "TSLA"]):
        wanted = capture.Daemon(MessageBus(), HealthRegistry(), watchlist).wanted()
        assert wanted["LEVELONE_FUTURES"] == wanted["CHART_FUTURES"] == ("/ES", "/NQ", "/RTY")
        assert "/ES" not in wanted["LEVELONE_EQUITIES"]  # no equity service is asked for one
    # each field number Schwab's document lists for the service, none past it
    assert connection.FIELDS["LEVELONE_FUTURES"] == ",".join(map(str, range(41)))
    assert connection.FIELDS["CHART_FUTURES"] == "0,1,2,3,4,5,6"


def test_a_futures_quote_keeps_schwabs_names_and_merges_field_by_field():
    """A LEVELONE_FUTURES item takes Schwab's names; a later one changes only what it sent."""
    bus = _taken(
        _frame("LEVELONE_FUTURES", QUOTE), _frame("LEVELONE_FUTURES", QUOTE_NEXT, FRAME_MS + 1000)
    )
    [(topic, msg)] = bus.current.values()
    assert topic == "futquote./ES" and msg["src"] == "schwab_futures_l1"
    assert msg["timestamp"] == FRAME_MS + 1000
    assert msg["content"] == {
        "key": "/ES",
        "BID_PRICE": 6950.25,
        "ASK_PRICE": 6950.5,
        "LAST_PRICE": 6951.0,  # the second item's
        "TOTAL_VOLUME": 120345,
        "OPEN_INTEREST": 1860629,
        "LAST_SIZE": 2,
    }


def test_futures_items_are_recorded_as_sent_each_in_its_own_table(tmp_path):
    """The Recorder writes a futures quote and bar whole; no equity table takes one."""
    bus = MessageBus()
    log = bus.subscribe("", policy="log")
    health = HealthRegistry()
    publishers = {s: connection._publisher(s, bus, health) for s in connection.SERVICES}
    for frame in (_frame("LEVELONE_FUTURES", QUOTE), _frame("CHART_FUTURES", BAR)):
        connection._dispatch(publishers, json.loads(json.dumps(frame)), 1798214460.5)
    writer = CaptureWriter(tmp_path / "ed.db")
    while not log.queue.empty():
        writer._write_alone(log.queue.get_nowait())
    db = writer_connection(tmp_path / "ed.db")
    try:
        quotes = db.execute("SELECT * FROM stream_futures_quotes_raw").fetchall()
        bars = db.execute("SELECT * FROM stream_futures_bars_raw").fetchall()
        equity = db.execute(
            "SELECT (SELECT count(*) FROM stream_quotes_raw),"
            " (SELECT count(*) FROM stream_bars_raw)"
        ).fetchone()
    finally:
        db.close()
    [(ts_recv, key, content, timestamp)] = quotes
    assert (ts_recv, key, timestamp) == (1798214460.5, "/ES", FRAME_MS)
    assert json.loads(content) == {
        "key": "/ES",
        "BID_PRICE": 6950.25,
        "ASK_PRICE": 6950.5,
        "LAST_PRICE": 6950.25,
        "TOTAL_VOLUME": 120345,
        "OPEN_INTEREST": 1860629,
    }
    [(_ts, bar_key, bar, bar_ms)] = bars
    assert (bar_key, bar_ms) == ("/ES", FRAME_MS)
    assert json.loads(bar) == {
        "key": "/ES",
        "CHART_TIME_MILLIS": 1798214400000,
        "OPEN_PRICE": 6950.0,
        "HIGH_PRICE": 6951.5,
        "LOW_PRICE": 6949.75,
        "CLOSE_PRICE": 6951.0,
        "VOLUME": 812,
    }
    assert equity == (0, 0)
