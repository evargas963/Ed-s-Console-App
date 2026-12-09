"""Schwab's price history, Schwab to the console's memory, through the real code.

The daemon's chain sweep asks /pricehistory for each ticker (tests/schwab_rest_standin.py, on the
real schwab-py client as the daemon builds it) as docs/schwab lists it -- 1-minute bars and two
years of daily, weekly and monthly candles, once per ET date, each request ending at the sweep's
clock -- and publishes each series as Schwab sent it on the daemon's bus; the console reads it
there and its bar writer takes it: the 1-minute bars every reader reads, and the daily, weekly
and monthly candles the ATR of each is computed from, today's daily candle the one Schwab pushes
on the stream.

Real data: SPY's and TSLA's /pricehistory answers of 2026-10-07 09:57 UTC
(tests/fixtures/real_pricehistory_spy_tsla_2026_10_07.json), SPY's, AMD's and TSLA's weekly and
monthly answers of 2026-11-12 (tests/fixtures/real_pricehistory_weekly_monthly_2026_11_12.json),
and SPY's pushed day fields and
daily candles of 2026-11-10 (tests/fixtures/real_spy_day_fields_and_daily_candles_2026_11_10.json).
Inputs, named: the clock.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import subprocess
import sys
import threading
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any

import live_market_plane as lmp
import server
from app.market_data.schwab.streaming import capture, live_push
from app.options.order_flow import streaming as ofs
from calc.micro_structure import Candle
from feed.chain_sweep import PRICE_HISTORY, ChainSweep, price_history_message
from push import bars as push_bars
from push import terrain as push_terrain
from state import bar_store
from stream_spine import LATEST, LOG, CaptureWriter, HealthRegistry, MessageBus
from tests.feed_live_helper import quote_on_the_bus
from tests.page_on_socket import pages
from tests.schwab_rest_standin import HISTORY, PRICEHISTORY, LocalSchwab
from tests.shared_helpers import et_ts, fixture_json
from time_et import ET

_SERIES = {s: (kind, str(n)) for s, (_, _, kind, n) in PRICE_HISTORY.items()}


def _sweep(tmp_path, clock, publish):
    daemon = capture.Daemon(MessageBus(), HealthRegistry(), ["SPY"])
    return ChainSweep(
        tmp_path / "ed_console.db",
        ["SPY"],
        publish,
        clock=lambda: clock["now"],
        failures=CaptureWriter(tmp_path / "stream_capture.db"),
        streamed=daemon.option_record,
    )


def test_the_daemon_asks_each_series_as_schwab_documents_it_and_publishes_it_as_sent(tmp_path):
    schwab = LocalSchwab()
    published: list = []
    clock = {"now": et_ts("2026-10-01 09:05")}  # Thursday, in the pre-market Schwab sent
    sweep = _sweep(tmp_path, clock, lambda topic, msg: published.append((topic, msg)))
    client = schwab.client(tmp_path)

    def due(at: str) -> list[str]:
        return sweep.candles_due("SPY", datetime.fromtimestamp(et_ts(at), ET))

    def ask(at: str) -> list[str]:
        before = len(schwab.asked(PRICEHISTORY))
        clock["now"] = et_ts(at)
        sweep.candles(lambda: client, {"SPY": due(at)}, threading.Event())
        return [q["frequencyType"] + q["frequency"] for q in schwab.asked(PRICEHISTORY)[before:]]

    try:
        assert due("2026-10-01 09:05") == list(PRICE_HISTORY), "never asked: every series"
        ask("2026-10-01 09:05")
        first = schwab.asked(PRICEHISTORY)
        later_today = [
            due(at)
            for at in (
                "2026-10-01 09:05:02",
                "2026-10-01 09:10",
                "2026-10-01 09:16",
                "2026-10-01 09:31",
                "2026-10-01 16:05",
            )
        ]
        after_close = ask("2026-10-01 16:05")
        session_end = ask("2026-10-01 20:01")
        closed = due("2026-10-01 20:31")
        next_day = ask("2026-10-02 06:00")  # before the pre-market: the minute series wait
    finally:
        schwab.close()

    assert [
        (q["periodType"], q.get("period"), q["frequencyType"], q["frequency"]) for q in first
    ] == [
        ("day", "10", "minute", "1"),
        ("day", None, "minute", "1"),  # from a start date: 90 days of regular-session bars
        ("day", "10", "minute", "5"),
        ("day", "10", "minute", "15"),
        ("day", "10", "minute", "30"),
        ("year", "2", "daily", "1"),
        ("year", "2", "weekly", "1"),
        ("year", "2", "monthly", "1"),
        ("day", None, "minute", "5"),  # from a start date: a year of bars, extended hours
        ("day", None, "minute", "5"),  # the same year, the regular session's bars alone
    ]
    for q, (series, (period_type, period, frequency_type, frequency)) in zip(
        first, PRICE_HISTORY.items()
    ):
        assert (
            q["symbol"],
            q["periodType"],
            q.get("period"),
            q["frequencyType"],
            q["frequency"],
        ) == (
            "SPY",
            period_type,
            None if period is None else str(period),
            frequency_type,
            str(frequency),
        ), series
        end = int(et_ts("2026-10-01 09:05") * 1000)
        assert q["endDate"] == str(end), "each request ends at the clock"
        if series == "1m60":  # 90 calendar days back, the regular session only
            assert q["startDate"] == str(end - 90 * 86_400_000)
            assert q["needExtendedHoursData"] == "false"
        elif series == "5m365":  # 365 calendar days back, the pre-market and after-hours too
            assert q["startDate"] == str(end - 365 * 86_400_000)
            assert q["needExtendedHoursData"] == "true"
        elif series == "5m365r":  # 365 calendar days back, the regular session's bars alone
            assert q["startDate"] == str(end - 365 * 86_400_000)
            assert q["needExtendedHoursData"] == "false"
        else:
            assert "startDate" not in q and q["needExtendedHoursData"] == "true", series
    assert later_today == [
        [],
        ["5m"],
        ["5m", "15m"],
        ["5m", "15m", "30m"],
        ["5m", "15m", "30m", "1d", "1w", "1mo"],
    ], "a minute series once a bar of its own completed; the candles again after the regular close"
    assert after_close == [
        "minute5",
        "minute15",
        "minute30",
        "daily1",
        "weekly1",
        "monthly1",
    ], "only the due series"
    assert session_end == ["minute5", "minute15", "minute30"], "the bars that end the session"
    assert closed == [], "closed then and now: nothing is asked"
    assert next_day == [
        "minute1",
        "minute1",
        "daily1",
        "weekly1",
        "monthly1",
        "minute5",
        "minute5",
    ], "the next ET date, before any session opens"

    history = [(topic, msg) for topic, msg in published if topic.startswith("pricehistory.")]
    for series in PRICE_HISTORY:
        topic, msg = next((t, m) for t, m in history if t == f"pricehistory.SPY.{series}")
        sent = HISTORY[("SPY", *_SERIES[series])]["body"]
        assert msg["pricehistory"] == sent and msg["src"] == "schwab_pricehistory", series
        assert msg == {  # the bus message is what the console receives: nothing else on it
            "src": "schwab_pricehistory",
            "ticker": "SPY",
            "history_series": series,
            "ts_recv": et_ts("2026-10-01 09:05"),
            "pricehistory": sent,
        }, (topic, series)


def _wilder_atr(candles: list[dict]) -> float:
    """ATR(14) worked out here from Schwab's candles by Wilder's definition (Wilder 1978).

    The first ATR is the mean of the first 14 true ranges; each later one is
    (ATR_(t-1) * 13 + TR_t) / 14.
    """
    tr = [
        max(c["high"] - c["low"], abs(c["high"] - p["close"]), abs(c["low"] - p["close"]))
        for p, c in zip(candles, candles[1:])
    ]
    atr = sum(tr[:14]) / 14
    for x in tr[14:]:
        atr = (atr * 13 + x) / 14
    return atr


#: Schwab's frequencyType of its weekly and of its monthly candles
_SENT = ("weekly", "monthly")


def _taken() -> tuple[str, dict[str, Any]]:
    """Return the bar writer's next (topic, answer) the intake queued, never its stop."""
    msg = ofs.streamed_bars.get_nowait()
    assert msg is not None, "no stop is queued"
    return msg


def _held(tk: str, series: str, now: datetime, candles: list | None = None) -> None:
    """Publish Schwab's captured `series` answer for `tk`, pushed and taken by the console.

    Its `candles` only, when given.
    """
    a = HISTORY[(tk, *_SERIES[series])]
    body = a["body"] if candles is None else dict(a["body"], candles=candles)
    topic, msg = price_history_message(tk, series, body, a["answered_utc"])
    assert live_push.is_forwarded(topic, msg)
    ofs._ingest_pushed(topic, msg)  # the bus message, as the console's _bus_loop hands it over
    server._write_streamed_bars([_taken()], now)


def _told(tk: str, takes) -> list:
    """Return the panels the page showing every panel of `tk` is told changed after each take.

    `takes` are callables run in turn.
    """
    with pages() as served:
        page = served.open(tk, *server.PAGE_PANELS)
        told = []
        for take in takes:
            take()
            told.append(served.told(page, 0.5))
        return told


#: SPY on 2026-11-10 as production recorded it: each LEVELONE_EQUITIES message that moved the
#: day's open, high or low (the overnight reset to 0 first), the first and the newest that moved
#: only the regular session's last, and Schwab's /pricehistory daily answer after that close
_DAY = json.loads(
    (
        Path(__file__).parent / "fixtures" / "real_spy_day_fields_and_daily_candles_2026_11_10.json"
    ).read_text(encoding="utf-8")
)


def test_a_ticker_removed_from_the_watchlist_while_its_history_waits_is_not_asked(tmp_path):
    """SPY's and TSLA's series due, and TSLA taken off the watchlist before its turn.

    The watchlist is replaced whole on each change (the daemon's list): SPY's series are asked,
    TSLA's are not, and only SPY's are published. INDUCED: the change, between the two tickers'
    turns, as Ed's edit can come while a round runs.
    """
    schwab = LocalSchwab()
    published: list = []
    clock = {"now": et_ts("2026-10-01 09:05")}
    sweep = _sweep(tmp_path, clock, lambda topic, msg: published.append((topic, msg)))
    sweep.watchlist = ["SPY", "TSLA"]
    client = schwab.client(tmp_path)
    at = datetime.fromtimestamp(clock["now"], ET)
    due = {tk: sweep.candles_due(tk, at) for tk in ("SPY", "TSLA")}
    sweep.watchlist = ["SPY"]
    try:
        sweep.candles(lambda: client, due, threading.Event())
    finally:
        schwab.close()
    assert {q["symbol"] for q in schwab.asked(PRICEHISTORY)} == {"SPY"}
    assert len(schwab.asked(PRICEHISTORY)) == len(PRICE_HISTORY)
    assert {msg["ticker"] for _topic, msg in published} == {"SPY"}


def test_an_earlier_day_s_pushed_candle_is_never_today_s():
    """INDUCED: SPY's quotes of 2026-11-10 pushed, then the stream silent into 2026-11-11.

    At 10:00 ET on 11-11 the price row still holds 11-10's open, high, low and last, and the
    regular session's last trade (Schwab's REGULAR_MARKET_TRADE_MILLIS) is 11-10's: there is no
    candle of 11-11 yet, never 11-10's values as 11-11's, which the daily chart, its forming bar
    and the ATR would read.
    """
    tk = "SPY"
    for q in _DAY["quotes"]:
        quote_on_the_bus(q["content"], q["ts_recv"])
    assert push_bars.todays_candles(tk, datetime(2026, 11, 10, 16, 30, tzinfo=ET))
    assert push_bars.todays_candles(tk, datetime(2026, 11, 11, 10, 0, tzinfo=ET)) == []


def test_today_s_candle_is_the_one_schwab_pushes():
    """Today's daily candle is Schwab's pushed open, high, low and regular session's last.

    Before the regular session opens (Schwab holds 0 for the first three) and until its first
    trade there is none, and the ATR is Schwab's earlier candles'. After the close the pushed
    candle is the daily candle Schwab itself then sent for the day, so the ATR is that of
    Schwab's own series; the daily chart draws it until the series holds the day.
    """
    tk = "SPY"
    sent = _DAY["daily"]["candles"]
    before, schwabs = sent[:-1], sent[-1]
    opened = datetime(2026, 11, 10, 9, 30, tzinfo=ET)
    after = datetime(2026, 11, 10, 16, 30, tzinfo=ET)

    def pushed(until: datetime) -> None:
        for q in _DAY["quotes"]:
            if q["ts_recv"] <= until.timestamp():
                quote_on_the_bus(q["content"], q["ts_recv"])

    def series(candles: list) -> None:
        topic, msg = price_history_message(
            tk, "1d", dict(_DAY["daily"], candles=candles), _DAY["daily_ts_recv"]
        )
        ofs._ingest_pushed(topic, msg)
        server._write_streamed_bars([_taken()], after)

    bar_store._series.pop((tk, "1d"), None)
    try:
        series(before)
        pushed(opened)  # the reset to 0 and the prior session's last: no regular trade yet
        early = datetime(2026, 11, 10, 8, 0, tzinfo=ET)
        assert push_bars.todays_candles(tk, early) == [] == push_bars.todays_candles(tk, opened)
        assert push_terrain.atr(tk, opened).atr_daily == _wilder_atr(before)
        pushed(after)
        (today,) = push_bars.todays_candles(tk, after)
        assert (
            schwabs["open"],
            schwabs["high"],
            schwabs["low"],
            schwabs["close"],
        ) == (today.OPEN_PRICE, today.HIGH_PRICE, today.LOW_PRICE, today.CLOSE_PRICE)
        assert today.bar_start_ts == opened.timestamp()
        assert push_terrain.atr(tk, after).atr_daily == _wilder_atr(sent)
        drawn = push_bars.chart_bars(tk, "D", [], after)[-1]
        assert (drawn.OPEN_PRICE, drawn.HIGH_PRICE, drawn.LOW_PRICE, drawn.CLOSE_PRICE) == (
            today.OPEN_PRICE,
            today.HIGH_PRICE,
            today.LOW_PRICE,
            today.CLOSE_PRICE,
        )
        series(sent)
        assert push_bars.chart_bars(tk, "D", [], after)[-1] == Candle(
            schwabs["datetime"] / 1000,
            schwabs["open"],
            schwabs["high"],
            schwabs["low"],
            schwabs["close"],
            schwabs["volume"],
        )
    finally:
        bar_store._series.pop((tk, "1d"), None)
        lmp._by_ticker.pop(tk, None)


def test_the_atr_and_the_daily_chart_read_one_candle_for_today():
    """AMD on 2026-11-10: Schwab's two feeds differ on the day's low (495 pushed, 500.25 sent).

    Each is taken as sent, never altered. Until Schwab's series holds the day, the ATR and the
    daily chart both read the pushed candle; once it does, after the close, both read the
    series' candle.
    """
    tk = "AMD"
    day = json.loads(
        (
            Path(__file__).parent
            / "fixtures"
            / "real_amd_day_fields_and_daily_candles_2026_11_10.json"
        ).read_text(encoding="utf-8")
    )
    sent = day["daily"]["candles"]
    after = datetime(2026, 11, 10, 16, 30, tzinfo=ET)

    def series(candles: list) -> None:
        topic, msg = price_history_message(
            tk, "1d", dict(day["daily"], candles=candles), day["daily_ts_recv"]
        )
        ofs._ingest_pushed(topic, msg)
        server._write_streamed_bars([_taken()], after)

    bar_store._series.pop((tk, "1d"), None)
    try:
        for q in day["quotes"]:
            quote_on_the_bus(q["content"], q["ts_recv"])
        series(sent[:-1])
        pushed = dict(sent[-1], low=495)
        assert push_bars.chart_bars(tk, "D", [], after)[-1].LOW_PRICE == 495 != sent[-1]["low"]
        assert push_terrain.atr(tk, after).atr_daily == _wilder_atr([*sent[:-1], pushed])
        series(sent)
        assert push_bars.chart_bars(tk, "D", [], after)[-1].LOW_PRICE == sent[-1]["low"] == 500.25
        assert push_terrain.atr(tk, after).atr_daily == _wilder_atr(sent)
    finally:
        bar_store._series.pop((tk, "1d"), None)
        lmp._by_ticker.pop(tk, None)


def test_the_console_takes_schwabs_bars_and_candles_from_the_push_and_computes_the_atr_from_them():
    """Each series published on the daemon's bus, read by the console as Schwab's, taken by it.

    Read by live_push.is_forwarded, the console's _bus_loop; taken (streaming._ingest_pushed ->
    the bar writer): the 1-minute bars every reader reads are Schwab's candles, each field as
    sent; the daily, weekly and monthly ATR are those of Schwab's daily, weekly and monthly
    candles (at the answer's time, before the session: no candle of today yet), and a ticker
    whose weekly and monthly candles have not arrived (TSLA here) has neither ATR.
    """
    bus = MessageBus()
    sub = bus.subscribe("pricehistory.", policy=LATEST)
    asked = [(tk, s) for tk in ("SPY", "TSLA") for s in ("1m", "1d")]
    asked += [(tk, s) for tk in ("SPY", "AMD") for s in ("1w", "1mo")]
    for tk, series in asked:
        a = HISTORY[(tk, *_SERIES[series])]
        bus.publish(*price_history_message(tk, series, a["body"], a["answered_utc"]))
    while not ofs.streamed_bars.empty():
        ofs.streamed_bars.get_nowait()
    for tk, series in asked:
        bar_store._bars.pop(tk, None)
        bar_store._series.pop((tk, series), None)
    try:
        assert len(sub.changed) == 8, "each series asked, its current record on the bus"
        for key in list(sub.changed):
            topic, record = bus.current[key]
            assert live_push.is_forwarded(topic, record)
            ofs._ingest_pushed(topic, record)  # as the console's _bus_loop hands it over
        msgs = []
        while not ofs.streamed_bars.empty():
            msgs.append(ofs.streamed_bars.get_nowait())
        assert len(msgs) == 8
        answered = datetime.fromtimestamp(HISTORY[("SPY", "minute", "1")]["answered_utc"], ET)
        server._write_streamed_bars(msgs, answered)
        for tk in ("SPY", "TSLA"):
            minutes = HISTORY[(tk, "minute", "1")]["body"]["candles"]
            got = [
                (b.bar_start_ts, b.OPEN_PRICE, b.HIGH_PRICE, b.LOW_PRICE, b.CLOSE_PRICE, b.VOLUME)
                for b in bar_store.bars_1m(tk, bar_store.BARS_KEPT)
            ]
            assert got == [
                (c["datetime"] / 1000, c["open"], c["high"], c["low"], c["close"], c["volume"])
                for c in minutes
            ], tk
            daily = HISTORY[(tk, "daily", "1")]["body"]["candles"]
            assert push_terrain.atr(tk, answered).atr_daily == _wilder_atr(daily), tk
        for tk in ("SPY", "AMD"):
            atr = push_terrain.atr(tk, answered)
            weekly, monthly = (HISTORY[(tk, kind, "1")]["body"]["candles"] for kind in _SENT)
            assert atr.atr_weekly == _wilder_atr(weekly), tk
            assert atr.atr_monthly == _wilder_atr(monthly), tk
        tsla = push_terrain.atr("TSLA", answered)
        assert (tsla.atr_weekly, tsla.atr_monthly) == (None, None), (
            "not arrived: no ATR, none made up"
        )
    finally:
        for tk, series in asked:
            bar_store._bars.pop(tk, None)
            bar_store._series.pop((tk, series), None)


def test_a_price_history_sent_again_with_every_minute_held_changes_nothing():
    """The daemon pushes a ticker's price history again.

    It asks once per ET date and again after its own restart: the console's bars stay Schwab's
    candles as first taken, and the ticker's open page is told of no change (no liquidity push,
    no levels rebuilt for it).
    """
    for tk in ("SPY", "TSLA"):
        now = datetime.fromtimestamp(HISTORY[(tk, "minute", "1")]["answered_utc"], ET)
        bar_store._bars.pop(tk, None)
        try:
            first, again = _told(tk, [partial(_held, tk, "1m", now)] * 2)
            got = [
                (b.bar_start_ts, b.OPEN_PRICE, b.HIGH_PRICE, b.LOW_PRICE, b.CLOSE_PRICE, b.VOLUME)
                for b in bar_store.bars_1m(tk, bar_store.BARS_KEPT)
            ]
        finally:
            bar_store._bars.pop(tk, None)
        assert "liquidity" in first, tk
        assert again == set(), (tk, again)
        assert got == [
            (c["datetime"] / 1000, c["open"], c["high"], c["low"], c["close"], c["volume"])
            for c in HISTORY[(tk, "minute", "1")]["body"]["candles"]
        ], tk


def test_a_price_history_the_console_cannot_take_is_logged_and_the_next_is_written(caplog):
    """INDUCED: TSLA's daily answer with its candles taken out, then SPY's 1-minute answer.

    Both are Schwab's captured answers, taken together as the bar writer takes what arrived
    together. The one the console cannot take is logged with its ticker and error, and SPY's
    bars are written.
    """
    daily, minute = HISTORY[("TSLA", "daily", "1")], HISTORY[("SPY", "minute", "1")]
    sent = [
        price_history_message(
            "TSLA",
            "1d",
            {k: v for k, v in daily["body"].items() if k != "candles"},
            daily["answered_utc"],
        ),
        price_history_message("SPY", "1m", minute["body"], minute["answered_utc"]),
    ]
    taken = []
    for topic, msg in sent:
        ofs._ingest_pushed(topic, msg)  # as the console's _bus_loop hands it over
        taken.append(ofs.streamed_bars.get_nowait())
    with caplog.at_level(logging.WARNING, logger=server.log.name):
        server._write_streamed_bars(taken, datetime.fromtimestamp(minute["answered_utc"], ET))
    assert [r.getMessage() for r in caplog.records if "not written" in r.getMessage()] == [
        "pricehistory.TSLA.1d not written: 'candles'"
    ]
    assert len(bar_store.bars_1m("SPY", bar_store.BARS_KEPT)) == len(minute["body"]["candles"])


def test_a_price_history_that_brings_minutes_not_held_adds_exactly_those():
    """An earlier answer held without its newest session and without every seventh minute.

    The next answer brings them: the bars are Schwab's whole answer, each minute once, in time
    order, and the page is told the bars changed.
    """
    for tk in ("SPY", "TSLA"):
        sent = HISTORY[(tk, "minute", "1")]["body"]["candles"]
        earlier = [c for i, c in enumerate(sent[:-390]) if i % 7]
        now = datetime.fromtimestamp(HISTORY[(tk, "minute", "1")]["answered_utc"], ET)
        bar_store._bars.pop(tk, None)
        try:
            _held(tk, "1m", now, earlier)
            (told,) = _told(tk, [partial(_held, tk, "1m", now)])
            got = [
                (b.bar_start_ts, b.OPEN_PRICE, b.HIGH_PRICE, b.LOW_PRICE, b.CLOSE_PRICE, b.VOLUME)
                for b in bar_store.bars_1m(tk, bar_store.BARS_KEPT)
            ]
        finally:
            bar_store._bars.pop(tk, None)
        assert "liquidity" in told, tk
        assert got == [
            (c["datetime"] / 1000, c["open"], c["high"], c["low"], c["close"], c["volume"])
            for c in sent
        ], tk


def test_a_minute_candle_without_a_valid_field_is_not_taken_and_the_rest_are():
    """SPY's 1-minute answer with one candle's close not sent (INDUCED): that minute is not held.

    Every other minute is Schwab's candle as sent (AGENTS.md rule 2: a value not sent is not
    filled in, so the minute stays missing).
    """
    a = HISTORY[("SPY", "minute", "1")]
    sent = [dict(c) for c in a["body"]["candles"]]
    gone = sent[5]
    del gone["close"]
    now = datetime.fromtimestamp(a["answered_utc"], ET)
    bar_store._bars.pop("SPY", None)
    try:
        _held("SPY", "1m", now, sent)
        held = [b.bar_start_ts for b in bar_store.bars_1m("SPY", bar_store.BARS_KEPT)]
    finally:
        bar_store._bars.pop("SPY", None)
    assert held == [c["datetime"] / 1000 for c in sent if c is not gone]


def test_new_daily_candles_reach_the_open_page_and_the_same_candles_again_do_not():
    """The daily candles the ATR is computed from.

    An answer with a candle the console does not
    hold tells the open page (the trade desk re-reads its ATR); the same answer again tells it
    nothing.
    """
    for tk in ("SPY", "TSLA"):
        sent = HISTORY[(tk, "daily", "1")]["body"]["candles"]
        now = datetime.fromtimestamp(HISTORY[(tk, "daily", "1")]["answered_utc"], ET)
        bar_store._series.pop((tk, "1d"), None)
        try:
            _held(tk, "1d", now, sent[:-1])
            newer, again = _told(tk, [partial(_held, tk, "1d", now)] * 2)
            held = [
                (c.bar_start_ts, c.OPEN_PRICE, c.HIGH_PRICE, c.LOW_PRICE, c.CLOSE_PRICE, c.VOLUME)
                for c in bar_store.series(tk, "1d")
            ]
        finally:
            bar_store._series.pop((tk, "1d"), None)
        assert "liquidity" in newer, tk
        assert again == set(), (tk, again)
        assert held == [
            (c["datetime"] / 1000, c["open"], c["high"], c["low"], c["close"], c["volume"])
            for c in sent
        ], tk


#: a console just started (a fresh interpreter): its first price history, SPY's and TSLA's
#: 1-minute series as Schwab answered them, taken by the bar writer; the modules loaded meanwhile
_FIRST_TAKE = (
    """
import json, sys
sys.path.insert(0, sys.argv[1])
from datetime import datetime
import server
from state import bar_store, price_level_store
from tests.schwab_rest_standin import HISTORY
from time_et import ET
msgs = [(f"pricehistory.{tk}.1m", {"src": "schwab_pricehistory", "ticker": tk, """
    """"history_series": "1m", "ts_recv": a["answered_utc"], "pricehistory": a["body"]})
        for tk, a in ((tk, HISTORY[(tk, "minute", "1")]) for tk in ("SPY", "TSLA"))]
now = datetime.fromtimestamp(msgs[0][1]["ts_recv"], ET)
before = set(sys.modules)
server._write_streamed_bars(msgs, now)
print(json.dumps({"loaded": sorted(set(sys.modules) - before),
                  "bars": [len(bar_store.bars_1m(tk, bar_store.BARS_KEPT))
                           for tk in ("SPY", "TSLA")],
                  "levels": [price_level_store.canonical_price_level_snapshot(tk, now) """
    """is not None """
    """for tk in ("SPY", "TSLA")]}))
"""
)


def test_a_console_just_started_takes_its_first_price_history_without_loading_a_module():
    """The first price history after the console starts reaches its bars and price levels.

    With nothing loaded on the way (a module loaded there holds up the first answer beside the
    pricing thread).
    """
    done = subprocess.run(
        [
            sys.executable,
            "-W",
            "ignore",
            "-c",
            _FIRST_TAKE,
            str(Path(__file__).resolve().parent.parent),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    got = json.loads(done.stdout.strip().splitlines()[-1])
    assert got["loaded"] == [] and all(got["bars"]) and got["levels"] == [True, True], got


def test_before_schwab_sends_the_candles_the_atr_is_absent():
    """No daily candles: each ATR is None. The producer does not attach a sentence."""
    atr = push_terrain.atr("ZZNOCANDLES", datetime(2026, 10, 7, 10, 0, tzinfo=ET))
    assert (atr.atr_daily, atr.atr_weekly, atr.atr_monthly) == (None, None, None)
    assert not hasattr(atr, "daily_reason")


def test_the_daemons_writer_records_every_answer_as_schwab_sent_it(tmp_path):
    """Schwab's /pricehistory answers are recorded like every stream message.

    docs/DATA_FLOW.md §2 D4: the daemon's chain sweep (capture.run_chains, on its thread)
    publishes each series on the daemon's bus, and the one writer (CaptureWriter, the bus's LOG
    reader) writes each answer whole, as sent, into stream_pricehistory_raw: SPY's 1-minute
    answers (10 days, and 90 days of the regular session) and its 5-, 15- and 30-minute ones.
    """
    db = tmp_path / "stream_capture.db"
    schwab = LocalSchwab()
    client = schwab.client(tmp_path)

    def rows():
        if not db.exists():
            return []
        con = sqlite3.connect(db)
        try:
            if not con.execute(
                "SELECT 1 FROM sqlite_master WHERE name='stream_pricehistory_raw'"
            ).fetchone():
                return []
            return con.execute(
                "SELECT ticker, history_series, pricehistory FROM stream_pricehistory_raw "
                "ORDER BY rowid"
            ).fetchall()
        finally:
            con.close()

    async def go():
        bus, health, stop = MessageBus(), HealthRegistry(), asyncio.Event()
        daemon = capture.Daemon(bus, health, ["SPY"])
        writer = CaptureWriter(db, batch_rows=1, batch_sec=0.01)
        written = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))
        sweep = asyncio.create_task(
            capture.run_chains(
                daemon, tmp_path / "ed_console.db", lambda: client, stop, failures=writer
            )
        )
        deadline = asyncio.get_running_loop().time() + 30
        while len(rows()) < 5 and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.1)
        stop.set()
        await asyncio.gather(written, sweep)

    try:
        asyncio.run(go())
    finally:
        schwab.close()
    recorded = rows()[:5]
    assert [(ticker, series) for ticker, series, _n in recorded] == [
        ("SPY", "1m"),
        ("SPY", "1m60"),
        ("SPY", "5m"),
        ("SPY", "15m"),
        ("SPY", "30m"),
    ]
    for _t, series, pricehistory in recorded:
        assert json.loads(pricehistory) == HISTORY[("SPY", *_SERIES[series])]["body"], (
            f"{series}: recorded as sent"
        )


#: Schwab's answers that sent one candle time twice: SPY's 5-minute answer of 2026-12-01 02:30 CT
#: (11-30 15:55: lows 684.8166 and 733.12) and its 1-minute answer of 11-30 23:00 CT, each cut to
#: the candles around that time and one time sent twice alike
_TWICE = fixture_json("real_pricehistory_spy_candle_sent_twice_2026_12_01.json")["answers"]


def test_a_candle_time_schwab_sent_twice_is_one_candle_alike_and_unknown_when_they_differ(caplog):
    """A candle time Schwab sent twice is one candle when the two are alike, none when they differ.

    Real data (_TWICE). Two that differ are logged with their time, so a chart never draws SPY's
    15:55 low of 684.8166 that Schwab's later answers do not send (AGENTS.md rule 3).
    """
    for series, a in _TWICE.items():
        sent = a["body"]["candles"]
        differ, same = a["sent_twice_differ"], a["sent_twice_same"]
        now = datetime.fromtimestamp(a["answered_utc"], ET)
        bar_store._bars.pop("SPY", None)
        bar_store._series.pop(("SPY", series), None)
        try:
            with caplog.at_level(logging.WARNING, logger="ed_server"):
                _held("SPY", series, now, sent)
            held = (
                bar_store.bars_1m("SPY", bar_store.BARS_KEPT)
                if series == "1m"
                else bar_store.series("SPY", series)
            )
        finally:
            bar_store._bars.pop("SPY", None)
            bar_store._series.pop(("SPY", series), None)
        times = [b.bar_start_ts for b in held]
        assert differ / 1000 not in times, f"{series}: neither copy of a time sent two ways"
        assert times.count(same / 1000) == 1, f"{series}: two copies alike are one candle"
        copies: dict[float, set[str]] = {}
        for c in sent:
            copies.setdefault(c["datetime"] / 1000, set()).add(json.dumps(c, sort_keys=True))
        assert sorted(times) == sorted(t for t, alike in copies.items() if len(alike) == 1)
        assert any("sent twice with different values" in r.getMessage() for r in caplog.records)
        caplog.clear()
