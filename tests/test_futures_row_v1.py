"""A future typed into the symbol box is shown: its price row and its 1-minute bars.

Operator 2026-12-25: "yes i want to be able to pull them up in the app." On Schwab's own messages
(tests/fixtures/real_es_futures_reopen_2026_12_28.json: /ES's LEVELONE_FUTURES and CHART_FUTURES
messages as the Recorder kept them across the daily break's end: SECURITY_STATUS Closed, Auction
at 4:45 PM CT, Normal at 5:00 PM CT with the session's first trades, and the 1-minute bars of
5:00 and 5:01 PM CT), through the real code: the stream's publisher, the bus, the daemon's intake,
the plane and the price row. The daemon's beat is INDUCED: what it holds, and when.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime

from websockets.asyncio.client import connect

import live_market_plane as lmp
import server
import time_et
from app.market_data.schwab.streaming import capture, live_push
from app.options.order_flow import streaming as ofs
from feed import connection
from live_price_rows import price_row
from push import bars as push_bars
from state import bar_store
from state.price_level_store import canonical_price_level_snapshot
from stream_spine import LOG, HealthRegistry, MessageBus
from tests import feed_live_helper
from tests.feed_live_helper import ROUND_SEC, clock_from, daemon_status, on_the_bus
from tests.shared_helpers import et_ts, fixture_json
from tests.test_live_push_channel_v1 import listener, page_socket_stats, serve_page_socket

_SENT = fixture_json("real_es_futures_reopen_2026_12_28.json")
#: /ES's LEVELONE_FUTURES messages, oldest first: the whole record, then each change
QUOTES = _SENT["level_one_futures"]
#: its CHART_FUTURES bars of 5:00 and 5:01 PM CT
BARS = _SENT["chart_futures"]
ES = "/ES"
#: the first message of each status Schwab sent after the whole record's Closed
AUCTION, NORMAL = (
    next(i for i, m in enumerate(QUOTES) if m["content"].get("SECURITY_STATUS") == status)
    for status in ("Auction", "Normal")
)
#: 9 PM ET: the stock market's sessions are over, the future trades on
STOCKS_CLOSED = et_ts("2026-12-28T21:00:00")


def _took(daemon: capture.Daemon, messages: list[dict]) -> None:
    """Take Schwab's `messages` as the program does: the publisher, the bus, the daemon's intake."""

    async def go() -> None:
        for m in messages:
            _topic, record = on_the_bus(
                feed_live_helper.BUS, "LEVELONE_FUTURES", m["content"], m["ts_recv"], m["timestamp"]
            )
            await daemon._took_future(m["key"], record)

    asyncio.run(go())


def _beat(now: float, *, held: list[str], socket_open: bool = True) -> None:
    """INDUCED: the daemon's beat at `now`, Schwab's futures quotes holding `held`."""
    lmp.record_feed_heartbeat(
        daemon_status(
            now,
            schwab_socket_open=socket_open,
            held_symbols={"LEVELONE_FUTURES": held, "LEVELONE_EQUITIES": ["SPY"]},
            chain_round_sec=ROUND_SEC,
        )
    )


def test_a_futures_price_row_is_schwabs_record_live_by_schwabs_own_status_of_it():
    """Each field is the last one Schwab sent; the row is live by SECURITY_STATUS, any hour.

    Closed, the row stands, marked with Schwab's word; from the Auction on it is live, the
    stock market's hours over or not: a future trades by its own. Schwab sends a future neither
    percent change of a stock's row, so each stays unknown. Its trades start no stock session.
    """
    daemon = capture.Daemon(MessageBus(), HealthRegistry(), [])
    closed_at = QUOTES[0]["ts_recv"]
    _took(daemon, QUOTES[:1])
    _beat(closed_at, held=[ES])
    closed = price_row(ES, closed_at)
    assert (closed["LAST_PRICE"], closed["feed_label"], closed["outage"]) == (
        7482,
        lmp.NOT_LIVE,
        "Schwab marks /ES Closed",
    )

    _took(daemon, QUOTES[1 : AUCTION + 1])
    auction_at = QUOTES[AUCTION]["ts_recv"]
    _beat(auction_at, held=[ES])
    assert (price_row(ES, auction_at)["feed_label"], QUOTES[AUCTION]["content"]["LAST_SIZE"]) == (
        lmp.LIVE,
        0,
    )

    _took(daemon, QUOTES[AUCTION + 1 :])
    sent: dict = {}
    for m in QUOTES:
        sent.update(m["content"])
    _beat(STOCKS_CLOSED, held=[ES])
    row = price_row(ES, STOCKS_CLOSED)
    assert (row["ticker"], row["feed_live"], row["feed_label"], row["outage"]) == (
        ES,
        True,
        lmp.LIVE,
        None,
    )
    assert lmp.live_state("SPY", "LEVELONE_EQUITIES", STOCKS_CLOSED)[0] == lmp.NOT_LIVE
    assert ofs.price_state(ES, STOCKS_CLOSED) == (lmp.LIVE, None)
    as_sent = (
        "LAST_PRICE",
        "LAST_SIZE",
        "TRADE_TIME_MILLIS",
        "BID_PRICE",
        "ASK_PRICE",
        "BID_SIZE",
        "ASK_SIZE",
        "MARK",
        "TOTAL_VOLUME",
        "OPEN_PRICE",
        "HIGH_PRICE",
        "LOW_PRICE",
        "NET_CHANGE",
        "QUOTE_TIME_MILLIS",
    )
    assert {name: row[name] for name in as_sent} == {name: sent[name] for name in as_sent}
    assert (row["LAST_PRICE"], row["TRADE_TIME_MILLIS"]) == (7479.5, 1798498922384)
    assert (sent["SECURITY_STATUS"], sent["EXCHANGE_NAME"]) == ("Normal", "XCME")
    assert "REGULAR_MARKET_CHANGE_PERCENT" not in sent
    assert "NET_CHANGE_PERCENT" not in sent
    assert (row["REGULAR_MARKET_CHANGE_PERCENT"], row["NET_CHANGE_PERCENT"]) == (None, None)
    assert row["REGULAR_MARKET_CHANGE_PERCENT_text"] is None
    assert row["NET_CHANGE_PERCENT_text"] is None
    built = lmp.built_minutes(ES)[-1]  # the forming bar's own: the minute of the newest trade
    assert (built.bar_start_ts, built.CLOSE_PRICE) == (1798498920.0, 7479.5)
    assert time_et.HELD.first_trade == {}  # a future's trade begins no stock market's day


def test_a_page_that_selects_a_future_is_sent_its_live_row_over_the_page_socket():
    """Typed "/es", it is served under Schwab's "/ES": the stream, the bus, the daemon, the page.

    The daemon follows the bus as the program runs it (capture.Daemon.follow_market) and the
    page's own socket sends the row (live_ui), at 9 PM ET, the stock market's sessions over.
    """
    clock = clock_from(STOCKS_CLOSED)

    def beat(now: float) -> lmp.Beat:  # INDUCED: Schwab's futures quotes hold /ES, socket open
        return daemon_status(now, schwab_socket_open=True, held_symbols={"LEVELONE_FUTURES": [ES]})

    async def go() -> dict:
        sock, url = listener()
        bus, stop = MessageBus(), asyncio.Event()
        serving = asyncio.create_task(
            serve_page_socket(stop, sock, {"heartbeat_fn": beat, "clock": clock})
        )
        daemon = capture.Daemon(bus, HealthRegistry(), [])
        following = asyncio.create_task(daemon.follow_market(stop))
        await page_socket_stats()
        try:
            async with connect(f"{url}/ws") as ws:
                await ws.send(json.dumps({"op": "subscribe", "symbols": ["/es"]}))
                publish = connection._publisher("LEVELONE_FUTURES", bus, HealthRegistry())
                for m in QUOTES:
                    publish({"timestamp": m["timestamp"], "content": [m["content"]]}, m["ts_recv"])
                named: list[dict] = []
                async with asyncio.timeout(5.0):
                    while True:
                        frame = json.loads(await ws.recv())
                        rows = [r for r in frame.get("rows", []) if r["LAST_PRICE"] == 7479.5]
                        if rows:
                            return {"row": rows[0], "symbols": named}
                        if frame["type"] == "symbols":
                            named = frame["symbols"]
        finally:
            stop.set()
            await asyncio.wait_for(asyncio.gather(serving, following, return_exceptions=True), 5)

    sent = asyncio.run(go())
    assert [(s["requested"], s["key"], s["display"]) for s in sent["symbols"]] == [("/es", ES, ES)]
    row = sent["row"]
    assert (row["ticker"], row["feed_live"], row["feed_label"], row["outage"]) == (
        ES,
        True,
        lmp.LIVE,
        None,
    )
    assert (row["BID_PRICE"], row["ASK_PRICE"], row["TOTAL_VOLUME"]) == (7479.25, 7479.75, 600)


def test_a_future_schwab_is_not_delivering_says_so_in_the_futures_own_words():
    """Not held, feed down, never streamed: each said of Schwab's futures quotes, the row kept."""
    daemon = capture.Daemon(MessageBus(), HealthRegistry(), [])
    _took(daemon, QUOTES)
    at = QUOTES[-1]["ts_recv"]
    _beat(at, held=[])
    row = price_row(ES, at)
    assert (row["LAST_PRICE"], row["feed_label"], row["outage"]) == (
        7479.5,
        lmp.NOT_LIVE,
        "/ES is not streamed on Schwab's futures quotes",
    )
    assert ofs.price_state(ES, at, "NASDAQ_BOOK") == (
        lmp.NOT_LIVE,
        "/ES is not streamed on Schwab's Nasdaq book",
    )
    crude = price_row("/cl", at)  # a future the program asks Schwab nothing of
    assert (crude["ticker"], crude["LAST_PRICE"], crude["feed_label"], crude["outage"]) == (
        "/CL",
        None,
        lmp.NOT_LIVE,
        "/CL is not streamed on Schwab's futures quotes",
    )
    _beat(at, held=[ES], socket_open=False)
    down = price_row(ES, at)
    assert (down["LAST_PRICE"], down["feed_label"]) == (7479.5, lmp.OFFLINE)
    assert down["outage"] is not None
    assert down["outage"].startswith("Schwab's futures quotes feed down during ")


def test_a_futures_streamed_minute_joins_its_bars_and_no_price_level_is_built_of_it():
    """Each CHART_FUTURES bar goes from the bus to the bar writer and the chart's answer.

    A price level is of the stock market's session: none is built of a future.
    """

    async def published() -> list[tuple[str, dict]]:
        bus = MessageBus()
        sub = bus.subscribe("futbar1m.", policy=LOG)
        publish = connection._publisher("CHART_FUTURES", bus, HealthRegistry())
        for m in BARS:
            publish({"timestamp": m["timestamp"], "content": [m["content"]]}, m["ts_recv"])
        return [sub.queue.get_nowait() for _ in range(sub.queue.qsize())]

    sent = asyncio.run(published())
    assert [topic for topic, _msg in sent] == ["futbar1m./ES", "futbar1m./ES"]
    for topic, msg in sent:
        assert live_push.is_forwarded(topic, msg)
        ofs._ingest_pushed(topic, msg)
    taken = [ofs.streamed_bars.get_nowait() for _ in sent]
    queued = [bar for bar in taken if bar is not None]  # None is the writer's stop
    now = datetime.fromtimestamp(BARS[-1]["ts_recv"], time_et.ET)
    server._write_streamed_bars(queued, now)
    held = [
        (c.bar_start_ts, c.OPEN_PRICE, c.HIGH_PRICE, c.LOW_PRICE, c.CLOSE_PRICE, c.VOLUME)
        for c in bar_store.bars_1m(ES)
    ]
    assert held == [
        (1798498800.0, 7483, 7485.25, 7478.25, 7479, 501),
        (1798498860.0, 7479, 7480, 7478.25, 7479.75, 126),
    ]
    charted = push_bars.bars(ES, now.timestamp(), {"tf": "1", "limit": 1500})["bars"]
    assert [
        (b["t"], b["OPEN_PRICE"], b["HIGH_PRICE"], b["LOW_PRICE"], b["CLOSE_PRICE"], b["VOLUME"])
        for b in charted
    ] == held
    assert [b["time_ct"] for b in charted] == ["Mon 12/28 05:00 PM CT", "Mon 12/28 05:01 PM CT"]
    assert canonical_price_level_snapshot(ES, now) is None


def test_the_watchlist_does_not_take_a_future_and_asks_schwab_nothing_of_it():
    """The list's tickers are asked for on the stock services and by the chain sweep.

    A future is answered at once, in words: with no Schwab client, a check would have said the
    ticker was not checked.
    """
    bus = MessageBus()
    daemon = capture.Daemon(bus, HealthRegistry(), ["SPY"])

    async def go() -> list[dict]:
        answers = bus.subscribe("watchlist", policy=LOG)
        await daemon.watchlist_request(
            {"op": "watchlist", "action": "add", "ticker": "/es", "id": "r1"}
        )
        return [answers.queue.get_nowait()[1] for _ in range(answers.queue.qsize())]

    (told,) = asyncio.run(go())
    assert (told["outcome"], told["ticker"], told["watchlist"]) == (capture.A_FUTURE, ES, ["SPY"])
    assert told["text"] == (
        "/ES is not added: the watchlist holds stocks and indexes, whose option chains it asks "
        "for; a future is shown by typing its symbol"
    )
    assert daemon.watchlist == ["SPY"]
