"""Schwab -> the console's price row. A silent daemon keeps the last price and reads down."""

from __future__ import annotations

import asyncio
import json
import logging
import threading

import pytest
from websockets.asyncio.client import connect

import live_market_plane as lmp
import live_price_rows
import server
import time_et
from app.market_data.schwab.streaming import live_ui
from tests.shared_helpers import until
from tests.test_live_push_channel_v1 import (
    SPY_LAST,
    _daemon_heartbeat,
    _run,
    _spy_trade,
    listener,
    page_socket_stats,
    serve_page_socket,
)


def _serving(stop: asyncio.Event, beats: list | None = None) -> tuple[asyncio.Task, str]:
    """Start the program's page socket on a port of its own; return its task and its URL.

    Each beat it records is appended to `beats`, when given.
    """
    sock, url = listener()
    ui = asyncio.create_task(
        serve_page_socket(
            stop,
            sock,
            {
                "heartbeat_fn": _daemon_heartbeat(),
                "record_heartbeat": beats.append if beats is not None else lambda _beat: None,
            },
        )
    )
    return ui, url


def test_a_page_frame_the_daemon_cannot_read_is_logged_with_what_arrived(caplog):
    """The daemon's price socket reads every page frame.

    One that is not JSON (text or binary), one that is not a subscribe request with a list of
    symbols, and a symbol in it that is not a string, or is blank, are each logged with what
    arrived (its first 200 characters), never dropped unseen, and the page is still served.
    Each is counted (`page_refused`), and the count rides the beat (`page_socket`). INDUCED: the
    frames are a test's; no page of the program sends one.
    """
    beats: list[dict] = []

    async def go():
        stop = asyncio.Event()
        ui, url = _serving(stop, beats)
        stats = await page_socket_stats()
        assert await until(lambda: "clients" in stats)  # serving
        ws = await connect(f"{url}/ws", max_size=None)
        try:
            for frame in (
                "not json",
                '{"op": "hello"}',
                json.dumps({"op": "subscribe", "symbols": [7]}),
                b"\xff not text",
            ):
                await ws.send(frame)
            await until(lambda: len([r for r in caplog.records if r.name.endswith("live_ui")]) >= 4)
            # the socket still serves the page after them
            await ws.send(json.dumps({"op": "subscribe", "symbols": ["SPY"]}))
            assert json.loads(await asyncio.wait_for(ws.recv(), 5))["type"] == "symbols"
            assert stats["page_refused"] == 4, stats
            # the next beat carries the count
            assert await until(
                lambda: bool(beats) and beats[-1]["page_socket"]["page_refused"] == 4
            ), beats[-1:]
            # and the header's line says so (left_out_line)
            assert beats[-1]["left_out"] == {
                "line": "4 page frames refused",
                "why": "counted since the program started; each is in the daemon's log with "
                "what arrived",
                "cls": "neg",
            }
        finally:  # a failure still closes the socket: cancelling over an open one can hang
            await ws.close()
            stop.set()
            await ui

    with caplog.at_level(logging.WARNING, logger="app.market_data.schwab.streaming.live_ui"):
        asyncio.run(go())
    warned = " | ".join(r.getMessage() for r in caplog.records if r.name.endswith("live_ui"))
    assert "'not json'" in warned and '\'{"op": "hello"}\'' in warned, warned
    assert "a subscribed symbol not a string, or blank: 7" in warned, warned
    assert "b'\\xff not text'" in warned, warned  # a binary frame, read as what it carries


def test_a_subscribes_panels_the_program_cannot_take_are_counted_and_the_rest_served(caplog):
    """A subscribe's malformed panels and parameters are each refused, counted and logged.

    Panels that are no object, a panel the program has not, and parameters that are no object:
    each counted (`page_refused`) and logged with what arrived. The page is still served its
    symbols, and a panel named with its parameters is served. INDUCED: the frames are a test's;
    no page of the program sends one.
    """

    async def go():
        stop = asyncio.Event()
        ui, url = _serving(stop)
        stats = await page_socket_stats()
        assert await until(lambda: "clients" in stats)  # serving
        ws = await connect(f"{url}/ws", max_size=None)
        try:
            seen: set = set()
            for panels in ("terrain", {"no_such_panel": {}, "terrain": 5, "expiries": {}}):
                ask = {"op": "subscribe", "symbols": ["SPY"], "ticker": "SPY", "panels": panels}
                await ws.send(json.dumps(ask))
                while (kind := json.loads(await asyncio.wait_for(ws.recv(), 5))["type"]) != (
                    "symbols"
                ):  # the page's rows and beats meanwhile
                    seen.add(kind)
            while "expiries" not in seen:  # the one panel it could take, served
                seen.add(json.loads(await asyncio.wait_for(ws.recv(), 5))["type"])
            return stats["page_refused"]
        finally:  # a failure still closes the socket: cancelling over an open one can hang
            await ws.close()
            stop.set()
            await ui

    with caplog.at_level(logging.WARNING, logger="app.market_data.schwab.streaming.live_ui"):
        refused = asyncio.run(go())
    warned = " | ".join(r.getMessage() for r in caplog.records if r.name.endswith("live_ui"))
    assert refused == 3
    assert "a subscribe's panels not an object: 'terrain'" in warned, warned
    assert "panel unknown, or its parameters not an object: 'no_such_panel' {}" in warned, warned
    assert "panel unknown, or its parameters not an object: 'terrain' 5" in warned, warned


def test_the_header_line_names_each_count_left_out_and_nothing_when_none():
    """The header shows what the program left out only when something was (operator 2026-11-20).

    Each count above 0 is named; with every count 0 there is no line (None), and the header
    shows nothing.
    """
    assert live_ui.left_out_line(0, 0, 0) is None
    applied, repriced = live_ui.left_out_line(3, 0, 1), live_ui.left_out_line(0, 2, 0)
    assert applied is not None and repriced is not None, "a count above 0 has its line"
    assert applied["line"] == "3 records not applied · 1 page frames refused"
    assert repriced["line"] == "2 reprices failed"


def test_a_page_selecting_a_ticker_queues_its_reprice_and_its_ticks_end_with_the_page():
    """A page's own subscribe -> the pricing queue, on the program's page socket.

    The page selects SPY: one reprice of SPY waits, and still one after a tick of SPY and after
    the page sends the same subscribe again. Once the page has closed, a tick of SPY queues
    nothing (the pricing thread held throughout, the queue read as it stands).
    """
    select = json.dumps({"op": "subscribe", "symbols": ["SPY"], "ticker": "SPY", "panels": {}})
    seen: list[dict] = []

    def waiting() -> dict:
        with server._chains_waiting_lock:
            return dict(server._chains_waiting)

    async def go():
        stop = asyncio.Event()
        ui, url = _serving(stop)
        stats = await page_socket_stats()
        assert await until(lambda: "clients" in stats)  # serving
        ws = await connect(f"{url}/ws", max_size=None)
        try:
            for _ in range(2):
                await ws.send(select)
                while json.loads(await asyncio.wait_for(ws.recv(), 5))["type"] != "symbols":
                    pass  # the frame that answers the subscribe: it has been taken
                server._on_stream_tick("SPY")
                seen.append(waiting())
        finally:  # a failure still closes the socket: cancelling over an open one can hang
            await ws.close()
        assert await until(lambda: "SPY" not in live_ui.selected(server.app.state))
        with server._chains_waiting_lock:
            server._chains_waiting.pop("SPY")
        server._on_stream_tick("SPY")
        seen.append(waiting())
        stop.set()
        await ui

    gate = threading.Event()
    server.chain_pricing.submit(gate.wait, 30)
    try:
        asyncio.run(go())
    finally:
        gate.set()
        server.chain_pricing.submit(lambda: None).result(timeout=30)
    job = {"SPY": (server.REPRICE, None, None, (None, None))}
    assert seen == [job, job, {}]


def test_a_page_picking_another_expiry_is_a_new_selection_and_its_pick_is_read():
    """A page's expiry pick -> the option rule's picks (live_ui.picked) and a new selection.

    The page shows SPY's matrix on one expiry, then on another, then on the same again: each new
    pick is told on (on_select, a reprice queued, after which the option rule runs again,
    capture.Daemon.page_selected) and read as the page's pick; the same pick again is not told
    on. A panel on no one expiry (null) picks none (operator, message 111).
    """
    first, second = "2026-11-20T21:00:00.000+00:00", "2026-12-18T21:00:00.000+00:00"
    seen: list[tuple[dict, set]] = []

    def ask(expiration: str | None) -> str:
        panels = {"confluence": {"expirationDate": expiration}, "chain": {"expirationDate": None}}
        return json.dumps(
            {"op": "subscribe", "symbols": ["SPY"], "ticker": "SPY", "panels": panels}
        )

    def waiting() -> dict:
        with server._chains_waiting_lock:
            return dict(server._chains_waiting)

    async def go():
        stop = asyncio.Event()
        ui, url = _serving(stop)
        stats = await page_socket_stats()
        assert await until(lambda: "clients" in stats)  # serving
        ws = await connect(f"{url}/ws", max_size=None)
        try:
            for expiration in (first, second, second, None):
                with server._chains_waiting_lock:
                    server._chains_waiting.pop("SPY", None)
                await ws.send(ask(expiration))
                while json.loads(await asyncio.wait_for(ws.recv(), 5))["type"] != "symbols":
                    pass  # the frame that answers the subscribe: it has been taken
                seen.append((waiting(), live_ui.picked(server.app.state)))
        finally:  # a failure still closes the socket: cancelling over an open one can hang
            await ws.close()
        stop.set()
        await ui

    gate = threading.Event()
    server.chain_pricing.submit(gate.wait, 30)
    try:
        asyncio.run(go())
    finally:
        gate.set()
        server.chain_pricing.submit(lambda: None).result(timeout=30)
    job = {"SPY": (server.REPRICE, None, None, (None, None))}
    assert seen == [
        (job, {("SPY", first)}),
        (job, {("SPY", second)}),
        ({}, {("SPY", second)}),
        (job, set()),
    ]


@pytest.mark.usefixtures("feed")
def test_a_silent_daemon_keeps_the_last_price():
    """The daemon's price push goes quiet between beats.

    The last price stays, and the feed is not live while the beat is missing. The row and the
    feed are read at the time asked (`now`): now, with a beat just taken, and once the last beat
    is past the live limit with no beat after it.
    """
    missing: list = []
    quiet: list = []

    async def body(bus, web):
        assert not web.server_state.connections  # the console reads the bus: no socket client
        bus.publish("quote.SPY", _spy_trade(SPY_LAST, time_et.now()))
        assert await until(
            lambda: live_price_rows.price_row("SPY", time_et.now())["LAST_PRICE"] == SPY_LAST
        )
        assert await until(lambda: lmp.daemon_status(time_et.now()) is not None)  # a beat taken
        now = time_et.now()
        for at in (now, now + lmp.FEED_HEARTBEAT_MAX_AGE_SEC + live_ui.HEARTBEAT_SEC):
            row = live_price_rows.price_row("SPY", at)
            if row["LAST_PRICE"] != SPY_LAST:
                missing.append(row)
            if not lmp.feed_live_for("SPY", "LEVELONE_EQUITIES", at):
                quiet.append(at)

    asyncio.run(_run(body))
    assert missing == []
    assert quiet
