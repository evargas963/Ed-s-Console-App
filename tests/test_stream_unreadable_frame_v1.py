"""Feed's connection carries on: a frame it cannot parse is skipped; a dropped one is made again.

Feed's connection (feed.connection.Connection, run by capture.Daemon.run) on the real schwab-py
StreamClient, logged in to Schwab's streamer played locally (tests/schwab_stream_standin.py)
through Schwab's REST host played locally (tests/schwab_rest_standin.py).
Real data: Schwab's LEVELONE_EQUITIES data frame (tests/fixtures/
real_schwab_field_number_replies_2026_10_12.json, level_one_equities_data). STAND-INS (named in
the stand-ins): the streamer's login, a code-0 answer's message; the text that is not JSON, sent
on NYSE_BOOK, which no logged frame of Schwab's was; the streamer closing a connection once it is
logged in (INDUCED).
"""

from __future__ import annotations

import asyncio
import logging
import threading

from app.market_data.schwab.streaming import capture
from feed import connection
from stream_spine import HealthRegistry, MessageBus, held_key
from tests.schwab_rest_standin import LocalSchwab
from tests.schwab_stream_standin import FIELD_REPLIES, LocalStreamer
from tests.shared_helpers import until

#: what the streamer sends on NYSE_BOOK in place of a frame: text schwab-py cannot parse
NOT_JSON = "<html>Service Unavailable</html>"


def test_a_frame_that_cannot_be_parsed_is_skipped_and_the_connection_carries_on(tmp_path, caplog):
    """The quote before it is published, the answers after it are read, on one session."""
    quote = FIELD_REPLIES["level_one_equities_data"]
    streamer = LocalStreamer({}, {"LEVELONE_EQUITIES": quote, "NYSE_BOOK": NOT_JSON})
    rest = LocalSchwab(streamer.url)
    client = rest.client(tmp_path)
    bus = MessageBus()
    daemon = capture.Daemon(bus, HealthRegistry(), ["SPY"])
    symbols = [item["key"] for item in quote["content"]]

    async def go():
        stop = asyncio.Event()
        run = asyncio.create_task(daemon.run(lambda: client, stop))
        # NASDAQ_BOOK is answered after NYSE_BOOK's frame, so it is held once that frame was read
        await until(lambda: daemon.connection.held["NASDAQ_BOOK"])
        stop.set()
        await asyncio.wait_for(run, 10)

    try:
        with caplog.at_level(logging.WARNING, logger="capture"):
            asyncio.run(go())
    finally:
        streamer.close()
        rest.close()
    skipped = [r for r in caplog.records if "skipped a frame" in r.getMessage()]
    assert len(skipped) == 1 and "UnparsableMessage" in skipped[0].getMessage()
    assert [r["command"] for r in streamer.requests].count("LOGIN") == 1, "no reconnect"
    for sym in symbols:  # every quote of Schwab's frame before it, published
        assert held_key("LEVELONE_EQUITIES", sym) in bus.current, sym


def test_a_frame_whose_data_names_no_service_is_skipped_and_the_next_one_taken(caplog):
    """INDUCED: a frame from Schwab whose one data entry names no service, then a heartbeat.

    No publisher can be chosen for it: the connection logs the frame skipped with its error and
    takes the next frame, never ending on one frame it cannot hand on.
    """
    conn = capture.Daemon(MessageBus(), HealthRegistry(), []).connection
    with caplog.at_level(logging.WARNING, logger="capture"):
        conn.take({"data": [{"timestamp": 1, "content": []}]}, 1.0)
        conn.take({"notify": [{"heartbeat": "1"}]}, 2.0)
    said = [r.getMessage() for r in caplog.records]
    assert said == ["schwab: skipped a frame (KeyError: 'service')"], said
    assert caplog.records[0].exc_info is not None, "with its traceback"


def test_a_dropped_connection_is_made_again_on_its_waits_and_streams_again(tmp_path, caplog):
    """The streamer closes each of the first three connections once it is logged in (INDUCED).

    Between tries the connection waits RECONNECT_BACKOFF_SEC in order: 1 s after the first, 1 s
    again after the second, which lasted past STEADY_CONNECTION_SEC by the clock handed in, then
    2 s after the third, the second short one in a row; each is waited between half of it and all
    of it, at random. While it is down it says since when and
    why; the fourth connection is asked for the quote again, publishes Schwab's frame and says
    nothing is down.
    """
    quote = FIELD_REPLIES["level_one_equities_data"]
    # the clock handed in to the connection and the streamer: it stands at the time Schwab put on
    # its frame, and moves past a steady connection's length as the second connection starts
    at = quote["timestamp"] / 1000
    tries = 0

    def clock() -> float:
        return at

    def schwab_client():
        """Return the one client; the second connection lasts past a steady one, by `clock`."""
        nonlocal at, tries
        tries += 1
        if tries == 2:
            at += connection.STEADY_CONNECTION_SEC + 1
        return client

    streamer = LocalStreamer({}, {"LEVELONE_EQUITIES": quote}, clock=clock)
    streamer.drops = 3
    rest = LocalSchwab(streamer.url)
    client = rest.client(tmp_path)
    bus = MessageBus()
    symbols = [item["key"] for item in quote["content"]]

    conn = connection.Connection(
        bus, HealthRegistry(), lambda: {"LEVELONE_EQUITIES": ("SPY",)}, clock, ()
    )

    def waits() -> list[str]:
        return [r.getMessage() for r in caplog.records if "reconnecting in" in r.getMessage()]

    async def go() -> tuple[str, bool]:
        stop = asyncio.Event()
        run = asyncio.create_task(conn.run(schwab_client, stop))
        await until(lambda: len(waits()) == 3)
        down = conn.schwab_down
        await until(lambda: all(held_key("LEVELONE_EQUITIES", s) in bus.current for s in symbols))
        back = conn.socket_open(clock())
        stop.set()
        await asyncio.wait_for(run, 10)
        return down, back

    try:
        with caplog.at_level(logging.INFO, logger="capture"):
            down, back = asyncio.run(go())
    finally:
        streamer.close()
        rest.close()
    waited = [float(w.removeprefix("schwab: reconnecting in ").removesuffix(" s")) for w in waits()]
    assert len(waited) == 3 and waited != [1, 1, 2], waits()
    assert all(full / 2 <= w <= full for w, full in zip(waited, (1, 1, 2), strict=True)), waits()
    assert down.startswith("NOT CONNECTED since ") and "ConnectionClosed" in down, down
    # the log names each gap: a connection's end with its reason, then the next connection
    said = [r.getMessage() for r in caplog.records if r.getMessage().startswith("schwab: conn")]
    assert len(said) == 7 and said[::2] == ["schwab: connected"] * 4, said
    assert all(s.startswith("schwab: connection ended (ConnectionClosed") for s in said[1::2]), said
    assert [r["command"] for r in streamer.requests].count("LOGIN") == 4
    assert streamer.asked("LEVELONE_EQUITIES") == [("SUBS", ["SPY"])], "asked again once back"
    assert back is True


def test_the_event_loop_runs_on_while_the_stream_signs_in(tmp_path):
    """INDUCED: the user preferences the stream's login asks for are answered only once released.

    A thread of the test's own, off the event loop, counts the loop's ticks (one each 0.01 s)
    from the request's arrival over the next 0.5 s, then releases the answer: the loop that
    reads Schwab's stream, the bus and the pages' beat runs on meanwhile, and the stream then
    signs in.
    """
    streamer = LocalStreamer({}, data={}, beat=0.05)
    rest = LocalSchwab(streamer.url)
    hold = rest.preferences_hold = threading.Event()
    client = rest.client(tmp_path)
    conn = capture.Daemon(MessageBus(), HealthRegistry(), []).connection
    ticks = [0]
    seen: dict[str, int] = {}

    def release() -> None:
        assert rest.preferences_asked.wait(10), "the login never asked for the preferences"
        seen["arrived"] = ticks[0]
        threading.Event().wait(0.5)  # the interval measured
        seen["released"] = ticks[0]
        hold.set()

    async def go() -> bool:
        async def tick() -> None:
            while True:
                await asyncio.sleep(0.01)
                ticks[0] += 1

        ticker = asyncio.create_task(tick())
        releaser = threading.Thread(target=release, daemon=True)
        releaser.start()
        try:
            stream = await asyncio.wait_for(conn.connect(client), 30)
            signed_in = stream is conn.stream
            await conn.disconnect()
        finally:
            ticker.cancel()
        releaser.join(10)
        return signed_in

    try:
        signed_in = asyncio.run(go())
    finally:
        streamer.close()
        rest.close()
    assert seen["released"] - seen["arrived"] >= 10, seen
    assert signed_in
