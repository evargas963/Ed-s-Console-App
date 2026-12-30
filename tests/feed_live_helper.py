"""Test helper: put live_market_plane's feed state where a real daemon heartbeat would.

Liveness is the FEED's (live_market_plane.feed_live_for): a daemon heartbeat < 3 s old that
reports the Schwab socket open and holds the symbol. Tests that exercise a live price mark
exactly the symbols the daemon would hold -- through the production entry point.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from datetime import datetime
from itertools import groupby
from pathlib import Path
from typing import Literal, TypedDict, Unpack

import live_market_plane as lmp
import server
import time_et
from app.market_data.schwab.streaming import capture
from app.market_data.schwab.streaming.live_ui import left_out_line
from app.options.order_flow import streaming as ofs
from app.options.order_flow.state import OrderFlowState, bind_bus
from calc.micro_structure import Candle
from calibration.complete_chain_capture import StoredCapture
from db import LevelCrossEvent, StoredCross
from feed import connection
from instrument_identity import ticker_storage_key
from option_contract import read_chain
from push.surface import SurfacePanel
from state import bar_store, level_store, news_store, price_level_store
from state.level_store import CellStream, GammaSurface, PublishedLevels, StreamLeg
from stream_spine import (
    CAPTURE_STORED,
    LOG,
    BusMessage,
    CaptureWriter,
    HealthRegistry,
    LevelOneRecord,
    MessageBus,
    Subscription,
    cross_ids,
    current_key,
    held_key,
)
from tests.real_chains import TSLA

_FIXTURES = Path(__file__).resolve().parent / "fixtures"


def recorder(db_path: Path | str) -> CaptureWriter:
    """Bind the console to a daemon whose Recorder writes to `db_path`, as capture.run binds it.

    The Recorder's thread is not started, so each store is written at once on a connection of
    its own (CaptureWriter._write_alone).
    """
    daemon = capture.Daemon(MessageBus(), HealthRegistry(), [])
    daemon.writer = CaptureWriter(db_path)
    ofs.bind_daemon(daemon)
    return daemon.writer


def run_to_its_stop(writer: CaptureWriter, sub: Subscription | None = None) -> None:
    """Run the Recorder with its stop already asked, as the program's stop runs it.

    It writes what it holds and what `sub` (a subscription the test published to; None: one of
    its own, empty) delivers, then ends (CaptureWriter.run).
    """

    async def go() -> None:
        stop = asyncio.Event()
        stop.set()
        taken = MessageBus().subscribe("", policy=LOG) if sub is None else sub
        await writer.run(taken, stop=stop)

    asyncio.run(go())


def stored_crosses(writer: CaptureWriter, events: list[LevelCrossEvent]) -> list[StoredCross]:
    """Store `events` through the Recorder, as server._log_level_crosses stores a price's.

    Returns the rows as stored, each with its cross_id.
    """
    msg = {"ticker": events[0].ticker, "ts_utc": events[0].ts_utc}
    stored = writer.store_crosses({**msg, "crosses": [asdict(e) for e in events]})
    assert stored.outcome(10.0) == CAPTURE_STORED, stored.outcome()
    return [
        StoredCross(**asdict(e), cross_id=i) for e, i in zip(events, cross_ids(stored), strict=True)
    ]


class Staged(TypedDict, total=False):
    """The keys of a daemon's status a test sets (daemon_status)."""

    schwab_socket_open: bool
    held_symbols: dict[str, list[str]]
    watchlist: list[str]
    chain_round_sec: float | None
    chains_began: float | None


def daemon_status(now: float, **staged: Unpack[Staged]) -> lmp.Beat:
    """Return a capture daemon's beat at `now` as the program builds it, with no page open.

    The daemon builds its status in capture.Daemon.status: every key it sends, with the `staged`
    keys set: the socket, the symbols held, the watchlist, the chains' round (beat_with_no_page).
    """
    return beat_with_no_page(
        {**capture.Daemon(MessageBus(), HealthRegistry(), []).status(now), **staged}
    )


def beat_with_no_page(status: lmp.DaemonStatus) -> lmp.Beat:
    """Return a daemon's `status` as the page server sends it as a beat, with no page open.

    The page server adds its own counts (live_ui.LiveUiServer.beat), none here, and the header's
    line of what was left out (live_ui.left_out_line), none.
    """
    return {
        **status,
        "page_socket": {"clients": 0, "rows_sent": 0, "beat_send_failures": 0, "page_refused": 0},
        "left_out": left_out_line(status["apply_failures"], status["tick_failures"], 0),
    }


#: the bus the console reads in this test: tests/conftest.py binds a new one for every test
BUS = MessageBus()
bind_bus(BUS.current)


def pushed(topic: str, msg: BusMessage) -> None:
    """Publish a bus message as the daemon does, and apply its topic's record as the console does.

    The message goes on BUS, the test's bus, which merges it into its topic's current record;
    the console's intake (streaming._ingest_pushed) takes that record, as its loop takes it.
    """
    BUS.publish(topic, msg)
    ofs._ingest_pushed(*BUS.current[current_key(topic, msg)])


def forget_streamed() -> None:
    """Empty BUS, the test's bus: the console holds no record of anything streamed."""
    BUS.current.clear()


def levels_of(tk: str) -> PublishedLevels:
    """Return the levels published for `tk` (level_store.published_levels), said to be there.

    A test that has published them reads them so: none published fails here, saying whose.
    """
    levels = level_store.published_levels(tk)
    assert levels is not None, f"no levels published for {tk}"
    return levels


def surface_of(levels: PublishedLevels) -> GammaSurface:
    """Return the heatmap's surface `levels` were published with, said to be there."""
    assert levels.gamma_surface is not None, "the levels were published with no surface"
    return levels.gamma_surface


def stream_leg(col: CellStream, side: Literal["call", "put"]) -> StreamLeg:
    """Return a heatmap cell's `side` on the stream, said to be there (a listed side has one)."""
    leg = col.get(side)
    assert leg is not None, (side, col)
    return leg


def legs_listing(surface: GammaSurface | SurfacePanel, symbol: str) -> list[StreamLeg]:
    """Return the stream leg of every heatmap cell side whose contracts include `symbol`."""
    return [
        stream_leg(col, side)
        for cell in surface["cells"]
        for col, pair in zip(cell["stream"], cell["contracts"], strict=True)
        for side in ("call", "put")
        if col and symbol in pair[side]
    ]


def on_the_bus(
    bus: MessageBus, service: str, item: dict, ts_recv: float, timestamp: int | None = None
) -> LevelOneRecord:
    """Put one Schwab LEVELONE `item` on `bus` as the daemon's stream handler does.

    The item goes in a frame Schwab stamped `timestamp`, received at `ts_recv`
    (feed.connection._publisher); the bus merges it into its symbol's record. Returns that record,
    (topic, record), as the console takes it.
    """
    frame = {"timestamp": timestamp, "content": [item]}
    connection._publisher(service, bus, HealthRegistry())(frame, ts_recv)
    return bus.current[held_key(service, item["key"])]


def quote_on_the_bus(item: dict, ts_recv: float) -> bool:
    """Put one Schwab LEVELONE_EQUITIES `item` on BUS, then publish its symbol's price row.

    The bus merges the item into the symbol's record (on_the_bus), and the row is built from that
    record whole, as the daemon builds it (capture.Daemon._took_quote). Returns whether a row was
    published.
    """
    _topic, rec = on_the_bus(BUS, "LEVELONE_EQUITIES", item, ts_recv)
    return lmp.record_from_level_one_equity(item["key"], rec["content"], received_ts=rec["ts_recv"])


def apply_record(state: OrderFlowState, service: str, record: LevelOneRecord) -> None:
    """Apply a symbol's record on the bus (on_the_bus) to `state`, as the console applies it.

    That is app.options.order_flow.streaming._ingest_pushed, for an OrderFlowState of a test's
    own (its `current` the bus's records).
    """
    state.push_level_one(service, record)


def replay_options(messages: list[dict]) -> OrderFlowState:
    """Return an order-flow state of a test's own after recorded LEVELONE_OPTIONS `messages`.

    Each ({ts_recv, timestamp, content}) put on a bus of its own as the daemon puts it (on_the_bus)
    and applied as the console applies it (apply_record), in order.
    """
    bus = MessageBus()
    state = OrderFlowState()
    state.current = bus.current
    for m in messages:
        record = on_the_bus(bus, "LEVELONE_OPTIONS", m["content"], m["ts_recv"], m["timestamp"])
        apply_record(state, "LEVELONE_OPTIONS", record)
    return state


def daemon_bars(name: str, *symbols: str) -> list[dict]:
    """Return the capture daemon's recorded receipts of Schwab's CHART_EQUITY bars.

    They are read from fixture `name` (tests/fixtures/real_daemon_bars_*.json), of `symbols`
    (every symbol when none is named).
    """
    rows = json.loads((_FIXTURES / name).read_text(encoding="utf-8"))["rows"]
    return [r for r in rows if not symbols or r["key"] in symbols]


def daemon_candles(name: str, *symbols: str) -> list[Candle]:
    """Return daemon_bars' receipts as the bar writer holds them, in the fixture's order.

    Each is read by the bar writer's own check (server._schwab_bar); one that check keeps
    no candle of is left out.
    """
    read = (
        server._schwab_bar(
            r["bar_start_ms"], r["open"], r["high"], r["low"], r["close"], r["volume"]
        )
        for r in daemon_bars(name, *symbols)
    )
    return [c for c in read if c is not None]


def newest_bars(rows: list[dict], tk: str) -> list[dict]:
    """Schwab's newest receipt of each minute of `tk`, in time order."""
    out = {}
    for r in sorted(rows, key=lambda r: r["ts_recv"]):
        if r["key"] == tk:
            out[r["bar_start_ms"]] = r
    return [out[ms] for ms in sorted(out)]


def keep_candles(tk: str, candles: list[dict]) -> None:
    """Hold Schwab's /pricehistory `candles` as `tk`'s 1-minute bars, as the bar writer does."""
    for b in candles:
        bar_store.keep_bar(
            tk,
            Candle(
                bar_start_ts=b["timestamp"] / 1000,
                OPEN_PRICE=b["open"],
                HIGH_PRICE=b["high"],
                LOW_PRICE=b["low"],
                CLOSE_PRICE=b["close"],
                VOLUME=b["volume"],
            ),
        )


def forget_bars(*tickers: str) -> None:
    """No bar in memory or published level of `tickers` is left behind."""
    for tk in tickers:
        bar_store._bars.pop(tk, None)
        bar_store._series.pop((tk, "1d"), None)
        for key in [k for k in price_level_store._MATERIALIZED_SNAPSHOTS if k[0] == tk]:
            del price_level_store._MATERIALIZED_SNAPSHOTS[key]


def forget_news() -> None:
    """No story and no count of the header's news line is left behind (state.news_store)."""
    news_store._stories.clear()
    news_store._left_out.clear()


def news_on_the_bus(bus: MessageBus, messages: list[dict]) -> None:
    """Put captured NEWS_HEADLINE `messages` on `bus` as the daemon's stream handler does.

    Each of Schwab's frames (the messages of one frame time, in the order sent) goes through
    feed.connection._publisher, received at its first message's receive time.
    """
    for timestamp, group in groupby(messages, key=lambda m: m["timestamp"]):
        sent = list(group)
        frame = {"timestamp": timestamp, "content": [m["content"] for m in sent]}
        connection._publisher("NEWS_HEADLINE", bus, HealthRegistry())(frame, sent[0]["ts_recv"])


def spy_minutes() -> list[Candle]:
    """Return Schwab's SPY 1-minute bars of 2026-09-24 and 09-25, regular hours, oldest first.

    Each is the bar the console's roll-up takes. Schwab sent no volume for the last minute
    (09-25 15:59 ET).
    """
    bars = json.loads(
        (_FIXTURES / "real_spy_1m_bars_2026_09_24_25.json").read_text(encoding="utf-8")
    )["bars"]
    return [
        Candle(b["timestamp"] / 1000, b["open"], b["high"], b["low"], b["close"], b["volume"])
        for b in bars
    ]


def chart_item(row: dict) -> dict:
    """Return a captured bar row as the bus carries it: Schwab's CHART_EQUITY item as `content`.

    The daemon's captures of 2026-09 and 10 kept a bar's fields in columns of their own, each
    copied from Schwab's item under another name (`bar_start_ms` from CHART_TIME_MILLIS,
    `open` from OPEN_PRICE, and so on), and no item; here each goes back under Schwab's name.
    """
    return {
        **row,
        "content": {
            "CHART_TIME_MILLIS": row["bar_start_ms"],
            "OPEN_PRICE": row["open"],
            "HIGH_PRICE": row["high"],
            "LOW_PRICE": row["low"],
            "CLOSE_PRICE": row["close"],
            "VOLUME": row["volume"],
        },
    }


def stream_daemon_bars(rows: list[dict]) -> None:
    """Push Schwab's bars as the capture daemon does.

    Each captured receipt goes, in the order the daemon received them, through the console's own
    streamed-bar writer (server._write_streamed_bar), under its row's ticker as the writer keys
    its topic's, so each minute holds Schwab's newest bar for it.
    """
    for r in sorted(rows, key=lambda r: r["ts_recv"]):
        server._write_streamed_bar(ticker_storage_key(r["key"]), chart_item(r))


def price_history(symbol: str, series: str) -> dict:
    """Schwab's captured /pricehistory answer for `symbol`'s `series` ("1m", "15m", "1d").

    Read from tests/fixtures/real_pricehistory_spy_tsla_2026_10_07.json: {params, status, date,
    sent_utc, answered_utc, body}.
    """
    fx = json.loads(
        (_FIXTURES / "real_pricehistory_spy_tsla_2026_10_07.json").read_text(encoding="utf-8")
    )
    return next(a for a in fx["answers"] if a["symbol"] == symbol and a["series"] == series)


def hold_schwab_daily(symbol: str, under: str | None = None) -> None:
    """Push `symbol`'s daily candles as the daemon does.

    They go through the console's own writer (server._write_price_history), held under ticker
    `under` (default `symbol`): Schwab's recorded /pricehistory daily answer, SPY's and TSLA's of
    2026-10-07 (real_pricehistory_spy_tsla_2026_10_07.json), $SPX's of 2026-11-03
    (real_schwab_daily_spx_2026_10.json, 2024-11-04 through 2026-11-02). The caller pops
    state.bar_store's series when done, as it pops state.bar_store's bars.
    """
    if symbol == "$SPX":
        sent = json.loads(
            (_FIXTURES / "real_schwab_daily_spx_2026_10.json").read_text(encoding="utf-8")
        )["pricehistory"]
    else:
        sent = price_history(symbol, "1d")["body"]
    server._write_price_history(
        {"ticker": under or symbol, "history_series": "1d", "pricehistory": sent}
    )


def schwab_daily(symbol: str) -> list:
    """`symbol`'s daily candles as the bar writer holds them (hold_schwab_daily), taken out."""
    hold_schwab_daily(symbol)
    try:
        return list(bar_store._series[(symbol, "1d")])
    finally:
        bar_store._series.pop((symbol, "1d"), None)


#: Wednesday 2026-09-30, 11:00 ET: regular hours in Schwab's /markets answer held for that date
#: (tests/conftest.py MARKETS_ANSWERS), the instant a live-feed test is judged at, whatever day it
#: runs
RTH_INSTANT = 1790780400.0


def clock_from(start: float):
    """Return a clock running from `start`, time still passing.

    It is what a test hands the code it calls as `now`.
    """
    began = time_et.elapsed()
    return lambda: start + time_et.elapsed() - began


#: a round of the watchlist's chains as the daemon's log of 2026-11-06 reports it (245 s): the round
#: a running daemon's heartbeat carries, which the levels are judged by
ROUND_SEC = 245.0


def mark_feed_live(*tickers: str, now: float | None = None) -> None:
    """Record the daemon's heartbeat stamped `now`, holding `tickers` on LEVELONE_EQUITIES.

    `now` is the wall clock when not given; the daemon reports its last round (ROUND_SEC).
    """
    lmp.record_feed_heartbeat(
        daemon_status(
            time_et.now() if now is None else now,
            schwab_socket_open=True,
            held_symbols={"LEVELONE_EQUITIES": list(tickers)},
            chain_round_sec=ROUND_SEC,
        )
    )


def mark_feed_down() -> None:
    """Stop the daemon's beats long ago: its last status and held set stand, not live.

    INDUCED: that status alone is kept, stamped at the epoch, so no time judged finds a current
    beat.
    """
    last = lmp.last_beat()
    with lmp._lock:
        lmp._beats.clear()
    if last is not None:
        lmp.record_feed_heartbeat({**last, "status_ts": 0.0})


def repriced(levels: PublishedLevels) -> list[str | None]:
    """Return the contracts `levels`' pricing gave newer values than the chain's, in its order.

    The pricing gives a contract its values in a new record and leaves every other the chain's
    own (calc.math_exposure_core.overlay_contract): outside the window every
    contract is the chain's.
    """
    return [
        priced.symbol
        for sent, priced in zip(levels.sent_chain, levels.priced_chain, strict=True)
        if priced is not sent
    ]


def list_contract(symbol: str) -> str:
    """Publish TSLA's captured chain (tests/real_chains.py TSLA) listing contract `symbol`.

    INDUCED: TSLA's first contract of 2026-10-07 named `symbol`, for a TSLA contract Schwab
    streamed (tests/fixtures) whose own chain was not captured. An option's market is its chain's
    (live_market_plane.option_market): the console must hold a chain that lists it. Returns the
    ticker, for forget_listing.
    """
    chain = [{**TSLA.chain[0], "symbol": symbol}, *TSLA.chain[1:]]
    at = TSLA.now
    publish_capture(TSLA.ticker, chain, at.timestamp(), TSLA.spot, at.date().isoformat(), at)
    return TSLA.ticker


def forget_listing(tk: str) -> None:
    """Forget the levels published for `tk` (list_contract, publish_capture)."""
    with level_store._lock:
        level_store._levels.pop(tk, None)


def publish_capture(
    tk: str, chain: list, ts_utc: float, spot: float, et_date: str, now: datetime
) -> None:
    """`chain` published for `tk` as the stored capture it is, at the price Schwab sent in it."""
    server._publish_levels(
        tk,
        captures=[
            StoredCapture(
                capture_contracts=read_chain(chain),
                chain_began_ts=ts_utc,
                chain_spot=spot,
                et_date=et_date,
                completeness_basis=server.CAPTURE_BASIS,
                chain_spot_ts=None,
            )
        ],
        now=now,
    )
