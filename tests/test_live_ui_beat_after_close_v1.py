"""A page whose connection ends is sent nothing more: the beat never sends to a closed page.

Production's log, 2026-11-20 08:53:26: a page was dropped (live_ui.PageSocket), its pump's next
send found the connection gone, and the beat, holding a copy of the pages taken before it waited
on another page, then sent to it: starlette refuses every send on a socket whose send has failed
("Cannot call "send" once a close message has been sent."), and the normal end of a page was
logged as an error with its traceback (six times that day).

Real code: live_ui.LiveUiServer serving starlette WebSockets, each over its ASGI receive and send
as uvicorn hands them to starlette; a connection uvicorn has lost raises uvicorn's own
ClientDisconnected on a send and delivers websocket.disconnect on a receive. INDUCED: the order of
events, held so it is the one production met: the beat waits on one page while the other page's
connection ends and its own send finds it gone.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from starlette.types import Message
from starlette.websockets import WebSocket
from uvicorn.protocols.utils import ClientDisconnected

from app.market_data.schwab.streaming import live_ui
from tests.feed_live_helper import daemon_status
from tests.shared_helpers import until

#: a page's connection ending: no Schwab value reaches it
pytestmark = pytest.mark.no_schwab_value


class _Connection:
    """One page's connection as uvicorn serves it to starlette: its ASGI receive and send.

    Its first beat is held until `release` (`held` set while it waits); once `lose` cuts it, a
    send raises ClientDisconnected and a receive gets websocket.disconnect, as uvicorn's do.
    """

    def __init__(self) -> None:
        self.inbox: asyncio.Queue[dict] = asyncio.Queue()
        self.inbox.put_nowait({"type": "websocket.connect"})
        self.lost = False
        self.held = asyncio.Event()
        self.release = asyncio.Event()
        self.frames: list[dict] = []
        self.ws: WebSocket | None = None

    async def receive(self) -> Message:
        return await self.inbox.get()

    async def send(self, message: Message) -> None:
        if self.lost:
            raise ClientDisconnected
        if message["type"] == "websocket.send" and json.loads(message["text"])["type"] == "feed":
            self.held.set()
            await self.release.wait()
            if self.lost:
                raise ClientDisconnected
        if message["type"] == "websocket.send":
            self.frames.append(json.loads(message["text"]))

    def lose(self) -> None:
        self.lost = True
        self.inbox.put_nowait({"type": "websocket.disconnect", "code": 1006})

    async def serve(self, srv: live_ui.LiveUiServer) -> None:
        """Be accepted as a page's socket and served by `srv`, as uvicorn hands it over."""
        self.ws = WebSocket(
            {"type": "websocket", "path": "/ws", "headers": []}, self.receive, self.send
        )
        await self.ws.accept()
        await srv.serve_client(self.ws)


def test_a_page_that_asks_for_one_symbol_twice_is_told_both_and_served_it_once():
    """A page's subscribe naming SPY twice, as typed and in lower case.

    The page is told what each name it asked for is (both, each the one key SPY), and holds SPY
    once: one row a beat, never two of one price.
    """
    srv = live_ui.LiveUiServer(
        daemon_status,
        record_heartbeat=lambda _hb: None,
        panels={},
        on_select=lambda _tk: None,
    )
    conn = _Connection()
    conn.release.set()
    asked = {"op": "subscribe", "symbols": ["SPY", "spy"]}
    conn.inbox.put_nowait({"type": "websocket.receive", "text": json.dumps(asked)})

    async def go() -> frozenset[str]:
        conn.ws = WebSocket(
            {"type": "websocket", "path": "/ws", "headers": []}, conn.receive, conn.send
        )
        await conn.ws.accept()
        page = asyncio.create_task(srv.serve_client(conn.ws))
        await until(lambda: any(f["type"] == "symbols" for f in conn.frames), 5)
        held = next(iter(srv.clients)).symbols
        conn.lose()
        await asyncio.gather(page, return_exceptions=True)
        return held

    held = asyncio.run(asyncio.wait_for(go(), 15))
    told = next(f for f in conn.frames if f["type"] == "symbols")["symbols"]
    assert told == [
        {"requested": "SPY", "key": "SPY", "display": "SPY"},
        {"requested": "spy", "key": "SPY", "display": "SPY"},
    ]
    assert held == frozenset({"SPY"})


def test_a_page_loaded_under_another_commit_is_told_to_load_again():
    """INDUCED: a deploy between a page's subscribes (the program's commit is given here).

    A page that names no commit (its program could read none) goes on, and so does one that names
    the commit the program runs; one that names another, as a page left open across a deploy does
    when its socket comes back, is told to load itself again. A program whose commit is not known
    tells no page to.
    """
    running, other = "a" * 40, "b" * 40

    def answers(served_by: str | None) -> list[bool]:
        srv = live_ui.LiveUiServer(
            daemon_status,
            record_heartbeat=lambda _hb: None,
            panels={},
            on_select=lambda _tk: None,
            running_commit=served_by,
        )
        conn = _Connection()
        conn.release.set()
        for named in (None, running, other):
            asked = {"op": "subscribe", "symbols": ["SPY"], "running_commit": named}
            conn.inbox.put_nowait({"type": "websocket.receive", "text": json.dumps(asked)})

        def told() -> list[dict[str, Any]]:
            return [f for f in conn.frames if f["type"] == "symbols"]

        async def go() -> None:
            conn.ws = WebSocket(
                {"type": "websocket", "path": "/ws", "headers": []}, conn.receive, conn.send
            )
            await conn.ws.accept()
            page = asyncio.create_task(srv.serve_client(conn.ws))
            await until(lambda: len(told()) == 3, 5)
            conn.lose()
            await asyncio.gather(page, return_exceptions=True)

        asyncio.run(asyncio.wait_for(go(), 15))
        return [f["reload"] for f in told()]

    assert answers(running) == [False, False, True]
    assert answers(None) == [False, False, False]


def test_a_page_whose_connection_ends_while_the_beat_waits_is_not_sent_the_beat(caplog):
    caplog.set_level(logging.INFO, logger=live_ui.__name__)
    srv = live_ui.LiveUiServer(
        daemon_status,
        record_heartbeat=lambda _hb: None,
        panels={},
        on_select=lambda _tk: None,
    )
    stats = srv.stats  # the page socket's own counts

    async def go() -> None:
        conns = [_Connection(), _Connection()]
        pages = [asyncio.create_task(c.serve(srv)) for c in conns]
        while len(srv.clients) < 2:
            await asyncio.sleep(0)
        beats = asyncio.create_task(srv.beat_loop())
        # the beat waits on the first page it sends to
        while not any(c.held.is_set() for c in conns):
            await asyncio.sleep(0.01)
        waited = next(c for c in conns if c.held.is_set())
        gone = next(c for c in conns if c is not waited)
        gone_client = next(c for c in srv.clients if c.ws is gone.ws)
        # meanwhile the other page's connection ends, and its pump's next send (a row it was
        # owed, woken first) finds it gone
        gone_client.symbols = frozenset({"SPY"})
        gone_client.pending = {"SPY"}
        gone_client.wake.set()
        gone.lose()
        page = pages[conns.index(gone)]
        await asyncio.wait_for(asyncio.shield(page), 5)
        assert gone_client not in srv.clients and stats["clients"] == 1
        # the beat goes on: the page it waited on gets it, and the page that is gone gets nothing
        waited.release.set()
        # the next beat reached it too: the beat that waited has been through every page
        await until(lambda: sum(f["type"] == "feed" for f in waited.frames) >= 2, 5)
        beats.cancel()
        waited.lose()
        await asyncio.gather(beats, *pages, return_exceptions=True)
        assert gone.frames == []

    asyncio.run(asyncio.wait_for(go(), 15))
    refused = [r for r in caplog.records if "Cannot call" in r.getMessage()]
    assert refused == [], [r.getMessage() for r in refused]
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


class _Failing(_Connection):
    """A page's connection whose server refuses each beat's send: a RuntimeError, no disconnect.

    Starlette turns a send's OSError into a disconnect (WebSocketDisconnect, 1006); any other
    error reaches the sender as raised, as its own refusal after a failed send does.
    """

    async def send(self, message: Message) -> None:
        if message["type"] == "websocket.send" and json.loads(message["text"])["type"] == "feed":
            raise RuntimeError("the server refused the frame")
        await super().send(message)


def test_a_beat_one_browser_fails_to_take_is_counted_and_logged_and_the_others_get_theirs(caplog):
    """INDUCED: one page's connection refuses its beat with an error that is no disconnect.

    The beat counts it (beat_send_failures) and logs it with its error, and the other page takes
    each beat. A failure the beat let out would end it, and every page would stop hearing the
    feed.
    """
    caplog.set_level(logging.INFO, logger=live_ui.__name__)
    srv = live_ui.LiveUiServer(
        daemon_status,
        record_heartbeat=lambda _hb: None,
        panels={},
        on_select=lambda _tk: None,
    )

    async def go() -> None:
        taking, failing = _Connection(), _Failing()
        taking.release.set()  # it takes each beat as it comes
        pages = [asyncio.create_task(c.serve(srv)) for c in (taking, failing)]
        while len(srv.clients) < 2:
            await asyncio.sleep(0)
        beats = asyncio.create_task(srv.beat_loop())

        def taken() -> int:
            return sum(f["type"] == "feed" for f in taking.frames)

        await until(lambda: taken() >= 2 and srv.stats["beat_send_failures"] >= 2, 5)
        beats.cancel()
        taking.lose()
        failing.lose()
        await asyncio.gather(beats, *pages, return_exceptions=True)

    asyncio.run(asyncio.wait_for(go(), 15))
    failed = [r for r in caplog.records if r.getMessage().startswith("live ui beat to one browser")]
    said = "RuntimeError: the server refused the frame"
    assert failed and all(said in r.getMessage() for r in failed)
    assert all(r.exc_info for r in failed), "each with its traceback"


def test_a_price_row_is_sent_while_a_panel_is_still_being_built():
    """INDUCED: a panel whose producer is held, as the matrix's works a while at each price.

    The page shows the panel for SPY and is sent SPY's rows. A second price row comes while the
    panel is still being built: it reaches the page at once, before the panel does (operator
    2026-12-24: "there should be no delay").
    """
    building, finish = threading.Event(), threading.Event()

    def slow(_asked: live_ui.Asked) -> dict[str, Any]:
        building.set()
        finish.wait(10)
        return {"built": True}

    srv = live_ui.LiveUiServer(
        daemon_status,
        record_heartbeat=lambda _hb: None,
        panels={"slow": slow},
        priced=("slow",),
        on_select=lambda _tk: None,
    )
    conn = _Connection()
    conn.release.set()
    asked = {"op": "subscribe", "symbols": ["SPY"], "ticker": "SPY", "panels": {"slow": {}}}
    conn.inbox.put_nowait({"type": "websocket.receive", "text": json.dumps(asked)})

    def kinds() -> list[str]:
        return [f["type"] for f in conn.frames]

    async def go() -> list[str]:
        conn.ws = WebSocket(
            {"type": "websocket", "path": "/ws", "headers": []}, conn.receive, conn.send
        )
        await conn.ws.accept()
        page = asyncio.create_task(srv.serve_client(conn.ws))
        await until(lambda: building.is_set() and "quotes" in kinds(), 5)
        before = kinds().count("quotes")
        srv.on_row("SPY")  # a price row while the panel is still being built
        await until(lambda: kinds().count("quotes") == before + 1, 5)
        while_building = kinds()
        finish.set()
        await until(lambda: "slow" in kinds(), 5)
        conn.lose()
        await asyncio.gather(page, return_exceptions=True)
        return while_building

    try:
        while_building = asyncio.run(asyncio.wait_for(go(), 20))
    finally:
        finish.set()
    assert "slow" not in while_building and while_building.count("quotes") == 2
    assert next(f for f in conn.frames if f["type"] == "slow")["built"] is True


def test_a_panel_is_built_once_for_every_page_that_shows_it():
    """INDUCED: two pages on one panel of SPY, and a build held while a second change is marked.

    One producer, every page a consumer (operator 2026-12-24): a change is built once and both
    pages are sent that one frame. A change marked while a build is under way is in neither
    page's frame of that build, so one more build follows, again one for both, and each page
    ends on the newest.
    """
    hold, built = threading.Event(), [0]
    hold.set()

    def panel(_asked: live_ui.Asked) -> dict[str, Any]:
        built[0] += 1
        n = built[0]
        hold.wait(10)
        return {"n": n}

    srv = live_ui.LiveUiServer(
        daemon_status,
        record_heartbeat=lambda _hb: None,
        panels={"panel": panel},
        on_select=lambda _tk: None,
    )
    conns = [_Connection(), _Connection()]
    asked = {"op": "subscribe", "symbols": ["SPY"], "ticker": "SPY", "panels": {"panel": {}}}
    for conn in conns:
        conn.release.set()
        conn.inbox.put_nowait({"type": "websocket.receive", "text": json.dumps(asked)})

    def seen(conn: _Connection) -> list[int]:
        return [f["n"] for f in conn.frames if f["type"] == "panel"]

    async def go() -> tuple[int, int, int]:
        pages = [asyncio.create_task(c.serve(srv)) for c in conns]
        await until(lambda: all(seen(c) for c in conns), 5)
        first = built[0]
        srv.mark_all("SPY", ("panel",))  # one change: one build, sent to both pages
        await until(lambda: all(seen(c)[-1] == first + 1 for c in conns), 5)
        once = built[0]
        hold.clear()
        srv.mark_all("SPY", ("panel",))
        await until(lambda: built[0] == once + 1, 5)  # its build is under way, held
        srv.mark_all("SPY", ("panel",))  # a change that build does not hold
        hold.set()
        await until(lambda: all(seen(c)[-1] == once + 2 for c in conns), 5)
        for c in conns:
            c.lose()
        await asyncio.gather(*pages, return_exceptions=True)
        return first, once, built[0]

    try:
        first, once, last = asyncio.run(asyncio.wait_for(go(), 30))
    finally:
        hold.set()
    # the price rows too: one row held for a symbol, and each page sent that one
    rows = [[f["rows"] for f in c.frames if f["type"] == "quotes"][-1] for c in conns]
    assert rows[0] == rows[1] and [r["ticker"] for r in rows[0]] == ["SPY"]
    assert (
        list(srv.rows) == ["SPY"] and json.loads(live_ui._json({**srv.rows["SPY"]})) == rows[0][0]
    )
    assert once == first + 1, "one change marked for two pages is built once"
    assert last == once + 2, "two changes, the second marked during the first's build: two builds"
    assert seen(conns[0])[-2:] == seen(conns[1])[-2:] == [once + 1, once + 2]


def test_each_panels_frame_is_built_in_the_lane_given_one_build_at_a_time():
    """INDUCED: two pages, one on a panel of SPY and one on it of QQQ, each build taking 0.2 s.

    A frame is built in the lane the server is given (the program gives the levels' pricing
    queue, server.chain_pricing), never on a thread a panel: both builds are on the lane's one
    thread and neither runs while the other does. On threads of their own both ran at once,
    each a busy thread beside the loop that takes Schwab's stream (2026-12-28).
    """
    lane = ThreadPoolExecutor(max_workers=1, thread_name_prefix="lane")
    never, guard = threading.Event(), threading.Lock()
    under_way, most, threads = [0], [0], set[str]()

    def panel(_asked: live_ui.Asked) -> dict[str, Any]:
        with guard:
            under_way[0] += 1
            most[0] = max(most[0], under_way[0])
            threads.add(threading.current_thread().name)
        never.wait(0.2)
        with guard:
            under_way[0] -= 1
        return {}

    srv = live_ui.LiveUiServer(
        daemon_status,
        record_heartbeat=lambda _hb: None,
        panels={"panel": panel},
        on_select=lambda _tk: None,
        lane=lane,
    )
    conns = {"SPY": _Connection(), "QQQ": _Connection()}
    for tk, conn in conns.items():
        asked = {"op": "subscribe", "symbols": [tk], "ticker": tk, "panels": {"panel": {}}}
        conn.release.set()
        conn.inbox.put_nowait({"type": "websocket.receive", "text": json.dumps(asked)})

    async def go() -> None:
        pages = [asyncio.create_task(c.serve(srv)) for c in conns.values()]
        await until(
            lambda: all(any(f["type"] == "panel" for f in c.frames) for c in conns.values()), 10
        )
        for c in conns.values():
            c.lose()
        await asyncio.gather(*pages, return_exceptions=True)

    try:
        asyncio.run(asyncio.wait_for(go(), 30))
    finally:
        lane.shutdown()
    assert {f["ticker"] for c in conns.values() for f in c.frames if f["type"] == "panel"} == {
        "SPY",
        "QQQ",
    }
    assert threads == {"lane_0"}
    assert most[0] == 1, "no build ran while another did"


def test_a_frame_that_waits_its_turn_is_built_at_the_time_its_turn_begins():
    """INDUCED: a panel's frame queued behind a job of the lane that ends 7 s later.

    The time a panel's producer is given is read as the frame's turn begins, never when the
    frame was queued: behind a pricing, the frame is built on the levels that pricing published,
    and a time older than they are gave their age as less than none (the live matrix read
    "chain as of 01:53 PM CT, -1s old", 2026-12-28).
    """
    lane = ThreadPoolExecutor(max_workers=1, thread_name_prefix="lane")
    ahead, clock = threading.Event(), [100.0]
    srv = live_ui.LiveUiServer(
        daemon_status,
        record_heartbeat=lambda _hb: None,
        panels={"panel": lambda asked: {"built_at": asked.now}},
        on_select=lambda _tk: None,
        clock=lambda: clock[0],
        lane=lane,
    )
    lane.submit(ahead.wait, 10)
    conn = _Connection()
    asked = {"op": "subscribe", "symbols": ["SPY"], "ticker": "SPY", "panels": {"panel": {}}}
    conn.release.set()
    conn.inbox.put_nowait({"type": "websocket.receive", "text": json.dumps(asked)})

    async def go() -> None:
        page = asyncio.create_task(conn.serve(srv))
        await until(lambda: len(srv.built) == 1, 10)
        clock[0] = 107.0
        ahead.set()
        await until(lambda: any(f["type"] == "panel" for f in conn.frames), 10)
        conn.lose()
        await asyncio.gather(page, return_exceptions=True)

    try:
        asyncio.run(asyncio.wait_for(go(), 30))
    finally:
        ahead.set()
        lane.shutdown()
    assert [f["built_at"] for f in conn.frames if f["type"] == "panel"] == [107.0]
