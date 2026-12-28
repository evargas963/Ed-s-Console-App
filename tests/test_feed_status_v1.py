"""Once a minute the daemon records the state of each feed.

Per feed: checked at X, socket open, when Schwab last sent anything, subscribed symbols, and when
the feed last carried data -- a quiet feed and a dead one read differently in the database
(operator question 2026-09-27).
"""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing

import live_market_plane as lmp
import server
import time_et
from app.market_data.schwab.streaming import capture
from feed import connection
from stream_spine import LOG, CaptureWriter, HealthRegistry, MessageBus
from tests.feed_live_helper import daemon_status
from tests.schwab_rest_standin import LocalSchwab
from tests.schwab_stream_standin import LocalStreamer
from tests.shared_helpers import fixture_json, until

#: Schwab's NEWS_HEADLINE frame for $SPX at the regular open of 2026-11-20, its items as stored
_NEWS = fixture_json("real_schwab_news_one_frame_spx_2026_11_20.json")


def test_every_feed_gets_one_row_with_the_same_checked_at(tmp_path):
    """One round of the feed status, while the daemon's connection reads Schwab's frames.

    Schwab's streamer (tests/schwab_stream_standin.py, through the real schwab-py client) sends
    Schwab's recorded NEWS_HEADLINE frame
    (tests/fixtures/real_schwab_news_one_frame_spx_2026_11_20.json) once the news SUBS is taken,
    and no data on any other service. Every feed gets one row at the same time, each with the time
    the stream last read a frame; the news feed's last data is when its items reached the bus,
    every other feed's None: no data is None, not a time.
    """
    entry = {
        "service": "NEWS_HEADLINE",
        "timestamp": _NEWS["messages"][0]["timestamp"],
        "command": "SUBS",
        "content": [m["content"] for m in _NEWS["messages"]],
    }
    streamer = LocalStreamer({}, {"NEWS_HEADLINE": entry})
    rest = LocalSchwab(streamer.url)
    db = tmp_path / "stream_capture.db"
    writer = CaptureWriter(db)
    bus, health = MessageBus(), HealthRegistry()
    daemon = capture.Daemon(bus, health, ["SPY"])
    log = bus.subscribe("", policy=LOG)  # as the database writer reads the bus

    async def go():
        stop = asyncio.Event()
        run = asyncio.create_task(daemon.connection.run_connection(rest.client(tmp_path), stop))
        await until(lambda: run.done() or health.last("NEWS_HEADLINE"), state=lambda: run)
        one = asyncio.Event()
        one.set()  # one round, then stop
        await capture.record_feed_status(daemon, one)
        stop.set()
        await asyncio.wait_for(run, 10)

    try:
        asyncio.run(go())
    finally:
        streamer.close()
        rest.close()

    while not log.queue.empty():
        writer._write_alone(log.queue.get_nowait())
    with closing(sqlite3.connect(db)) as c, c:
        rows = c.execute(
            "SELECT checked_ts, feed_service, schwab_last_frame_ts, last_data_ts "
            "FROM stream_feed_status ORDER BY feed_service"
        ).fetchall()
    news_at = health.last("NEWS_HEADLINE")
    assert news_at is not None
    assert {r[1] for r in rows} == set(connection.SERVICES)
    assert len({r[0] for r in rows}) == 1, "every feed is checked at the same X"
    assert len({r[2] for r in rows}) == 1 and rows[0][2] >= news_at, "the stream's last frame"
    news = [r for r in rows if r[1] == "NEWS_HEADLINE"][0]
    assert news[3] == news_at
    assert all(r[3] is None for r in rows if r[1] != "NEWS_HEADLINE"), "no data is None, not a time"


def test_a_frame_is_timed_once_and_what_it_carries_takes_that_time(tmp_path):
    """The time the stream read a frame is the time of everything the frame carries.

    A daemon with an empty watchlist asks for the market context and then the index futures
    (capture.Daemon.wanted). Schwab's streamer (tests/schwab_stream_standin.py, through the real
    schwab-py client), whose heartbeat does not come in the test's time (INDUCED), answers each
    request and then sends Schwab's recorded NEWS_HEADLINE frame
    (tests/fixtures/real_schwab_news_one_frame_spx_2026_11_20.json). Its items reach the bus with
    one time, the feed's last data. Once every service holds its symbols the last frame read is
    the last answer, whose record carries the time the stream read it (feed.stream.TimedStream,
    last_frame_ts). The answer to the news SUBS is one frame too: the subscription's record and
    the start of the hold are its one time.
    """
    entry = {
        "service": "NEWS_HEADLINE",
        "timestamp": _NEWS["messages"][0]["timestamp"],
        "command": "SUBS",
        "content": [m["content"] for m in _NEWS["messages"]],
    }
    streamer = LocalStreamer({}, {"NEWS_HEADLINE": entry}, beat=3600)
    rest = LocalSchwab(streamer.url)
    bus, health = MessageBus(), HealthRegistry()
    conn = capture.Daemon(bus, health, []).connection
    seen = bus.subscribe("", policy=LOG)
    read: dict[str, float | None] = {}

    def all_read() -> bool:
        asked = (*capture.MARKET_CONTEXT_SERVICES, *lmp.FUTURES_SERVICES)
        held = all(conn.held[s] for s in asked)
        return held and health.last("NEWS_HEADLINE") is not None

    async def go():
        stop = asyncio.Event()
        run = asyncio.create_task(conn.run_connection(rest.client(tmp_path), stop))
        await until(lambda: run.done() or all_read(), state=lambda: run)
        read["frame"] = conn.stream.last_frame_ts if conn.stream is not None else None
        read["hold"] = conn.held_since("NEWS_HEADLINE", "$SPX")
        stop.set()
        await asyncio.wait_for(run, 10)

    try:
        asyncio.run(go())
    finally:
        streamer.close()
        rest.close()

    sent = []
    while not seen.queue.empty():
        sent.append(seen.queue.get_nowait())
    news = [m for topic, m in sent if topic.startswith("news.")]
    answers = [m for topic, m in sent if topic == "sub.NEWS_HEADLINE"]
    assert read["frame"] is not None
    assert len(news) == 2 and {m["ts_recv"] for m in news} == {health.last("NEWS_HEADLINE")}
    # the last frame read is the last request's answer: its record is timed as the stream read it
    last = [m for topic, m in sent if topic.startswith("sub.")][-1]
    assert last["service"] == lmp.FUTURES_SERVICES[-1] and last["ts_recv"] == read["frame"]
    assert read["frame"] == max(m["ts_recv"] for _topic, m in sent)
    assert len(answers) == 1 and answers[0]["ts_recv"] == read["hold"]


def test_the_console_reports_the_recorders_own_line(tmp_path):
    """The console's status line takes the Recorder's word from the heartbeat, not the database.

    A writer with one row committed: the line is its own (state, rows, what it holds); with no
    heartbeat, or a daemon with no writer, the line says nothing was reported.
    """
    writer = CaptureWriter(tmp_path / "ed.db")
    now = time_et.now()
    writer._write_alone(
        (
            "feedstatus.NEWS_HEADLINE",
            {
                "checked_ts": now,
                "feed_service": "NEWS_HEADLINE",
                "schwab_socket_open": True,
                "schwab_last_frame_ts": None,
                "symbols_held": 1,
                "last_data_ts": None,
            },
        )
    )
    status = writer.status()
    beat = daemon_status(now)  # the daemon's status as it beats then, its writer's set below
    assert server._record_state({**beat, "writer": status}) == f"record: {status['line']}"
    assert "1 rows" in status["line"] and "held in memory: 0 messages" in status["line"]
    assert server._record_state(None) == server._record_state({**beat, "writer": None})
    assert server._record_state(None) == "record: NOT REPORTED"


class _StreamFailingOnce:
    """A stream whose first read of its last frame's time fails (an induced condition)."""

    def __init__(self):
        self.reads = 0

    @property
    def last_frame_ts(self):
        self.reads += 1
        if self.reads == 1:
            raise RuntimeError("boom")
        return 1000.0


def test_a_failed_round_is_logged_and_the_next_round_runs(caplog):
    bus, health = MessageBus(), HealthRegistry()
    daemon = capture.Daemon(bus, health)
    daemon.connection.stream = _StreamFailingOnce()

    async def go():
        stop = asyncio.Event()
        task = asyncio.create_task(capture.record_feed_status(daemon, stop, every=0.01))
        # the round after the failed one has read the stream; a round runs with no pause in it,
        # so it has ended when this looks
        await until(lambda: daemon.connection.stream.reads >= 2, 10)
        stop.set()
        await task

    asyncio.run(go())
    written = {topic for topic, _record in bus.current.values() if topic.startswith("feedstatus.")}
    assert "feed status round failed: RuntimeError: boom" in caplog.text
    assert written == {f"feedstatus.{svc}" for svc in connection.SERVICES}, (
        "the round after the failure still wrote"
    )
