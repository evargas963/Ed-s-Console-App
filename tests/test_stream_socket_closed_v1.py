"""The daemon closes Schwab's stream socket when a connection ends (feed.connection.disconnect).

schwab-py's logout sends LOGOUT and leaves the websocket open; Schwab's Streamer API §1: on
LOGOUT the "Streamer will close the connection". A connection gone silent answers nothing and
closes nothing, so the daemon's end stayed open after each such reconnect. The daemon now drops
its end when the logout fails, without the closing handshake a silent peer would make it wait
for. Real daemon connection against the local streamer (tests/schwab_stream_standin.py) and the
local Schwab (tests/schwab_rest_standin.py).
"""

from __future__ import annotations

import asyncio
import logging

from app.market_data.schwab.streaming import capture
from stream_spine import HealthRegistry, MessageBus, held_key
from tests.schwab_rest_standin import LocalSchwab
from tests.schwab_stream_standin import FIELD_REPLIES, LocalStreamer
from tests.shared_helpers import until


def _connection_ended(tmp_path, *, silent_on_logout: bool, refuses_logout: int | None = None):
    """Run one daemon connection to the local streamer and end it.

    Return whether its socket was closed once the connection had ended, read on the running
    loop as the daemon goes on (asyncio.run's teardown closes what is left, so after it the
    answer would be the teardown's), and how long the end took from the stop.
    """
    streamer = LocalStreamer({}, data={}, beat=0.05)
    streamer.silent_on_logout = silent_on_logout
    streamer.refuses_logout = refuses_logout
    rest = LocalSchwab(streamer.url)
    client = rest.client(tmp_path)
    conn = capture.Daemon(MessageBus(), HealthRegistry(), []).connection

    async def go():
        stop = asyncio.Event()
        run = asyncio.create_task(conn.run_connection(client, stop))
        await until(lambda: conn.stream is not None and conn.stream.schwab_ts is not None, 30)
        stream = conn.stream
        assert stream is not None and stream._socket is not None, "the stream is connected"
        stopped = asyncio.get_running_loop().time()
        stop.set()
        done, _pending = await asyncio.wait([run], timeout=30)
        assert run in done, "the connection did not end"
        took = asyncio.get_running_loop().time() - stopped
        # the daemon goes on: its end of the socket closes, as it would on its own
        await until(lambda: stream._socket.closed, 5, lambda: "the websocket stayed open")
        return stream._socket.closed, took

    try:
        return asyncio.run(go())
    finally:
        streamer.close()
        rest.close()


def test_a_connection_logged_out_is_closed(tmp_path):
    closed, _took = _connection_ended(tmp_path, silent_on_logout=False)
    assert closed, "the websocket stayed open after the logout"


def test_what_schwab_sends_while_the_logout_waits_is_published(tmp_path):
    """Induced condition: a LEVELONE_EQUITIES frame arrives after the LOGOUT, before its answer.

    Real data: Schwab's frame (tests/fixtures/real_schwab_field_number_replies_2026_10_12.json,
    level_one_equities_data), as a stream still delivering sends it at a stop. Each of its quotes
    is published, at the time the logout read its frame.
    """
    quote = FIELD_REPLIES["level_one_equities_data"]
    streamer = LocalStreamer({}, data={}, beat=0.05)
    streamer.data_on_logout = {"LEVELONE_EQUITIES": quote}
    rest = LocalSchwab(streamer.url)
    client = rest.client(tmp_path)
    bus = MessageBus()
    conn = capture.Daemon(bus, HealthRegistry(), []).connection

    async def go():
        stop = asyncio.Event()
        run = asyncio.create_task(conn.run_connection(client, stop))
        await until(lambda: conn.stream is not None and conn.stream.schwab_ts is not None, 30)
        stream = conn.stream
        assert stream is not None, "the stream is connected"
        stop.set()
        await asyncio.wait_for(run, 30)
        return stream

    try:
        stream = asyncio.run(go())
    finally:
        streamer.close()
        rest.close()
    held = {
        item["key"]: bus.current.get(held_key("LEVELONE_EQUITIES", item["key"]))
        for item in quote["content"]
    }
    assert all(held.values()), f"not published: {[k for k, v in held.items() if not v]}"
    (frame_read,) = [t for m, t in stream.read_in_logout if "data" in m]
    for key, published in held.items():
        assert published is not None, key  # each published, as checked above
        topic, msg = published
        assert (topic, msg["ts_recv"]) == (f"quote.{key}", frame_read), key


def test_a_logout_schwab_refuses_is_said_and_the_connection_still_ends(tmp_path, caplog):
    """INDUCED: the streamer answers the LOGOUT with code 3, not 0, then closes the socket.

    The refusal is said in the log with Schwab's answer, and the session is dropped as after any
    logout: its socket closed, the daemon going on to its next connection.
    """
    with caplog.at_level(logging.INFO, logger="capture"):
        closed, _took = _connection_ended(tmp_path, silent_on_logout=False, refuses_logout=3)
    assert closed, "the websocket stayed open after a refused logout"
    said = [
        r.getMessage()
        for r in caplog.records
        if "logout of the old session failed" in r.getMessage()
    ]
    assert said and "ConnectionError: Schwab refused the logout:" in said[0], said


def test_a_silent_connection_is_dropped_when_its_logout_gets_no_answer(tmp_path):
    """Induced condition: the streamer answers no LOGOUT and keeps the socket open."""
    closed, took = _connection_ended(tmp_path, silent_on_logout=True)
    assert closed, "the websocket stayed open after a logout with no answer"
    # the logout's own wait (5 s) and no closing handshake's after it (websockets' 10 s)
    assert took < 9, f"the connection took {took:.1f} s to end"
