"""The leveraged funds' trade is sized against the index future's close (operator 2026-12-25).

The funds rebalance in futures and swaps, so their dollars by the close are said as a share of
what the index future normally trades in a stock session's last 30 minutes. On Schwab's own
answers (tests/fixtures/real_index_futures_closes_2026_12_25.json: its /pricehistory 1-minute
candles for /ES, /NQ and /RTY, the 60 minutes the capture holds to each stock session's close, and
the first LEVELONE_FUTURES item its stream sent of each future, with the contract's multiplier),
through the real code.
"""

from __future__ import annotations

import logging
import statistics
import threading
from datetime import datetime

import pytest

import server
from app.market_data.schwab.streaming import capture
from calc.micro_structure import Candle
from calc.obligations import closing_dollars, funds_share, into_close
from feed.chain_sweep import FUTURES_SERIES, ChainSweep, price_history_message
from instrument_identity import INDEX_FUTURE_OF, INDEX_FUTURES
from push import confluence
from state import bar_store, futures_store
from stream_spine import CaptureWriter, HealthRegistry, MessageBus
from tests.schwab_rest_standin import PRICEHISTORY, LocalSchwab
from tests.shared_helpers import et_ts, fixture_json
from time_et import ET, et_date, sessions

_SENT = fixture_json("real_index_futures_closes_2026_12_25.json")
#: each future's /pricehistory answer as Schwab sent it
ANSWERS = {a["symbol"]: a["body"] for a in _SENT["answers"]}
#: each future's FUTURE_MULTIPLIER as the stream's first item of it carried it
SENT_MULTIPLIER = {i["key"]: i["content"]["FUTURE_MULTIPLIER"] for i in _SENT["level_one_futures"]}
#: the holiday after the candles: no stock session is open
CHRISTMAS = datetime(2026, 12, 25, 12, 0, tzinfo=ET)


@pytest.fixture
def futures_held():
    """Schwab's futures items and candles held as the program holds them, forgotten after."""
    for item in _SENT["level_one_futures"]:
        futures_store.take(item["key"], item["content"])
    for future, body in ANSWERS.items():
        server._write_streamed_bars(
            [price_history_message(future, FUTURES_SERIES, body, CHRISTMAS.timestamp())],
            CHRISTMAS,
        )
    yield
    futures_store.forget()  # the bars: tests/conftest.py clears them before each test


def _last_half_hours(future: str) -> dict[str, float]:
    """Each stock session's last 30 minutes of `future`: its contracts at each candle's close."""
    by_day: dict[str, float] = {}
    for c in ANSWERS[future]["candles"]:
        at = datetime.fromtimestamp(c["datetime"] / 1000, ET)
        day = sessions()[et_date(at).isoformat()]
        left = (day.regular_hours[-1][1] - at).total_seconds()
        if 0 < left <= 30 * 60:
            key = et_date(at).isoformat()
            by_day[key] = by_day.get(key, 0.0) + c["volume"] * c["close"]
    return by_day


@pytest.mark.usefixtures("futures_held")
def test_schwab_sent_each_futures_multiplier_and_it_is_held_as_sent():
    """The stream's LEVELONE_FUTURES items of 2026-12-25: 50, 20 and 50 dollars a point."""
    assert SENT_MULTIPLIER == {"/ES": 50, "/NQ": 20, "/RTY": 50}
    assert {f: futures_store.multiplier(f) for f in INDEX_FUTURES} == SENT_MULTIPLIER
    futures_store.take("/ES", {"key": "/ES", "LAST_PRICE": 7490.25})  # a change without one
    assert futures_store.multiplier("/ES") == 50
    assert futures_store.multiplier("/YM") is None  # never sent: not known


@pytest.mark.usefixtures("futures_held")
def test_a_futures_normal_close_is_the_median_of_its_last_half_hours_in_dollars():
    """Each ticker's future, its seven sessions of Schwab's candles, the half day's own close."""
    for tk, future in INDEX_FUTURE_OF.items():
        halves = _last_half_hours(future)
        assert len(halves) == 7 and "2026-12-24" in halves  # 12:30 to 13:00 ET that day
        expected = statistics.median(halves.values()) * SENT_MULTIPLIER[future]
        assert confluence._future_close(tk, CHRISTMAS) == (future, pytest.approx(expected))
    assert confluence._future_close("TSLA", CHRISTMAS) == (None, None)  # no index future
    futures_store.forget()  # the multiplier not sent: the dollars are not known
    assert confluence._future_close("QQQ", CHRISTMAS) == ("/NQ", None)


@pytest.mark.usefixtures("futures_held")
def test_the_funds_trade_is_said_as_a_share_of_the_futures_normal_close():
    """The Nasdaq-100 funds' 2,585M dollars on a 1% day (measured 2026-12-25) against /NQ."""
    future, closing = confluence._future_close("QQQ", CHRISTMAS)
    points = closing_dollars(
        [
            Candle(c["datetime"] / 1000, c["open"], c["high"], c["low"], c["close"], c["volume"])
            for c in ANSWERS["/NQ"]["candles"]
        ],
        sessions(),
        CHRISTMAS,
    )
    assert points is not None and closing is not None
    assert closing == pytest.approx(points * SENT_MULTIPLIER["/NQ"])
    share, said = funds_share(2.585e9, future, closing)
    assert share == pytest.approx(100 * 2.585e9 / closing)
    assert said is not None and said.endswith("the median of recent sessions)")
    assert "/NQ normally trades in a session's last 30 minutes" in said
    sell = funds_share(-2.585e9, future, closing)  # a sale is the same share
    assert sell == (share, said)
    line = into_close(True, 1.0, (2.585e9, None), (future, closing))
    assert (line["into_funds_share"], line["into_funds_share_text"]) == (share, said)
    # not known without the funds' trade, the future, or its close: nothing is said
    for due, fut, close in (
        (None, future, closing),
        (2.585e9, None, None),
        (2.585e9, future, None),
    ):
        assert funds_share(due, fut, close) == (None, None)
    assert into_close(True, 1.0, (2.585e9, None))["into_funds_share_text"] is None


@pytest.mark.usefixtures("futures_held")
def test_a_futures_candles_are_kept_and_no_level_is_built_of_them(caplog):
    """The bar writer keeps a future's history; it builds no price level and tells no page."""
    assert len(bar_store.bars_1m("/NQ", bar_store.BARS_KEPT)) == len(ANSWERS["/NQ"]["candles"])
    with caplog.at_level(logging.WARNING):
        server._write_streamed_bars(
            [price_history_message("/NQ", FUTURES_SERIES, ANSWERS["/NQ"], CHRISTMAS.timestamp())],
            CHRISTMAS,
        )
    assert [r.getMessage() for r in caplog.records] == []


def test_the_sweep_asks_each_futures_minute_candles_once_an_et_date(tmp_path):
    """One /pricehistory request a future (day, 10, minute, 1), published as sent, once a date."""
    schwab = LocalSchwab()
    published: list = []
    clock = {"now": et_ts("2026-12-28 09:05")}
    daemon = capture.Daemon(MessageBus(), HealthRegistry(), ["SPY"])
    sweep = ChainSweep(
        tmp_path / "ed_console.db",
        ["SPY"],
        lambda topic, msg: published.append((topic, msg)),
        clock=lambda: clock["now"],
        failures=CaptureWriter(tmp_path / "stream_capture.db"),
        streamed=daemon.option_record,
    )
    client = schwab.client(tmp_path)
    try:
        sweep.fetch_futures(lambda: client, threading.Event())
        sweep.fetch_futures(lambda: client, threading.Event())  # the same date: not asked again
        asked = schwab.asked(PRICEHISTORY)
        clock["now"] = et_ts("2026-12-29 09:05")
        sweep.fetch_futures(lambda: client, threading.Event())
        next_day = schwab.asked(PRICEHISTORY)[len(asked) :]
    finally:
        schwab.close()
    assert [
        (q["symbol"], q["periodType"], q["period"], q["frequencyType"], q["frequency"])
        for q in asked
    ] == [(f, "day", "10", "minute", "1") for f in INDEX_FUTURES]
    assert [q["symbol"] for q in next_day] == list(INDEX_FUTURES)
    assert [topic for topic, _msg in published[:3]] == [
        f"pricehistory.{f}.{FUTURES_SERIES}" for f in INDEX_FUTURES
    ]
    assert published[1][1]["pricehistory"] == ANSWERS["/NQ"]  # Schwab's answer, whole
