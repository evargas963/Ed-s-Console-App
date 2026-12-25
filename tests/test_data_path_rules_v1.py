"""docs/DATA_FLOW.md §2, the data rules D1-D6, through the real code.

Each Schwab frame enters where Schwab hands it to the daemon (connection._publisher, the
schwab-py handler) and is read where the console reads it: the daemon's bus, as the console's
_bus_loop subscribes to it in the same program, the console's own intake, and the console's
routes. Real data: captured TSLA option quotes (tests/fixtures/real_options_stream_history_
samples.json), SPY equity books and the SPY 0DTE chain. Stand-ins are named where used.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import override

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

import app.options.order_flow.streaming as ofs
import live_market_plane as lmp
import live_price_rows
import server
import time_et
from app.market_data.schwab.streaming import capture, live_push
from app.market_data.schwab.streaming.live_ui import Asked
from app.options.order_flow import live_payload
from app.options.order_flow.state import bind_bus
from calc.liquidity_value_engine import bars_from_candles
from db import get_db
from feed import connection
from feed import schwab_client as sc
from feed.chain_sweep import (
    PRICE_HISTORY,
    ChainSweep,
    chain_messages,
    price_history_message,
)
from instrument_identity import INDEX_FUTURES
from push import bars as push_bars
from push import book as push_book
from push import levels as push_levels
from push import verdict as push_verdict
from push.asked import PanelAsk
from state import bar_store, price_level_store
from stream_spine import (
    LATEST,
    LOG,
    CaptureWriter,
    HealthRegistry,
    MessageBus,
    book_msg,
    verbatim_msg,
)
from tests.feed_live_helper import (
    ROUND_SEC,
    chart_item,
    daemon_bars,
    daemon_status,
    forget_bars,
    forget_listing,
    hold_schwab_daily,
    list_contract,
    mark_feed_down,
    newest_bars,
    on_the_bus,
    price_history,
    pushed,
    stream_daemon_bars,
)
from tests.schwab_rest_standin import (
    FUND_FIELDS,
    SERVER_ERROR_BODY,
    SPY_QUOTES,
    TOKEN,
    LocalSchwab,
)
from tests.shared_helpers import et_ts, until
from time_et import ET, ct_label

FX = Path(__file__).resolve().parent / "fixtures"
_OPT = json.loads((FX / "real_options_stream_history_samples.json").read_text(encoding="utf-8"))
_EVENTS = [e for e in _OPT["contracts"][0]["events"] if e["kind"] == "l1"]
_CONTRACT = _OPT["contracts"][0]["symbol"]
_CHAIN = json.loads((FX / "real_spy_0dte_chain.json").read_text(encoding="utf-8"))


# ── the real daemon, from Schwab's handler to a connected console ────────────────────────────


def _frame(service: str, items: list[dict], ts_ms: int) -> dict:
    """Return a Schwab streamer data block as schwab-py hands it to the handler.

    It holds service, Schwab's own frame timestamp, command, and the labeled items.
    """
    return {"service": service, "timestamp": ts_ms, "command": "SUBS", "content": items}


async def _console_reads(bus: MessageBus, sub, read_for: float) -> list[dict]:
    """Return every message the console takes from the daemon's bus within `read_for` s.

    They are read the way its _bus_loop reads (streaming._bus_loop: a LATEST subscription,
    Schwab's records only by live_push.is_forwarded, a chain record's parts in order):
    [{"topic": ..., "msg": ...}].
    """
    got: list[dict] = []
    try:
        end = time_et.elapsed() + read_for
        while time_et.elapsed() < end:
            try:
                topic, record = await asyncio.wait_for(sub.get(), timeout=end - time_et.elapsed())
            except TimeoutError:
                break
            if not live_push.is_forwarded(topic, record):
                continue
            got.extend(
                {"topic": topic, "msg": msg}
                for msg in (record if isinstance(record, list) else [record])
            )
        return got
    finally:
        bus.unsubscribe(sub)


async def _daemon_then_console(
    publish, *, read_for: float = 1.0, connected: bool = False
) -> list[dict]:
    """Run the daemon's real bus and the console; return every message the console takes.

    `publish(handler_for)` hands the bus Schwab frames through the daemon's own handler, with
    the console reading before (`connected`) or starting after; return every message the
    console takes within `read_for` s: [{"topic": ..., "msg": ...}].
    """
    bus, health = MessageBus(), HealthRegistry()

    def handler_for(service: str):  # each frame received when the first captured event was
        handler = connection._publisher(service, bus, health)
        return lambda frame: handler(frame, _EVENTS[0]["ts_recv"])

    if not connected:
        publish(handler_for)
    sub = bus.subscribe("", policy=LATEST)
    if connected:
        publish(handler_for)
    return await _console_reads(bus, sub, read_for)


def _methods(route: APIRoute) -> set[str]:
    """Return the HTTP methods a route answers: every route the app serves declares them."""
    assert route.methods is not None, route.path
    return route.methods


def _values(obj) -> list:
    """Return every (key, value) pair anywhere inside a received message.

    All but the times the daemon keeps for each field (`field_ts`), which are not Schwab's
    fields.
    """
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "field_ts":
                continue
            out.append((k, v))
            out.extend(_values(v))
    elif isinstance(obj, list):
        for v in obj:
            out.extend(_values(v))
    return out


def _holds(msg, key, value) -> bool:
    return any(k == key and v == value for k, v in _values(msg))


# ── D1. Newest by Schwab's time wins ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "connected", [True, False], ids=["console-connected", "console-reconnects"]
)
def test_d1_a_quote_that_arrives_late_never_replaces_a_newer_one(connected):
    """Two captured quotes of one contract, Schwab's QUOTE_TIME_MILLIS apart.

    The newer reaches the daemon first and the older arrives after it. What the console holds
    as current is the newer, whether it was connected or connects after: arrival order never
    decides.
    """
    older, newer = (e["content"] for e in _EVENTS[:2])
    assert older["QUOTE_TIME_MILLIS"] < newer.get(
        "QUOTE_TIME_MILLIS", older["QUOTE_TIME_MILLIS"] + 1
    )
    newer = {
        **newer,
        "QUOTE_TIME_MILLIS": newer.get("QUOTE_TIME_MILLIS", older["QUOTE_TIME_MILLIS"] + 1000),
    }
    shared = [k for k in newer if k in older and k != "key" and older[k] != newer[k]]
    assert shared, "the two captured quotes share a field with different values"

    def publish(handler_for):
        h = handler_for("LEVELONE_OPTIONS")
        h(_frame("LEVELONE_OPTIONS", [newer], newer["QUOTE_TIME_MILLIS"]))
        h(_frame("LEVELONE_OPTIONS", [older], older["QUOTE_TIME_MILLIS"]))  # late

    got = asyncio.run(_daemon_then_console(publish, connected=connected))
    current: dict = {}
    for m in got:
        if m["topic"] == f"optquote.{_CONTRACT}":
            for k in shared:
                for key, v in _values(m["msg"]):
                    if key == k:
                        current[k] = v
    assert current == {k: newer[k] for k in shared}, "the late, older quote replaced the newer one"


# ── D2. Everything Schwab sends is kept ─────────────────────────────────────────────────────


def test_d2_every_field_and_schwabs_own_timestamp_reach_the_console():
    """A CHART_EQUITY bar's every field and the frame's own timestamp reach the console as sent.

    Every field Schwab's Streamer API lists (docs/schwab/schwab_streamer_api.pdf §5.1
    CHART_EQUITY, fields 0-8: SEQUENCE, CHART_DAY included) and the frame's own timestamp: each
    reaches the console as sent. Stand-in: the bar's values are SPY's captured 1-minute bar;
    SEQUENCE and CHART_DAY are named stand-ins.
    """
    bars = json.loads((FX / "real_spy_1m_bars_2026_09_24_25.json").read_text(encoding="utf-8"))
    bar = bars["bars"][0]
    item = {
        "key": "SPY",
        "SEQUENCE": 1042,
        "OPEN_PRICE": bar["open"],
        "HIGH_PRICE": bar["high"],
        "LOW_PRICE": bar["low"],
        "CLOSE_PRICE": bar["close"],
        "VOLUME": bar["volume"],
        "CHART_TIME_MILLIS": bar["timestamp"],
        "CHART_DAY": 20356,
    }
    frame_ts = bar["timestamp"] + 59_000

    got = asyncio.run(
        _daemon_then_console(
            lambda handler_for: handler_for("CHART_EQUITY")(
                _frame("CHART_EQUITY", [item], frame_ts)
            )
        )
    )
    sent = [m["msg"] for m in got if m["topic"] == "bar1m.SPY"]
    assert sent, "the bar never reached the console"
    missing = [k for k, v in item.items() if not _holds(sent[-1], k, v)]
    assert not missing, f"fields Schwab sent that the console never got: {missing}"
    assert any(v == frame_ts for _k, v in _values(sent[-1])), "Schwab's frame timestamp was dropped"


# ── D3. The live path holds only the newest ─────────────────────────────────────────────────


def test_d3_a_burst_leaves_one_current_record_per_symbol_not_every_message():
    """50 contracts each quoted 200 times before the console reads.

    Captured quote fields, a newer QUOTE_TIME each time: the daemon holds and sends one current
    record per contract, never 10,000 old messages waiting in line.
    """
    base = _EVENTS[0]["content"]
    t0 = base["QUOTE_TIME_MILLIS"]
    keys = [f"TSLA  260831C{367500 + 2500 * i:08d}" for i in range(50)]  # stand-in strikes

    def publish(handler_for):
        h = handler_for("LEVELONE_OPTIONS")
        for n in range(200):
            h(
                _frame(
                    "LEVELONE_OPTIONS",
                    [{**base, "key": k, "QUOTE_TIME_MILLIS": t0 + n, "MARK": n} for k in keys],
                    t0 + n,
                )
            )

    got = asyncio.run(_daemon_then_console(publish, read_for=3.0, connected=True))
    quotes = [m for m in got if m["topic"].startswith("optquote.")]
    assert len(quotes) <= 2 * len(keys), f"{len(quotes)} quote messages for {len(keys)} symbols"
    last = {}
    for m in quotes:
        for k, v in _values(m["msg"]):
            if k == "MARK":
                last[m["topic"]] = v
    assert set(last.values()) == {199}, "a contract's current record is not its newest quote"


def test_d3_an_older_chain_never_waits_behind_a_newer_one():
    """Ten SPY chains fetched (the captured SPY 0DTE chain, ten fetch times) before reading.

    Before the console reads: only the newest chain is sent; an older one never queues ahead of
    it.
    """
    contracts = _CHAIN["chain"]
    fetched = [1790346600.0 + 10 * i for i in range(10)]
    got = asyncio.run(_chains_then_console(contracts, fetched))
    times = sorted({m["msg"]["ts_recv"] for m in got if m["topic"] == "chain.SPY"})
    assert times == [fetched[-1]], f"chains sent: {times}"


async def _chains_then_console(contracts, fetched) -> list[dict]:
    """Run a console reading the bus, then the daemon's chain sweep publishing `fetched` chains.

    The sweep publishes on the daemon's bus as it does (capture.run_chains: chain_messages,
    each part published) before the console reads.
    """
    bus = MessageBus()
    sub = bus.subscribe("", policy=LATEST)
    for ts in fetched:
        for topic, msg in chain_messages("SPY", contracts, ts, None, None, False):
            bus.publish(topic, msg)
    return await _console_reads(bus, sub, 3.0)


# ── D4. The database is the memory ──────────────────────────────────────────────────────────


def test_d4_the_one_writer_records_every_message_it_is_handed_with_every_field(tmp_path):
    """Every captured quote of the contract handed to the writer is written to history.

    No save rule set (the daemon's, Daemon.saves, keeps the traded contracts): each is written
    to the history database with every field Schwab sent.
    """
    db = tmp_path / "stream_capture.db"

    async def go():
        bus, health, stop = MessageBus(), HealthRegistry(), asyncio.Event()
        writer = CaptureWriter(db, batch_rows=1, batch_sec=0.01)
        task = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))
        for e in _EVENTS:  # each received at its recorded time
            h = connection._publisher("LEVELONE_OPTIONS", bus, health)
            h(
                _frame("LEVELONE_OPTIONS", [e["content"]], e["content"]["QUOTE_TIME_MILLIS"]),
                e["ts_recv"],
            )
        # written while the writer runs, before any stop
        await until(lambda: writer.status()["rows_written"] >= len(_EVENTS), 10)
        stop.set()
        await task

    asyncio.run(go())
    con = sqlite3.connect(db)
    rows = [json.loads(r[0]) for r in con.execute("SELECT content FROM stream_options_quotes_raw")]
    con.close()
    assert len(rows) == len(_EVENTS)
    for e, row in zip(_EVENTS, rows):
        assert all(_holds(row, k, v) for k, v in e["content"].items())


# ── D5. Live while the market is open; the close stands while it is closed ──────────────────

#: Wednesday 2026-09-30, 11:00 ET (RTH) and 22:00 ET (Closed), as epoch seconds
_RTH = 1790780400.0
_CLOSED = 1790820000.0


def _served_at(now: float, feed_live: bool) -> dict:
    """Return what the header row, the one spot and both tops of book serve at `now`.

    SPY's last trade and a captured option quote of the contract are in the daemon's memory,
    the feed live or not (the daemon's heartbeat holding both symbols, or none): what the
    header row, the console's one spot, the equity book's top and the option book's top serve.
    """
    then = now - 600
    lmp.record_from_level_one_equity(
        "SPY",
        {
            "LAST_PRICE": 767.39,
            "BID_PRICE": 767.38,
            "ASK_PRICE": 767.40,
            "TRADE_TIME_MILLIS": int(then * 1000),
            "QUOTE_TIME_MILLIS": int(then * 1000),
        },
        received_ts=then,
    )
    bus = MessageBus()
    bind_bus(bus.current)
    on_the_bus(bus, "LEVELONE_OPTIONS", {**_EVENTS[0]["content"], "key": _CONTRACT}, then)
    if feed_live:
        lmp.record_feed_heartbeat(
            daemon_status(
                now,
                schwab_socket_open=True,
                held_symbols={
                    "LEVELONE_EQUITIES": ["SPY"],
                    "NYSE_BOOK": ["SPY"],
                    "LEVELONE_OPTIONS": [_CONTRACT],
                },
            )
        )
    else:
        mark_feed_down()
    listed = list_contract(_CONTRACT)  # a TSLA option: its market is its chain's
    try:
        row = live_price_rows.price_row("SPY", now)
        return {
            "row": row,
            "spot": server.resolve_spot("SPY", now=now),
            "equity_book": push_book.order_flow_microstructure("SPY", "NYSE_BOOK", now),
            "option_book": live_payload.options_live_payload(_CONTRACT, now),
        }
    finally:
        lmp._by_ticker.pop("SPY", None)
        forget_listing(listed)
        mark_feed_down()


def test_d5_a_feed_down_in_an_open_session_keeps_the_last_price_and_the_book():
    """RTH, the feed down: the last price and both tops of book stand, marked not live."""
    s = _served_at(_RTH, feed_live=False)
    assert s["row"]["LAST_PRICE"] == 767.39 and s["row"]["BID_PRICE"] == 767.38
    assert s["row"]["feed_live"] is False
    assert s["row"]["outage"] == "Schwab's stock quotes feed down during REGULAR"
    assert s["spot"][0] == 767.39 and s["spot"][1] == server.SPOT_SOURCE_PLANE
    assert s["equity_book"]["top_of_book"]["BID_PRICE"] == 767.38
    assert s["equity_book"]["top_of_book"]["ASK_PRICE"] == 767.40
    assert s["equity_book"]["top_outage"] == "Schwab's stock quotes feed down during REGULAR"
    assert s["option_book"]["top_of_book"]["ASK_PRICE"] == _EVENTS[0]["content"]["ASK_PRICE"]
    assert s["option_book"]["top_outage"] == "Schwab's option quotes feed down during REGULAR"
    assert s["equity_book"]["top_feed_label"] == s["option_book"]["top_feed_label"] == "OFFLINE"
    assert s["equity_book"]["book_feed_label"] == "OFFLINE"


def test_d5_while_closed_a_feed_down_keeps_the_last_values_and_says_so():
    """22:00 ET, the feed down: the last price and both tops of book stand.

    The panels say the feed is down. A closed market is the same stop as any other.
    """
    s = _served_at(_CLOSED, feed_live=False)
    assert s["row"]["LAST_PRICE"] == 767.39
    assert s["row"]["outage"] == "Schwab's stock quotes feed down during CLOSED"
    assert s["spot"][0] == 767.39
    assert s["equity_book"]["top_of_book"]["BID_PRICE"] == 767.38
    assert s["equity_book"]["top_outage"] == "Schwab's stock quotes feed down during CLOSED"
    assert s["option_book"]["top_of_book"]["ASK_PRICE"] == _EVENTS[0]["content"]["ASK_PRICE"]
    assert s["option_book"]["top_outage"] == "Schwab's option quotes feed down during CLOSED"


def test_d5_a_live_feed_in_an_open_session_serves_the_newest_values():
    """RTH, the feed live: the newest price and tops of book Schwab sent are served."""
    s = _served_at(_RTH, feed_live=True)
    assert s["row"]["LAST_PRICE"] == 767.39 and s["row"]["outage"] is None
    assert s["spot"][0] == 767.39
    assert s["equity_book"]["top_of_book"]["BID_PRICE"] == 767.38
    assert s["equity_book"]["top_outage"] is None
    assert s["option_book"]["top_of_book"]["ASK_PRICE"] == _EVENTS[0]["content"]["ASK_PRICE"]
    assert s["equity_book"]["top_feed_label"] == s["option_book"]["top_feed_label"] == "LIVE"
    assert s["equity_book"]["book_feed_label"] == "LIVE"


def test_d5_while_closed_a_live_feed_keeps_the_last_values_marked_not_live_not_offline():
    """22:00 ET, the feed up and holding both symbols: the last price and both tops stand.

    The last price and both tops of book stand, each NOT LIVE, "outside Schwab's market hours"
    -- not OFFLINE, which is a feed outage.
    """
    s = _served_at(_CLOSED, feed_live=True)
    assert (s["row"]["LAST_PRICE"], s["row"]["feed_label"]) == (767.39, "NOT LIVE")
    assert s["row"]["outage"] == "outside Schwab's market hours"
    assert s["equity_book"]["top_of_book"]["BID_PRICE"] == 767.38
    assert s["option_book"]["top_of_book"]["ASK_PRICE"] == _EVENTS[0]["content"]["ASK_PRICE"]
    for book in (s["equity_book"], s["option_book"]):
        assert (book["top_feed_label"], book["top_outage"]) == (
            "NOT LIVE",
            "outside Schwab's market hours",
        )
    assert s["equity_book"]["book_feed_label"] == "NOT LIVE"


# ── D5 for the chains: the sweep by each ticker's option market, as Schwab's /markets sends it ──
# The real ChainSweep on its thread (work), its clock an input, against the local stand-in for
# Schwab's host (tests/schwab_rest_standin.py: SPY and TSLA, and Schwab's /markets answers
# captured 2026-10-07; an expiry that has passed by the clock's date is not asked for, so a
# ticker can deliver a chain with no contracts, and then its option market is not known).


class _Swept:
    """The sweep (the watchlist `watchlist`) at `clock["now"]`.

    Its passes (ChainSweep.step) run on the test's thread; `chains` is each ticker whose chain
    it delivered, in order, `delivered` the clock at each delivery.
    """

    def __init__(self, tmp_path, at: str, watchlist: list[str]):
        self.clock = {"now": et_ts(at)}
        self.chains: list[str] = []
        self.delivered: list[float] = []
        self.schwab = LocalSchwab()

        def publish(_topic, msg):
            if "contracts" in msg and msg["part"] == 0:
                self.chains.append(msg["ticker"])
                self.delivered.append(msg["ts_recv"])

        self.sweep = ChainSweep(
            tmp_path / "ed_console.db",
            watchlist,
            publish,
            clock=lambda: self.clock["now"],
            failures=CaptureWriter(tmp_path / "ed_console.db"),  # the daemon's one database
            streamed=lambda _symbol: None,
        )
        self.client = self.schwab.client(tmp_path)
        self.stop = threading.Event()

    def move(self, at: str) -> int:
        """Move the clock to `at` between passes.

        Return the number of requests Schwab's host received before the move.
        """
        before = len(self.schwab.requests)
        self.clock["now"] = et_ts(at)
        return before

    def until(self, n: int) -> list[str]:
        """Run passes until `n` chains are delivered or a pass asks for nothing (at most PASSES)."""
        for _ in range(PASSES):
            if len(self.chains) >= n or not self.sweep.step(lambda: self.client, self.stop):
                break
        return list(self.chains)

    def idle(self) -> float:
        """Run passes until one asks for nothing (at most PASSES); the monotonic time then."""
        for _ in range(PASSES):
            if not self.sweep.step(lambda: self.client, self.stop):
                break
        return time_et.elapsed()

    def chain_requests(self, since: int) -> int:
        """Return how many /chains requests Schwab's host received after its first `since`."""
        return sum(
            1 for path, *_ in self.schwab.requests[since:] if path == "/marketdata/v1/chains"
        )

    def close(self) -> None:
        self.schwab.close()


#: the most passes a test runs; one that asks forever stops here
PASSES = 50


@pytest.mark.parametrize(
    "at", ["2026-10-01 10:00", "2026-11-20 15:30"], ids=["rth", "its-expiry-day"]
)
def test_d5_while_its_option_market_is_open_a_ticker_is_fetched_without_end(tmp_path, at):
    swept = _Swept(tmp_path, at, ["SPY"])
    try:
        chains = swept.until(3)
    finally:
        swept.close()
    assert chains[:3] == ["SPY"] * 3, "fetched again and again while SPY's options (EQO) trade"


def test_d5_the_ticker_a_page_shows_is_asked_before_each_other_ticker(tmp_path):
    """Operator 2026-11-11: the ticker on the screen first, and the others may lag.

    SPY and TSLA while their options trade, one rotation each. No page: each in turn. A page
    selects TSLA: its chain is asked and delivered before SPY's and again after it, never twice
    in a row. The page switches to SPY: with two tickers it is every other chain already. Both
    on pages: each before the other, in turn.
    """
    swept = _Swept(tmp_path, "2026-10-01 10:00", ["SPY", "TSLA"])
    shown: list[str] = []
    swept.sweep.shown = lambda: list(shown)
    rounds = []
    try:
        for on_pages in ([], ["TSLA"], ["SPY"], ["SPY", "TSLA"]):
            shown[:] = on_pages
            before = len(swept.chains)
            assert swept.sweep.step(lambda: swept.client, swept.stop)
            rounds.append(swept.chains[before:])
    finally:
        swept.close()
    assert rounds == [
        ["SPY", "TSLA"],
        ["TSLA", "SPY", "TSLA"],
        ["SPY", "TSLA"],
        ["SPY", "TSLA", "SPY", "TSLA"],
    ]


def test_d5_at_a_start_the_shown_tickers_chain_is_asked_before_the_others_price_history(tmp_path):
    """Operator 2026-11-13: the wait for levels after a start "needs investigation and repair".

    A start with a page on TSLA: its price history and its chain are asked before anything of
    SPY's, so its levels do not wait for the other tickers' candles. Each ticker's price history
    is still asked once, before its own chain.
    """
    swept = _Swept(tmp_path, "2026-10-01 10:00", ["SPY", "TSLA"])
    swept.sweep.shown = lambda: ["TSLA"]
    try:
        assert swept.sweep.step(lambda: swept.client, swept.stop)
        asked = [
            (path.rsplit("/", 1)[-1], query["symbol"])
            for path, query, *_ in swept.schwab.requests
            if path.endswith(("/pricehistory", "/chains"))
        ]
    finally:
        swept.close()
    first_of_spy = next(i for i, (_kind, symbol) in enumerate(asked) if symbol == "SPY")
    before_spy = asked[:first_of_spy]
    assert {kind for kind, _symbol in before_spy} == {"pricehistory", "chains"}
    for symbol in ("SPY", "TSLA"):
        kinds = [kind for kind, s in asked if s == symbol]
        assert kinds.index("chains") == kinds.count("pricehistory") == len(PRICE_HISTORY)
    assert swept.chains[:2] == ["TSLA", "SPY"]


def test_d5_a_ticker_selected_while_the_price_history_is_asked_has_its_own_next(tmp_path):
    """The ticker on the screen first (AGENTS.md rule 7), inside the price history's round too.

    A start with no page: the first chain's turn asks every ticker's price history, SPY's then
    TSLA's by the watchlist's order. INDUCED: a page selects TSLA as that round begins (the
    pages' tickers are read before each ticker's history, as before each chain): TSLA's history
    is asked first, whole, then SPY's, each still once.
    """
    swept = _Swept(tmp_path, "2026-10-01 10:00", ["SPY", "TSLA"])
    reads: list[int] = []

    def shown() -> list[str]:
        reads.append(len(swept.schwab.requests))
        return [] if len(reads) == 1 else ["TSLA"]  # no page at the rotation's first read

    swept.sweep.shown = shown
    try:
        assert swept.sweep.step(lambda: swept.client, swept.stop)
        history = [
            query["symbol"]
            for path, query, *_ in swept.schwab.requests
            if path.endswith("/pricehistory")
        ]
    finally:
        swept.close()
    each = len(PRICE_HISTORY)
    # after the watchlist's, each index future's 1-minute series (ChainSweep.fetch_futures)
    assert history == ["TSLA"] * each + ["SPY"] * each + list(INDEX_FUTURES)


def test_d5_the_quotes_of_the_ticker_a_page_shows_are_asked_two_requests_together(tmp_path):
    """Operator 2026-11-12: "lets go up in step": the shown ticker's quotes, two requests at once.

    SPY on a page, its 442 contracts two quotes requests. INDUCED: Schwab's host answers a
    quotes request only once two are waiting together, and 503 to one left alone. Both are
    answered and SPY's chain is delivered with every quote: they were sent together.
    """
    swept = _Swept(tmp_path, "2026-10-01 10:00", ["SPY"])
    swept.sweep.shown = lambda: ["SPY"]
    swept.schwab.quotes_together = threading.Barrier(2)
    published: list = []
    publish = swept.sweep.publish
    swept.sweep.publish = lambda topic, msg: (published.append((topic, msg)), publish(topic, msg))
    try:
        chains = swept.until(1)
        asked = [r for r in swept.schwab.requests if r[0] == "/marketdata/v1/quotes"]
    finally:
        swept.close()
    # the contracts' quotes; the leveraged funds' one request a day is asked after them, apart
    quotes = [r for r in asked if r[1]["fields"] != FUND_FIELDS]
    assert [r[1]["fields"] for r in asked[len(quotes) :]] in ([], [FUND_FIELDS])
    assert chains == ["SPY"] and len(quotes) == 2
    (_p, _q, _s, first_answered, *_), (_p2, _q2, second_started, *_) = quotes
    assert second_started < first_answered, "the second was sent before the first was answered"
    quoted = [c for t, m in published if t == "chain.SPY" for c in m["contracts"]]
    assert len(quoted) == 442 and all(
        SPY_QUOTES[c.symbol]["quote"]["gamma"] == c.GAMMA for c in quoted
    )


def test_d5_a_tickers_expiries_are_asked_together_and_taken_in_expiry_order(tmp_path):
    """Operator 2026-11-30: a ticker's /chains requests, REQUESTS_AT_ONCE (two) at once.

    TSLA lists two expiries (its captured 2026-10-09 and one more, STAND-IN: answered with the
    captured contracts). INDUCED: Schwab's host answers a chain request only once two are waiting
    together, and 503 to one left alone. Both are answered, each was sent before either was
    answered, and the chain is delivered, not failed. The session never holds more than two
    (tests/test_instant_ui_blockers_a_v1.py).
    """
    swept = _Swept(tmp_path, "2026-10-01 10:00", ["TSLA"])
    swept.schwab.more_expiries = ["2026-10-16"]
    swept.schwab.chains_together = threading.Barrier(sc.REQUESTS_AT_ONCE)
    failed: list = []
    publish = swept.sweep.publish
    swept.sweep.publish = lambda topic, msg: (
        failed.append(msg["failed"]) if "failed" in msg else None,
        publish(topic, msg),
    )
    try:
        chains = swept.until(1)
        asked = [r for r in swept.schwab.requests if r[0] == "/marketdata/v1/chains"]
    finally:
        swept.close()
    assert set(chains) == {"TSLA"} and failed == []  # one delivery, its messages one per expiry
    assert sorted(q["fromDate"] for _p, q, *_ in asked) == ["2026-10-09", "2026-10-16"]
    assert max(started for _p, _q, started, *_ in asked) < min(a for _p, _q, _s, a, *_ in asked), (
        "every expiry was sent before any was answered"
    )


def test_d5_after_the_close_the_ticker_a_page_shows_is_asked_first_and_only_once(tmp_path):
    """After the option close each chain is asked once more (its close values).

    The one a page shows first, and it is not asked again before or after the other.
    """
    swept = _Swept(tmp_path, "2026-10-01 17:00", ["SPY", "TSLA"])
    swept.sweep.shown = lambda: ["TSLA"]
    try:
        chains = swept.until(5)
        asked = [q["symbol"] for q in swept.schwab.asked("/marketdata/v1/chains")]
    finally:
        swept.close()
    assert chains == ["TSLA", "SPY"]
    assert asked == sorted(asked, reverse=True), "TSLA's expiries, then SPY's, none again"


@pytest.mark.parametrize(
    "at",
    [
        "2026-10-01 17:00",
        "2026-11-27 14:00",
        "2026-10-03 12:00",
        "2026-11-26 12:00",
        "2026-10-01 02:00",
    ],
    ids=[
        "stock-after-hours",
        "after-an-early-close",
        "saturday",
        "thanksgiving",
        "a-weeknight",
    ],
)
def test_d5_outside_its_option_session_a_ticker_is_fetched_once_and_an_added_ticker_once(
    tmp_path, at
):
    """After the option close, with no valid session, each ticker's close values are fetched once.

    After the option markets' close, and with no valid session, each ticker's close values are
    fetched once, a ticker added to the watchlist then too, and then nothing: the close values
    stand, and none is made up.
    """
    swept = _Swept(tmp_path, at, ["SPY"])
    try:
        assert swept.until(1) == ["SPY"]
        swept.sweep.watchlist = ["SPY", "TSLA"]  # the daemon's list after an add
        assert swept.until(2) == ["SPY", "TSLA"]
        assert swept.until(3) == ["SPY", "TSLA"]
    finally:
        swept.close()


def test_d5_at_the_option_close_a_ticker_is_fetched_once_more_then_nothing_until_the_next_open(
    tmp_path,
):
    """Friday 2026-10-02: fetched without end until the last option market's close, then once.

    Fetched without end until the last option market's close (Schwab's IND, 16:15 ET), once
    more begun after it (the close values), nothing through the weekend, and again from the
    first option window Schwab sent for Monday. Counted by the chain requests Schwab's host
    received after each move of the clock, made with the sweep at rest (_Swept.move): CI
    2026-10-08 counted a 15:59 request that arrived after the clock moved as one asked after
    the close.
    """
    swept = _Swept(tmp_path, "2026-10-02 16:14", ["SPY"])
    try:
        swept.until(2)
        closed = swept.move("2026-10-02 16:15:30")
        swept.until(len(swept.chains) + 2)
        after_close = swept.chain_requests(closed)
        weekend = swept.move("2026-10-03 12:00")
        swept.until(len(swept.chains) + 1)
        swept.move("2026-10-05 09:29")
        swept.until(len(swept.chains) + 1)
        quiet = swept.chain_requests(weekend)
        opened, before_open = swept.move("2026-10-05 09:30"), len(swept.chains)
        swept.until(len(swept.chains) + 2)
        reopened = len(swept.chains) - before_open
        asked_at_open = swept.chain_requests(opened)
    finally:
        swept.close()
    assert after_close == 1, "one chain asked after the close: the close values"
    assert quiet == 0, "nothing asked through the weekend"
    assert reopened >= 2, "delivered again and again from Monday's option window"
    assert asked_at_open >= reopened, "its /chains answer asked by every chain delivered"


def test_d5_the_list_is_asked_with_every_chain_and_once_more_after_the_close(tmp_path):
    """Thursday 2026-10-01 into Friday: Schwab's /chains answer is asked with every chain.

    What the program reads of a /chains answer is the contract list, each contract's terms and
    its open interest. The list can change in the session, an exchange listing a series during
    it (docs/SOURCES.md sec-34-60365), so every chain while the options trade asks it again: at
    the window's first chains, six minutes on and five minutes before the close (operator
    2026-11-28: the chains are live). It is asked once more after the close, for the stored close
    values, and with every chain of the next day's window.
    """
    swept = _Swept(tmp_path, "2026-10-01 10:00", ["SPY"])
    try:
        swept.until(2)
        at_first = swept.chain_requests(0)
        later = swept.move("2026-10-01 10:06")
        swept.until(len(swept.chains) + 2)
        six_minutes_on = swept.chain_requests(later)
        late = swept.move("2026-10-01 15:55")
        swept.until(len(swept.chains) + 2)
        before_the_close = swept.chain_requests(late)
        closed = swept.move("2026-10-01 16:15:30")
        swept.until(len(swept.chains) + 2)
        after_the_close = swept.chain_requests(closed)
        next_day, delivered = swept.move("2026-10-02 09:30"), len(swept.chains)
        swept.until(len(swept.chains) + 2)
        at_the_next_window = swept.chain_requests(next_day)
        again = len(swept.chains) - delivered
    finally:
        swept.close()
    assert at_first >= 2, "asked by each of the window's first two chains"
    assert min(six_minutes_on, before_the_close) >= 2, "asked again by every chain in the window"
    assert after_the_close == 1, "asked once more for the close values"
    assert again == 2 and at_the_next_window >= again, "and by every chain at the next window"


def test_d5_a_close_fetch_that_fails_is_tried_again_at_once_until_it_lands(tmp_path):
    swept = _Swept(tmp_path, "2026-10-03 12:00", ["SPY"])
    swept.schwab.refuse_chain = {"SPY"}
    try:
        assert swept.until(1) == ["SPY"]
        swept.idle()  # and once it lands, nothing more
    finally:
        swept.close()
    assert [q["symbol"] for q in swept.schwab.asked("/marketdata/v1/chains")] == ["SPY", "SPY"]


def _asked_since(swept: _Swept, path: str, mark: float) -> list[dict]:
    """Return the queries of the requests to `path` Schwab's host received after `mark`.

    `mark` is monotonic.
    """
    return [q for p, q, started, *_ in swept.schwab.requests if p == path and started > mark]


def test_d5_the_price_history_once_a_day_and_the_chain_the_options_session(tmp_path):
    """Each price-history series is asked as its bars complete; chains follow the options session.

    Thursday 2026-10-01 at 17:00 ET (Schwab's /markets: stock options closed at 16:00, the
    post-market session open to 20:00): SPY's chain is asked once (its close values) and every
    price-history series once. At 20:00:30 the session has ended: the 5-, 15- and 30-minute
    series are asked once more, for the bars that ended it. On Friday's date, at 03:30, before
    any session, the 1-minute and daily series are asked once, and the chain waits for the first
    option window Schwab sent.
    """
    chains = "/marketdata/v1/chains"
    swept = _Swept(tmp_path, "2026-10-01 17:00", ["SPY"])
    try:
        after_hours = swept.idle()
        swept.clock["now"] = et_ts("2026-10-01 20:00:30")
        swept.idle()
        swept.clock["now"] = et_ts("2026-10-02 03:30")
        swept.idle()
        swept.clock["now"] = et_ts("2026-10-02 03:45")
        swept.idle()
    finally:
        swept.close()

    def history_at(when: str, of: tuple[str, ...] = ("SPY",)) -> list[str]:
        """Return the series of the price-history requests begun at the clock `when` for `of`.

        Each request's endDate is the sweep's clock when it began.
        """
        return [
            q["frequencyType"] + q["frequency"]
            for q in swept.schwab.asked("/marketdata/v1/pricehistory")
            if q["endDate"] == str(int(et_ts(when) * 1000)) and q["symbol"] in of
        ]

    assert (
        len([q for p, q, s, *_ in swept.schwab.requests if p == chains and s <= after_hours]) == 1
    ), "the chain once after the option close"
    assert history_at("2026-10-01 17:00") == [
        "minute1",
        "minute1",  # 1m60: 90 days of the regular session's bars
        "minute5",
        "minute15",
        "minute30",
        "daily1",
        "weekly1",
        "monthly1",
        "minute5",  # 5m365: a year of 5-minute bars with extended hours, for the open's study
        "minute5",  # 5m365r: the same year, the regular session's bars alone
    ], "every series at the start"
    assert history_at("2026-10-01 20:00:30") == ["minute5", "minute15", "minute30"], (
        "the bars that ended the session"
    )
    assert history_at("2026-10-02 03:30") == [
        "minute1",
        "minute1",
        "daily1",
        "weekly1",
        "monthly1",
        "minute5",
        "minute5",
    ], "once on the next ET date"
    assert history_at("2026-10-02 03:45") == [], "not again that day"
    # each index future's 1-minute series: once per ET date, whatever the watchlist holds
    assert [
        history_at(when, INDEX_FUTURES)
        for when in (
            "2026-10-01 17:00",
            "2026-10-01 20:00:30",
            "2026-10-02 03:30",
            "2026-10-02 03:45",
        )
    ] == [["minute1"] * 3, [], ["minute1"] * 3, []]
    assert _asked_since(swept, chains, after_hours) == [], "the chain waits for its window"


def test_d5_a_start_asks_every_tickers_price_history_before_any_chain(tmp_path):
    """The price-built levels need the price history; a rotation of the chains takes minutes.

    Thursday 2026-10-01 10:00 ET (RTH, both tickers' options open): the daemon's first pass asks
    SPY's and TSLA's price history (five series each) before its first chain request.
    """
    history = "/marketdata/v1/pricehistory"
    swept = _Swept(tmp_path, "2026-10-01 10:00", ["SPY", "TSLA"])
    try:
        swept.until(2)
    finally:
        swept.close()
    asked = [
        (p, q.get("symbol")) for p, q, *_ in swept.schwab.requests if p != "/marketdata/v1/markets"
    ]
    first_chain = next(i for i, (p, _) in enumerate(asked) if p != history)
    series = len(PRICE_HISTORY)
    assert asked[:first_chain] == [(history, "SPY")] * series + [(history, "TSLA")] * series


def _verdict_at(chain: float | None, ticker: str, now: float) -> push_verdict.LevelsVerdict:
    """Return the levels' verdict at `now` on a chain delivered at `chain`, its newest time then.

    STAND-IN: a chain whose newest value Schwab timed the instant it was delivered.
    """
    return push_verdict.terrain_staleness(chain, ticker, now=now, levels_ts_utc=chain)


def test_d5_the_chain_is_asked_until_the_last_option_close_and_its_close_values_then_stand(
    tmp_path,
):
    """SPY's options trade to 16:15 ET; Schwab's /markets sends EQO to 16:00, IND to 16:15.

    That is Schwab's answer of 2026-10-07. At 16:10 SPY's chain is delivered again and again,
    each chain asking its /chains answers; at 16:20 once more (its close values), then not.
    Levels from that chain stand at 17:00 (After-Hours), not stale; levels from 15:00 are stale
    at 16:10, while the options are open. The clock moves with the sweep at rest (_Swept.move):
    a request is counted by the clock it was made at, never by when it arrived (a 16:10 request
    that lands after the clock moves is not one at 16:20).
    """
    chains = "/marketdata/v1/chains"
    swept = _Swept(tmp_path, "2026-10-07 16:10", ["SPY"])
    try:
        open_chains = swept.until(3)  # delivered again and again at 16:10
        closed = swept.move("2026-10-07 16:20")
        swept.until(len(swept.chains) + 1)
        swept.idle()  # its close values, then not
    finally:
        swept.close()
    before_close = [q["fromDate"] for p, q, *_ in swept.schwab.requests[:closed] if p == chains]
    after_close = [q["fromDate"] for p, q, *_ in swept.schwab.requests[closed:] if p == chains]
    assert open_chains == ["SPY"] * 3 and all(before_close.count(e) >= 3 for e in before_close), (
        "delivered again and again while the last option market is open, every expiry asked by "
        "each chain"
    )
    assert sorted(after_close) == sorted(set(before_close)), (
        "each expiry once more after the 16:15 close"
    )

    # the daemon reports its rounds (ROUND_SEC), which a chain in the session is judged by
    lmp.record_feed_heartbeat(daemon_status(et_ts("2026-10-07 16:10"), chain_round_sec=ROUND_SEC))
    stands = _verdict_at(et_ts("2026-10-07 16:20"), "SPY", et_ts("2026-10-07 17:00"))
    assert (stands["levels_state"], stands["levels_stale_reason"]) == ("CLOSE", "")
    assert (
        _verdict_at(et_ts("2026-10-07 15:00"), "SPY", et_ts("2026-10-07 16:10"))["levels_state"]
        == "STALE"
    )


def test_d5_a_chain_in_flight_at_the_close_keeps_its_begin_time_and_the_close_chain_follows(
    tmp_path,
):
    """Schwab's /markets 2026-10-07: the last option market (IND) closes 16:15 ET.

    SPY's chain is begun at 16:10 and its request answered once the clock reads 16:20 (time
    passing during a request). It carries 16:10 to the console and to the chain history (the
    16:00 window), so it is not the close values; one more chain, begun at 16:20, follows (the
    close capture), then no more is asked. Both are stored, each at the time it began, and no
    history write fails.
    """
    chains = "/marketdata/v1/chains"
    schwab = LocalSchwab()
    delivered: list[float] = []

    def clock() -> float:
        return (
            et_ts("2026-10-07 16:20")
            if any(r[0] == chains for r in schwab.requests)
            else et_ts("2026-10-07 16:10")
        )

    def publish(_topic, msg):
        if "contracts" in msg and msg["part"] == 0:
            delivered.append(msg["ts_recv"])

    db = tmp_path / "ed_console.db"
    writer = CaptureWriter(db)  # the daemon's one database
    sweep = ChainSweep(
        db, ["SPY"], publish, clock=clock, failures=writer, streamed=lambda _symbol: None
    )
    client = schwab.client(tmp_path)
    stop = threading.Event()
    # the passes of the sweep's thread (ChainSweep.work), until one asks for nothing, and the
    # next: nothing more is asked
    for _ in range(PASSES):
        if not sweep.step(lambda: client, stop):
            break
    assert not sweep.step(lambda: client, stop)
    asked = [r[1]["fromDate"] for r in schwab.requests if r[0] == chains]
    with closing(sqlite3.connect(db)) as conn, conn:
        stored = sorted(
            {
                ts
                for (ts,) in conn.execute(
                    "SELECT ts_utc FROM complete_chain_captures WHERE ticker = 'SPY'"
                )
            }
        )
    assert delivered == [et_ts("2026-10-07 16:10"), et_ts("2026-10-07 16:20")], (
        "a chain carries the time it began"
    )
    assert asked and all(asked.count(e) == 2 for e in asked), (
        "each expiry: the chain in flight, then the close chain"
    )
    assert stored == [et_ts("2026-10-07 16:20")], (
        "the close chain stored at the time it began; the one begun before the close is not"
    )
    assert writer.status()["failures"] == 0, "a chain history write failed"


def test_d5_a_ticker_with_no_listed_option_is_asked_once_a_day_whether_it_has_one(tmp_path):
    """Operator 2026-10-08: a ticker with no listed option has its chain asked once per ET date.

    A watchlist ticker with no listed option has its chain asked once per ET date, only to
    learn whether options are listed; its price history as every ticker's. Monday 2026-10-12
    10:00 ET: the stand-in's TSLA expiries (2026-08-27, 2026-10-09) have both passed, so Schwab
    lists none: one expiration-chain request that day and no chain request, its price history
    once at that clock (five series); the next day, one more expiration-chain request.
    """
    exps, chains, history = (
        "/marketdata/v1/expirationchain",
        "/marketdata/v1/chains",
        "/marketdata/v1/pricehistory",
    )
    swept = _Swept(tmp_path, "2026-10-12 10:00", ["TSLA"])
    try:
        monday = swept.idle()
        swept.clock["now"] = et_ts("2026-10-13 10:00")
        swept.idle()
    finally:
        swept.close()
    asked = [
        (p, q.get("symbol"), s) for p, q, s, *_ in swept.schwab.requests if p in (exps, chains)
    ]
    assert [(p, sym) for p, sym, s in asked if s <= monday] == [(exps, "TSLA")]
    assert [(p, sym) for p, sym, s in asked if s > monday] == [(exps, "TSLA")]
    asked_history = [
        q["symbol"] for p, q, s, *_ in swept.schwab.requests if p == history and s <= monday
    ]
    # its own series, then each index future's one (ChainSweep.fetch_futures)
    assert asked_history == ["TSLA"] * len(PRICE_HISTORY) + list(INDEX_FUTURES)


def test_d5_while_closed_close_levels_stand_older_ones_are_stale_and_none_yet_is_not_live():
    """Levels are as of the chain they were computed from (computed_ts_utc).

    Ticker ZZCLOSED has no chain failure recorded. Levels never computed were never current, so
    they are not live, never stale.
    """
    sat, monday_early = et_ts("2026-10-03 12:00"), et_ts("2026-10-05 03:00")
    # the daemon's last status stands, its round of the watchlist reported (ROUND_SEC, 245 s)
    lmp.record_feed_heartbeat(daemon_status(et_ts("2026-10-02 16:14"), chain_round_sec=ROUND_SEC))
    for now in (sat, monday_early):
        st = _verdict_at(et_ts("2026-10-02 20:00") + 30, "ZZCLOSED", now)
        assert (st["levels_state"], st["levels_stale_reason"]) == ("CLOSE", ""), st
        # ZZCLOSED's options are stock options, whose own market closes at 16:00: its last values
        # while open are its close values (operator 2026-11-15) when current at the close, within
        # two rounds of it, as one fetched at 16:14 or 15:59 is; one from 15:30 was not
        st = _verdict_at(et_ts("2026-10-02 16:14"), "ZZCLOSED", now)
        assert st["levels_state"] == "CLOSE", st
        st = _verdict_at(et_ts("2026-10-02 15:59"), "ZZCLOSED", now)
        assert st["levels_state"] == "CLOSE", st
        st = _verdict_at(et_ts("2026-10-02 15:30"), "ZZCLOSED", now)
        assert st["levels_state"] == "STALE" and st["levels_stale_reason"] == (
            "this ticker's options are closed and its levels were not current at the close"
        ), st
        st = _verdict_at(None, "ZZCLOSED", now)
        assert st["levels_state"] == "NOT LIVE" and st["levels_age_text"] is None  # absent
        assert st["levels_state_text"] == "NOT LIVE"  # no time: the word alone in its mark
    # in session the daemon reports its rounds (ROUND_SEC), which a chain is judged by
    lmp.record_feed_heartbeat(daemon_status(et_ts("2026-10-01 11:00"), chain_round_sec=ROUND_SEC))
    st = _verdict_at(et_ts("2026-10-01 10:00"), "ZZCLOSED", et_ts("2026-10-01 11:00"))
    reason = st["levels_stale_reason"]
    assert (
        st["levels_state"] == "STALE"
        and reason is not None
        and "has not delivered this ticker" in reason
    ), "in session, an hour-old chain is a gap"


def test_d5_the_levels_spot_is_judged_at_the_time_they_are_served_for():
    """The levels served for Fri 2026-10-02 11:00 ET (RTH) with SPY's last trade in the price row.

    The daemon's price row: that trade is the spot with its trade time, the heartbeat live or
    not, and the levels' distances are from it. The price and its time are the row's alone (one
    producer, which the page draws); the levels serve no copy of them.
    """
    at = et_ts("2026-10-02 11:00")
    served = {}
    for live in (True, False):
        if live:
            lmp.record_feed_heartbeat(
                daemon_status(
                    at, schwab_socket_open=True, held_symbols={"LEVELONE_EQUITIES": ["SPY"]}
                )
            )
        lmp.record_from_level_one_equity(
            "SPY", {"LAST_PRICE": 767.39, "TRADE_TIME_MILLIS": int(at * 1000)}, received_ts=at
        )
        try:
            body = push_levels.levels_payload("SPY", "1", datetime.fromtimestamp(at, ET))
            row = live_price_rows.price_row("SPY", at)
        finally:
            lmp._by_ticker.pop("SPY", None)
            mark_feed_down()
        served[live] = (row["LAST_PRICE"], row["spot_source"], row["TRADE_TIME_MILLIS_text"])
        priced = [r for r in body["levels"] if r["key_level_price"] is not None]
        assert all(r["distance"] == r["key_level_price"] - 767.39 for r in priced), live
        assert not {"spot", "spot_text", "spot_time_ct", "spot_source"} & body.keys(), live
    assert (
        served[True] == served[False] == (767.39, server.SPOT_SOURCE_PLANE, "Fri 10/02 10:00 AM CT")
    )


#: Schwab's SPY and TSLA bars as the capture daemon recorded them, Thu 2026-10-01 and Fri 10-02
#: (sessions Schwab's /markets answers; tests/conftest.py)
_DAEMON_BARS = daemon_bars("real_daemon_bars_spy_tsla_2026_10_01_02.json")
_PAIR = ("SPY", "TSLA")


def _rth(rows: list[dict], tk: str, day: str) -> list[dict]:
    at = [(datetime.fromtimestamp(r["bar_start_ms"] / 1000, ET), r) for r in newest_bars(rows, tk)]
    return [r for d, r in at if d.date().isoformat() == day and 570 <= d.hour * 60 + d.minute < 960]


def test_d5_while_closed_the_price_levels_are_the_last_sessions():
    """While closed, the levels served are the last session's.

    Schwab's SPY and TSLA bars of Thu 2026-10-01 and Fri 10-02 as the capture daemon recorded
    them, streamed to the console, valued at Sat 10-03 12:00 ET (Closed): the levels served are
    Friday's session's, its VWAP, value area and opening range, never an empty day's
    (2026-10-04: every ticker showed "no RTH volume" all weekend).
    """
    closed = datetime(2026, 10, 3, 12, 0, tzinfo=ET)
    forget_bars(*_PAIR)
    try:
        stream_daemon_bars(_DAEMON_BARS)
        for tk in _PAIR:
            hold_schwab_daily(tk)
            server._publish_price_levels(tk, closed)
            body = push_levels.levels_payload(tk, "1", closed)
            served = {r["id"]: r["key_level_price"] for r in body["levels"]}
            assert {"VWAP", "TODAY_POC", "TODAY_VAH", "TODAY_VAL", "ORB_HIGH", "ORB_LOW"} <= set(
                served
            ), (tk, body["families_absent"])
            assert not {"vwap", "value_area", "opening_range"} & {
                f["family"] for f in body["families_absent"]
            }, tk
            assert body["snapshot_time_ct"] == ct_label(
                newest_bars(_DAEMON_BARS, tk)[-1]["bar_start_ms"] / 1000
            ), tk
            assert served["PDH"] == max(r["high"] for r in _rth(_DAEMON_BARS, tk, "2026-10-01")), tk
    finally:
        forget_bars(*_PAIR)


def test_d6_the_price_history_and_a_pushed_bar_build_levels_on_the_whole_history():
    """The price history and a pushed bar build levels on the whole history.

    The console's start: the daemon pushes each ticker's Schwab 1-minute price history and its
    streamed bars as they come (2026-10-04: 35 board tickers' levels were built from their one
    pushed bar, every prior-day level absent). The bar writer writes everything that arrived
    together before it builds a level, so the levels stand on the whole history, and a streamed
    minute stands over Schwab's history of it. Real data: SPY's and TSLA's /pricehistory 1-minute
    answers of 2026-10-07 09:57 UTC (10 days, through 05:59 ET), each pushed as the daemon builds
    its message (complete_chain_capture.price_history_message), and each ticker's newest streamed
    receipt of Fri 2026-10-02 as the daemon recorded it. The levels' producer
    (server._publish_price_levels) builds them in Wed 10-07's pre-market (09:00 ET), the day the
    history ends: its prior session is Tue 10-06. Built at the wall clock weeks later, Schwab's
    sessions after 10-06 say its candle is not the prior one.
    """
    newest = [newest_bars(_DAEMON_BARS, tk)[-1] for tk in _PAIR]
    history = {tk: price_history(tk, "1m") for tk in _PAIR}
    forget_bars(*_PAIR)
    while not ofs.streamed_bars.empty():
        ofs.streamed_bars.get_nowait()
    try:
        for tk, a in history.items():
            topic, msg = price_history_message(tk, "1m", a["body"], a["answered_utc"])
            ofs._ingest_pushed(topic, msg)  # the bus message, as the console receives it
            daily = price_history(tk, "1d")  # and its daily candles, the prior day's levels
            topic, msg = price_history_message(tk, "1d", daily["body"], daily["answered_utc"])
            ofs._ingest_pushed(topic, msg)
        for r in newest:
            pushed(
                f"bar1m.{r['key']}",
                verbatim_msg(
                    key=r["key"],
                    src=r["src"],
                    ts_recv=r["ts_recv"],
                    content=chart_item(r)["content"],
                    timestamp=r["timestamp"],
                ),
            )
        writer = threading.Thread(target=server._bar_writer, daemon=True)
        writer.start()
        server.stop_bar_writer(writer)
        assert not writer.is_alive()
        # the program's own writer, stopped twice: the second stop finds none and asks nothing
        server.start_bar_writer()
        started = server.SERVICES.bar_writer
        server.stop_bar_writer()
        server.stop_bar_writer()
        assert started is not None and not started.is_alive()
        assert server.SERVICES.bar_writer is None and server.streamed_bars.empty()
        for r in newest:
            tk = r["key"]
            candles = history[tk]["body"]["candles"]
            at = [(datetime.fromtimestamp(c["datetime"] / 1000, ET), c) for c in candles]
            monday = [
                c
                for d, c in at
                if d.date().isoformat() == "2026-10-06" and 570 <= d.hour * 60 + d.minute < 960
            ]
            at = datetime(2026, 10, 7, 9, 0, tzinfo=ET)  # 10-07's pre-market: its session
            server._publish_price_levels(tk, at)  # its one producer, at the history's own day
            snap = price_level_store.canonical_price_level_snapshot(tk, at)
            assert snap is not None, tk
            assert snap.as_of_ts_utc == candles[-1]["datetime"] / 1000, tk
            assert (snap.levels["PDL"].price, snap.levels["PDH"].price) == (
                min(c["low"] for c in monday),
                max(c["high"] for c in monday),
            ), tk
            held = {b.bar_start_ts: b for b in bar_store.bars_1m(tk, bar_store.BARS_KEPT)}
            assert len(held) == len(candles), tk
            minute = held[r["bar_start_ms"] / 1000]
            assert (
                r["open"],
                r["high"],
                r["low"],
                r["close"],
                r["volume"],
            ) == (
                minute.OPEN_PRICE,
                minute.HIGH_PRICE,
                minute.LOW_PRICE,
                minute.CLOSE_PRICE,
                minute.VOLUME,
            ), (tk, "the streamed minute stands")
    finally:
        forget_bars(*_PAIR)


#: price_bars_1m as production holds it: the console's old bar store, which its quote accumulator
#: and price-history re-seeds wrote before 2026-09-26 (no code writes or reads it now)
_OLD_STORE_DDL = (
    "CREATE TABLE IF NOT EXISTS price_bars_1m (ticker TEXT NOT NULL, "
    "bar_start_ts_utc REAL NOT NULL, "
    "bar_end_ts_utc REAL NOT NULL, open REAL, high REAL, low REAL, close REAL NOT NULL, "
    "volume REAL, "
    "source TEXT NOT NULL DEFAULT 'schwab_1m_accumulator_sqlite', "
    "PRIMARY KEY (ticker, bar_start_ts_utc))"
)


def test_d6_only_schwabs_recorded_bars_reach_the_chart_and_the_levels_never_the_old_store():
    """Only Schwab's recorded bars reach the chart and the levels, never the old store.

    2026-10-04 audit: the console's old bar store holds bars our quote accumulator built (one
    sampled price a minute, no volume) and history re-seeds, and the console loaded them at its
    start. Real data from production for SPY and TSLA on 2026-09-24: the old store's rows (its
    built rows included) beside the daemon's record of Schwab's bars, streamed to the console. With
    both present, every bar the chart and the levels read is Schwab's; a minute only the old store
    holds is absent (no code reads the old store).
    """
    fx = json.loads(
        (FX / "real_console_store_vs_daemon_spy_tsla_2026_09_24.json").read_text(encoding="utf-8")
    )
    store, daemon = fx["console_store"], fx["daemon"]
    CaptureWriter(server.get_db().db_path)  # the database as the Recorder makes it at its start
    con = sqlite3.connect(server.get_db().db_path)
    try:
        con.execute(_OLD_STORE_DDL)
        con.executemany(
            "INSERT OR REPLACE INTO price_bars_1m VALUES (?,?,?,?,?,?,?,?,?)",
            [
                (
                    r["ticker"],
                    r["bar_start_ts_utc"],
                    r["bar_end_ts_utc"],
                    r["open"],
                    r["high"],
                    r["low"],
                    r["close"],
                    r["volume"],
                    r["source"],
                )
                for r in store
            ],
        )
        con.commit()
    finally:
        con.close()
    forget_bars(*_PAIR)
    try:
        stream_daemon_bars(daemon)
        for tk in _PAIR:
            recorded = {
                r["bar_start_ms"] / 1000: (r["open"], r["high"], r["low"], r["close"], r["volume"])
                for r in newest_bars(daemon, tk)
            }
            old = {
                r["bar_start_ts_utc"]: (r["open"], r["high"], r["low"], r["close"], r["volume"])
                for r in store
                if r["ticker"] == tk
            }
            differs = [t for t in old if t in recorded and old[t] != recorded[t]]
            old_only = [t for t in old if t not in recorded]
            assert differs and old_only, (
                tk,
                "the captured day must hold built rows and old-store-only minutes",
            )
            served = {
                b["t"]: (
                    b["OPEN_PRICE"],
                    b["HIGH_PRICE"],
                    b["LOW_PRICE"],
                    b["CLOSE_PRICE"],
                    b["VOLUME"],
                )
                for b in _chart_bars(tk)
                if b["t"] in recorded or b["t"] in old
            }
            levels_input = {
                b["timestamp"] / 1000: (b["open"], b["high"], b["low"], b["close"], b["volume"])
                for b in bars_from_candles(bar_store.bars_1m(tk, bar_store.BARS_KEPT))
                if b["timestamp"] / 1000 in recorded or b["timestamp"] / 1000 in old
            }
            assert served == recorded == levels_input, tk
            assert not set(old_only) & set(served), tk
    finally:
        forget_bars(*_PAIR)
        con = sqlite3.connect(server.get_db().db_path)
        con.execute("DROP TABLE IF EXISTS price_bars_1m")
        con.commit()
        con.close()


def _chart_bars(tk: str) -> list[dict]:
    """Return the bars the chart reads: the `bars` panel's 1-minute bars."""
    return push_bars.bars(tk, time_et.now(), {"tf": "1", "limit": 12000})["bars"]


# ── D6. No live screen reads the database ───────────────────────────────────────────────────

#: the databases SQLite opens while a test watches (each list in it, newest last), told by
#: Python's own audit event for sqlite3.connect: nothing of SQLite's or the app's is replaced
_watching: list[list[str]] = []


def _record_connect(event: str, args: tuple) -> None:
    if event == "sqlite3.connect":
        for opened in _watching[-1:]:  # one look: none once the watch has ended
            opened.append(str(args[0]))


sys.addaudithook(_record_connect)


def test_d6_no_live_route_opens_a_database():
    """No live GET route and no panel of the console opens a database.

    Every live GET route and every panel the page's socket sends (server.PAGE_PANELS), with both
    databases present and holding SPY's data (the stream database written by the real writer: a
    captured SPY book and the captured option quote; the console database), each database SQLite
    opens recorded: none opens one. The routes are read from the app itself.
    """
    books = json.loads((FX / "real_spy_nyse_nasdaq_books.json").read_text(encoding="utf-8"))[
        "books"
    ]
    writer = CaptureWriter()  # the canonical stream database
    for service, b in books.items():
        writer._write_alone(
            (
                "book.SPY",
                book_msg(
                    key="SPY",
                    service=service,
                    content=b["content"],
                    src="schwab_book",
                    ts_recv=time_et.now(),
                ),
            )
        )
    writer._write_alone(
        (
            f"optquote.{_CONTRACT}",
            verbatim_msg(
                key=_CONTRACT,
                content=_EVENTS[0]["content"],
                src="schwab_options_l1",
                ts_recv=time_et.now(),
            ),
        )
    )
    get_db()  # the console database
    client = TestClient(server.app, base_url="http://127.0.0.1", raise_server_exceptions=False)
    routes = [
        r.path
        for r in server.app.routes
        if isinstance(r, APIRoute)
        and "GET" in _methods(r)
        and r.path.startswith("/api/")
        and "{" not in r.path
    ]
    assert routes
    # what the page sends: every route must run, not answer "invalid request"
    params = {
        "ticker": "SPY",
        "contract": _CONTRACT,
        "venue": "NYSE_BOOK",
        "tf": "5",
        "minutes": "60",
    }
    seen: list = []  # the watch sees a database opened
    _watching.append(seen)
    try:
        sqlite3.connect(":memory:").close()
    finally:
        _watching.remove(seen)
    assert seen == [":memory:"]
    readers, refused = [], []
    for path in routes:
        opened: list = []
        _watching.append(opened)
        try:
            status = client.get(path, params=params).status_code
        finally:
            _watching.remove(opened)
        if status == 422:
            refused.append(path)
        if opened:
            readers.append(path)
    asked: PanelAsk = {
        "contract": params["contract"],
        "venue": params["venue"],
        "tf": params["tf"],
        "minutes": 60,
        "limit": 1500,
        "scope": "auto",
        "shift": 0,
        "centre": None,
        "cols": None,
        "expirationDate": None,
    }
    for kind, panel in server.PAGE_PANELS.items():
        opened = []
        _watching.append(opened)
        try:
            panel(Asked("SPY", time_et.now(), asked))
        finally:
            _watching.remove(opened)
        if opened:
            readers.append(kind)
    assert not refused, f"routes the test did not run (invalid request): {refused}"
    assert not readers, f"live routes and panels that read the database: {readers}"


def test_every_schwab_error_is_logged_as_sent_without_tokens(tmp_path, caplog):
    """Every request reaches the log once; an error answer with its body and headers.

    Each line has its endpoint, symbol, status and the times it was sent and answered; an error
    answer with its body and headers. Through the client the daemon builds. Stand-ins: a local
    server answering as Schwab does (the error body's shape is Schwab's documented {"errors":
    [...]}), and a token file.
    """

    class Schwab(BaseHTTPRequestHandler):
        def do_GET(self):
            body = (
                b'{"access_token": "never-logged"}'
                if "oauth" in self.path
                else b'{"errors": [{"id": "x1", "status": "403", "title": "Forbidden"}]}'
            )
            self.send_response(403)
            self.send_header("Schwab-Client-CorrelId", "corr-123")
            self.send_header("Set-Cookie", "session=never-logged")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Schwab)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    tok = tmp_path / "schwab_token.json"
    tok.write_text(
        json.dumps(
            {
                "creation_timestamp": int(time_et.now()),
                "token": {
                    "access_token": "secret-access",
                    "refresh_token": "secret-refresh",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "expires_at": int(time_et.now()) + 3600,
                },
            }
        )
    )
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        client = sc.client_from_token_file_atomic(str(tok), "k", "s")
        with caplog.at_level("WARNING", logger="feed.schwab_client"):
            for _ in range(3):
                client.feed_session.get(f"{base}/marketdata/v1/chains?symbol=SPY")
            client.feed_session.get(f"{base}/trader/v1/accounts/HASH123/orders")
            client.feed_session.get(f"{base}/v1/oauth/token")
        client.feed_session.close()
    finally:
        srv.shutdown()
        srv.server_close()  # shutdown ends serving; this closes the listening socket
    lines = [r.getMessage() for r in caplog.records]
    asked = "REQUEST GET /marketdata/v1/chains SPY -> 403 (sent "
    chain = [m for m in lines if m.startswith(asked)]
    assert len(chain) == 3, "each request once"
    assert " CT, answered " in chain[0] and '"title": "Forbidden"' in chain[0]
    assert "corr-123" in chain[0]
    assert any("/trader/v1/accounts/(account)/orders" in m for m in lines)
    assert any("/v1/oauth/token -> 403" in m and "not logged" in m for m in lines)
    text = "\n".join(lines)
    for secret in ("secret-access", "secret-refresh", "never-logged", "HASH123", "Bearer"):
        assert secret not in text


# ── The daemon's one Schwab client, against the local stand-in for Schwab's host ─────────────
# (tests/schwab_rest_standin.py: its real data and stand-ins are named there). A result that rests
# on the stand-in token answer (REFRESHED) is an induced test condition, not observed Schwab
# behavior.


def _posts(schwab: LocalSchwab) -> list[float]:
    """When each token request reached the stand-in."""
    return [r[2] for r in schwab.requests if r[0] == TOKEN]


def _gets(schwab: LocalSchwab) -> list:
    """Each data request, as recorded."""
    return [r for r in schwab.requests if r[0] != TOKEN]


def test_twenty_requests_at_a_refresh_send_one_refresh_and_all_carry_the_new_token(
    tmp_path, caplog
):
    """The token inside its refresh window and 20 requests at once: one refresh goes out.

    The token has 100 s left; the client refreshes inside 300 s. One refresh reaches the token
    endpoint, and each request is answered once, carrying the token it returned; one reaches the
    stand-in again only as rule 3's logged resend, its connection ended before any answer was read
    (httpcore 1.0.9's pool can close one as another thread starts on it). INDUCED: the token answer.
    """
    schwab = LocalSchwab()
    caplog.set_level("WARNING", logger="feed.schwab_client")
    try:
        client = schwab.client(tmp_path, 100)
        symbols = sorted(SPY_QUOTES)[:5]
        with ThreadPoolExecutor(max_workers=20) as pool:
            codes = list(pool.map(lambda _: client.get_quotes(symbols).status_code, range(20)))
    finally:
        schwab.close()
    assert codes == [200] * 20
    assert len(_posts(schwab)) == 1, f"{len(_posts(schwab))} refreshes for one renewal"
    head, tail = "REQUEST GET /marketdata/v1/quotes: no answer (", "; sent once more"
    resent = [m for m in caplog.messages if m.startswith(head) and m.endswith(tail)]
    assert len(_gets(schwab)) == 20 + len(resent), f"{len(_gets(schwab))} for 20: {resent}"
    assert {r[5] for r in _gets(schwab)} == {"Bearer new-access"}


@pytest.mark.parametrize("how", ["close", "reset"])
def test_a_get_whose_connection_ends_before_any_answer_is_sent_once_more(tmp_path, caplog, how):
    """A quotes request whose connection ends with no answer is sent once more (operator 11-24).

    A GET may be repeated when its connection fails before the answer is read (RFC 9110
    §9.2.2): the second answers it, and the first is logged. Two ended in a row raise: one more,
    never a loop. INDUCED: the stand-in ends the connection (closed, or reset, as Schwab's end
    reset two on 2026-11-18 and 2026-11-20); the client is the daemon's own.
    """
    schwab = LocalSchwab()
    try:
        client = schwab.client(tmp_path)
        symbols = sorted(SPY_QUOTES)[:5]
        schwab.drop_next = [how]
        with caplog.at_level("WARNING", logger="feed.schwab_client"):
            answered = client.get_quotes(symbols)
        assert answered.status_code == 200 and set(answered.json()) >= set(symbols)
        quotes = [r for r in _gets(schwab) if r[0].endswith("/quotes")]
        assert [r[3] is None for r in quotes] == [True, False]
        tried = [m for m in (r.getMessage() for r in caplog.records) if "no answer" in m]
        assert len(tried) == 1 and tried[0].startswith("REQUEST GET /marketdata/v1/quotes: ")
        assert tried[0].endswith("; sent once more")
        schwab.drop_next = [how, how]
        with pytest.raises(sc.NO_ANSWER):
            client.get_quotes(symbols)
        assert len([r for r in _gets(schwab) if r[0].endswith("/quotes")]) == 4
    finally:
        schwab.close()


def test_after_a_server_error_an_endpoint_waits_and_its_first_good_answer_ends_the_wait(
    tmp_path, caplog
):
    """After Schwab answers 500, that endpoint's next request waits (operator 11-24, REST-500).

    The wait is 1 s, doubled for each server error in a row up to 30 s, each between half of it
    and all of it (Google Cloud's retry strategy; Amazon's Builders' Library), counted from
    Schwab's answer, for that endpoint alone: the expiration chain asked meanwhile goes at once;
    the first good answer ends it. INDUCED: the stand-in answers /quotes 500 with Schwab's body
    of 2026-11-23 (SERVER_ERROR_BODY); the client is the daemon's own.
    """
    schwab = LocalSchwab()
    try:
        client = schwab.client(tmp_path)
        symbols = sorted(SPY_QUOTES)[:5]
        schwab.quotes_status, schwab.quotes_error = 500, SERVER_ERROR_BODY
        with caplog.at_level("INFO", logger="feed.schwab_client"):
            assert [client.get_quotes(symbols).status_code for _ in range(2)] == [500, 500]
            assert client.get_option_expiration_chain("SPY").status_code == 200
            schwab.quotes_status = 200
            assert [client.get_quotes(symbols).status_code for _ in range(2)] == [200, 200]
    finally:
        schwab.close()
    asked = _gets(schwab)
    quotes = [r for r in asked if r[0].endswith("/quotes")]
    waited = [later[2] - earlier[3] for earlier, later in zip(quotes, quotes[1:], strict=False)]
    assert 0.5 <= waited[0] < 1.3, "after the first server error: between 0.5 and 1 s"
    assert 1.0 <= waited[1] < 2.3, "after the second: between 1 and 2 s, from its answer"
    # at once: shorter than any hold a wait could put on it (after two errors in a row, at least
    # half of 2 s), by cause, not by a stopwatch bound a loaded machine can miss
    held = sc.SERVER_ERROR_FIRST_WAIT_SEC
    assert waited[2] < held, "after a good answer: no wait"
    expiries = next(r for r in asked if r[0].endswith("/expirationchain"))
    assert expiries[2] - quotes[1][3] < held, "another endpoint: no wait"
    told = [r.getMessage() for r in caplog.records if r.name == "feed.schwab_client"]
    waits = [m for m in told if "a server error" in m]
    assert [m.split(";")[0] for m in waits] == [
        "REQUEST GET /marketdata/v1/quotes: a server error (500), 1 in a row",
        "REQUEST GET /marketdata/v1/quotes: a server error (500), 2 in a row",
    ]
    assert (
        "REQUEST GET /marketdata/v1/quotes: answered 200 after 2 server errors in a row; back to "
        "its pace"
    ) in told


def test_after_requests_with_no_answer_an_endpoint_waits_as_after_a_server_error(tmp_path, caplog):
    """A request that gets no answer holds its endpoint's next one, on the same doubling wait.

    From 2026-12-16 to 12-22 every request failed to connect and the next left at once, for
    days. INDUCED: the stand-in ends the connections of two quotes requests, each sent once
    more, with no answer; the third is answered and puts the endpoint back to its pace.
    """
    schwab = LocalSchwab()
    symbols = sorted(SPY_QUOTES)[:5]
    try:
        client = schwab.client(tmp_path)
        schwab.drop_next = ["close"] * 4
        with caplog.at_level("INFO", logger="feed.schwab_client"):
            for _ in range(2):
                with pytest.raises(sc.NO_ANSWER):
                    client.get_quotes(symbols)
            assert [client.get_quotes(symbols).status_code for _ in range(2)] == [200, 200]
    finally:
        schwab.close()
    left = [r[2] for r in _gets(schwab) if r[0].endswith("/quotes")]
    assert len(left) == 6
    # a wait counts from when the request sent once more left, which the stand-in sees only as it
    # arrives, later on a loaded machine; the first send arrived before that one left
    assert left[2] - left[0] >= 0.5, "after the first with no answer: between 0.5 and 1 s"
    assert left[4] - left[2] >= 1.0, "after the second: between 1 and 2 s"
    assert left[5] - left[4] < sc.SERVER_ERROR_FIRST_WAIT_SEC, "after a good answer: no wait"
    told = [r.getMessage() for r in caplog.records if r.name == "feed.schwab_client"]
    assert (
        "REQUEST GET /marketdata/v1/quotes: answered 200 after 2 failures in a row; back to its "
        "pace"
    ) in told


def test_with_no_network_the_token_request_waits_and_is_counted_once(tmp_path, caplog):
    """With a refresh due and nothing to connect to, the token request is the one that waits.

    It is made inside the quotes request, which fails with it and was never sent: the token
    endpoint counts each failure once, the quotes endpoint none. INDUCED: the stand-in has
    stopped listening; the token held is inside its refresh margin.
    """
    schwab = LocalSchwab()
    try:
        client = schwab.client(tmp_path, 100)
        schwab.server.shutdown()
        schwab.server.server_close()
        with caplog.at_level("INFO", logger="feed.schwab_client"):
            for _ in range(2):
                with pytest.raises(sc.UNANSWERED):
                    client.get_quotes(sorted(SPY_QUOTES)[:5])
    finally:
        schwab.close()
    told = [r.getMessage() for r in caplog.records if "in a row" in r.getMessage()]
    assert [(m.split(" (")[0], m.split("), ")[1].split(";")[0]) for m in told] == [
        ("REQUEST POST /v1/oauth/token: not answered", "1 in a row"),
        ("REQUEST POST /v1/oauth/token: not answered", "2 in a row"),
    ]


def test_a_request_asked_once_its_endpoints_wait_has_passed_is_sent_and_ends_the_count(
    tmp_path, caplog
):
    """The wait after a server error counts from Schwab's answer, so it can be over already.

    After one server error the wait is at most 1 s; a request asked once that has passed finds
    nothing left to wait, is sent, and its good answer puts the endpoint back to its pace.
    INDUCED: the stand-in answers /quotes 500 with Schwab's body of 2026-11-23, then 200; the
    extra 0.1 s covers a clock tick (Windows can end a timed wait a tick early).
    """
    schwab = LocalSchwab()
    try:
        client = schwab.client(tmp_path)
        symbols = sorted(SPY_QUOTES)[:5]
        schwab.quotes_status, schwab.quotes_error = 500, SERVER_ERROR_BODY
        with caplog.at_level("INFO", logger="feed.schwab_client"):
            assert client.get_quotes(symbols).status_code == 500
            threading.Event().wait(sc.SERVER_ERROR_FIRST_WAIT_SEC + 0.1)
            schwab.quotes_status = 200
            assert client.get_quotes(symbols).status_code == 200
    finally:
        schwab.close()
    assert len([r for r in _gets(schwab) if r[0].endswith("/quotes")]) == 2
    told = [r.getMessage() for r in caplog.records if r.name == "feed.schwab_client"]
    assert (
        "REQUEST GET /marketdata/v1/quotes: answered 200 after 1 server errors in a row; back to "
        "its pace"
    ) in told


def test_a_request_waiting_on_server_errors_leaves_at_the_endpoints_first_good_answer(tmp_path):
    """The first answer other than a server error ends a wait already begun (AGENTS.md rule 3).

    INDUCED: a quotes request (its first symbol held by the stand-in, quotes_hold) leaves before
    Schwab answers the next two 500 with its body of 2026-11-23; a request asked then waits at
    least 1 s. The held request is let go by a quotes request of another client and answered
    200, 0.2 s into that wait: the waiting request leaves at that answer, never at its wait's end.
    """
    schwab = LocalSchwab()
    symbols = sorted(SPY_QUOTES)[:5]
    schwab.quotes_hold = (symbols[0], 2)  # let go once a second quotes request has come
    client, other = schwab.client(tmp_path), schwab.client(tmp_path)
    answered: dict[str, int] = {}

    def get(name: str, asked: list[str]) -> None:
        answered[name] = client.get_quotes(asked).status_code

    held = threading.Thread(target=get, args=("held", symbols), daemon=True)
    waiting = threading.Thread(target=get, args=("waiting", symbols[1:3]), daemon=True)
    try:
        held.start()
        asyncio.run(until(lambda: schwab._quotes_seen == 1, 10))  # it waits in the hold
        schwab.quotes_status, schwab.quotes_error = 500, SERVER_ERROR_BODY
        assert [client.get_quotes(symbols[1:]).status_code for _ in range(2)] == [500, 500]
        schwab.quotes_status = 200
        waiting.start()
        threading.Event().wait(0.2)  # into its wait of at least 1 s
        assert other.get_quotes(symbols[3:]).status_code == 200  # lets the held one go
        held.join(5)
        waiting.join(5)
    finally:
        schwab.close()
    assert answered == {"held": 200, "waiting": 200}
    quotes = [r for r in _gets(schwab) if r[0].endswith("/quotes")]
    first = next(r for r in quotes if r[1]["symbols"].startswith(symbols[0] + ","))
    last = next(r for r in quotes if r[1]["symbols"] == ",".join(symbols[1:3]))
    # left at the held one's answer: sooner than any wait two errors in a row could put on it
    assert last[2] - first[3] < sc.SERVER_ERROR_FIRST_WAIT_SEC / 2, (first, last)


def test_the_daemons_stop_ends_a_wait_after_a_server_error(tmp_path):
    """The stop never waits on Schwab's server errors (launch.py waits STOP_WAIT_SEC).

    The daemon's stop ends its one client's waits (capture.OneSchwabClient.end_waits): a
    request waiting on two server errors in a row (at least 1 s) goes at once and is answered.
    INDUCED: the stand-in answers /quotes 500 with Schwab's body of 2026-11-23; the stop comes
    0.1 s into the wait.
    """
    schwab = LocalSchwab()
    schwab.quotes_status, schwab.quotes_error = 500, SERVER_ERROR_BODY
    schwab_client = capture.OneSchwabClient(
        lambda: sc.SchwabClientState(ok=True, message="", client=schwab.client(tmp_path))
    )
    symbols = sorted(SPY_QUOTES)[:5]
    answered: list[int] = []
    waiting = threading.Thread(
        target=lambda: answered.append(schwab_client().get_quotes(symbols).status_code),
        daemon=True,
    )
    try:
        assert [schwab_client().get_quotes(symbols).status_code for _ in range(2)] == [500, 500]
        waiting.start()
        threading.Event().wait(0.1)
        schwab_client.end_waits()
        waiting.join(0.6)
        assert not waiting.is_alive() and answered == [500], "the wait outlived the stop"
    finally:
        schwab.close()
    quotes = [r for r in _gets(schwab) if r[0].endswith("/quotes")]
    assert len(quotes) == 3 and quotes[2][2] - quotes[1][3] < 0.6


def test_the_daemon_builds_one_schwab_client_and_a_failed_refresh_never_rebuilds_it(tmp_path):
    """The stream and the chain sweep ask one holder (capture.OneSchwabClient).

    Schwab's edge answers the token refresh with its 403 page (as at 19:53:55 on 2026-10-03; no
    refusal of the sign-in: each request asks again): every chain fails with it, and the client
    is never rebuilt.
    """
    schwab = LocalSchwab()
    schwab.token = "edge"
    built = []

    def build():
        built.append(1)
        return sc.SchwabClientState(ok=True, message="", client=schwab.client(tmp_path, 100))

    schwab_client = capture.OneSchwabClient(build)
    assert schwab_client() is schwab_client(), "the stream and the chains are handed one client"
    failed = []
    sweep = ChainSweep(
        tmp_path / "ed_console.db",
        ["AAA", "BBB", "CCC", "DDD", "EEE"],
        lambda _topic, msg: failed.append(msg["failed"]) if "failed" in msg else None,
        failures=CaptureWriter(tmp_path / "ed_console.db"),  # the daemon's one database
        streamed=lambda _symbol: None,
    )
    halt = threading.Event()
    worker = threading.Thread(target=sweep.work, args=(schwab_client, halt), daemon=True)
    try:
        worker.start()
        asyncio.run(until(lambda: failed, 10))  # each ticker's price history fails first
    finally:
        halt.set()
        worker.join(10)
        schwab.close()
    assert built == [1], f"the client was built {len(built)} times"
    assert _posts(schwab) and failed, "the refresh was tried and the chains failed with it"


def test_a_403_from_schwabs_edge_reaches_the_console_and_the_next_ticker_is_asked_at_once(tmp_path):
    """Schwab's edge answers the captured 403 page: the ticker's chain fails with Schwab's status.

    The page is published for the record as received (expirations_answer_message). Its price
    history is not published, and the sweep asks for the next request at once. The
    clock is 2026-10-01 08:00 ET (pre-market, outside every capture window, so nothing is
    written).
    """
    schwab = LocalSchwab()
    schwab.edge = True
    published = []
    now = 1790856000.0  # 2026-10-01 08:00 ET
    sweep = ChainSweep(
        tmp_path / "ed_console.db",
        ["AAA", "BBB"],
        lambda _topic, msg: published.append(msg),
        clock=lambda: now,
        failures=CaptureWriter(tmp_path / "ed_console.db"),  # the daemon's one database
        streamed=lambda _symbol: None,
    )
    client = schwab.client(tmp_path)
    try:
        due = {tk: sweep.candles_due(tk, datetime.fromtimestamp(now, ET)) for tk in ("AAA", "BBB")}
        sweep.candles(lambda: client, due, threading.Event())
        assert sweep.rotation(lambda: client, ["AAA", "BBB"], threading.Event()) == set()
    finally:
        schwab.close()
    answers = [m for m in published if m["src"] == "schwab_expirations"]
    assert [(m["ticker"], m["status_code"]) for m in answers] == [("AAA", 403), ("BBB", 403)]
    assert all("<" in m["expirationchain"] for m in answers), "the edge's page itself is the record"
    failed = [m for m in published if m not in answers]
    assert [(m["ticker"], m["failed"]) for m in failed] == [
        ("AAA", "expiration chain returned HTTP 403"),
        ("BBB", "expiration chain returned HTTP 403"),
    ]
    gets = _gets(schwab)
    assert [r[0] for r in gets] == ["/marketdata/v1/pricehistory"] * 2 * len(PRICE_HISTORY) + [
        "/marketdata/v1/expirationchain"
    ] * 2
    assert all(b[2] - a[2] < 1.0 for a, b in zip(gets, gets[1:])), "no pause after a 403"
