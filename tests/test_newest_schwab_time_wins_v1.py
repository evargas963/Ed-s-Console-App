"""Of two values for one thing, the one Schwab timed newest is used (operator, message 586).

Real data: Schwab's two /quotes answers for the same 68 QQQ contracts on 2026-11-20, the second
quoted by Schwab 250 s after the first (each contract's quoteTime), and Schwab's daily SPY candles
of 2026-10-07. The order they reach the program in is induced (INDUCED: an answer delayed in
transit arrives after a newer one); every value and every time in them is Schwab's as sent.
"""

import json
from dataclasses import replace
from pathlib import Path

import pytest

import app.options.order_flow.state as ofls
from calc.math_exposure_core import overlay_sources
from calc.micro_structure import Candle
from option_contract import (
    NO_TOP,
    QUOTE_TIMES,
    Received,
    Streamed,
    StreamedGreeks,
    newest_time,
)
from state import bar_store

_FIXTURES = Path(__file__).parent / "fixtures"
_FIRST, _SECOND = json.loads(
    (_FIXTURES / "real_qqq_quotes_two_passes_2026_11_20.json").read_text(encoding="utf-8")
)["answers"]
_SYMBOL = "QQQ   290119P00805000"


def _quotes(answer: dict) -> dict:
    """Return a recorded answer as the sweep hands it on: symbol -> Schwab's `quote`."""
    return {sym: entry["quote"] for sym, entry in answer["answer"].items()}


@pytest.fixture(autouse=True)
def _no_quotes_held():
    ofls._REST_QUOTES.clear()
    yield
    ofls._REST_QUOTES.clear()


def test_an_older_quote_arriving_later_never_replaces_the_newer_one():
    """Schwab's second quote (bid 178.5) stands when the first (bid 179.0) arrives after it."""
    ofls.push_rest_quotes(_quotes(_SECOND))
    ofls.push_rest_quotes(_quotes(_FIRST))  # INDUCED: delayed, arrives last
    held = ofls.rest_quotes(_SECOND["answer"])
    assert len(held) == 68
    for sym, (at, values) in held.items():
        quote = _SECOND["answer"][sym]["quote"]
        assert at == newest_time(quote, QUOTE_TIMES)  # Schwab's time, never our receipt
        assert values["bidPrice"] == quote["bidPrice"]
    assert held[_SYMBOL][1]["bidPrice"] == 178.5


def _streamed_at(at: float) -> Streamed:
    """Return the contract's streamed record, its gamma sent at `at` (INDUCED: the time)."""
    return Streamed(NO_TOP, StreamedGreeks(GAMMA=Received(0.00139, at)))


def test_the_stream_and_a_quote_give_the_one_schwab_timed_newest():
    """A streamed record older than Schwab's quote loses to it; a newer one wins (message 586)."""
    ofls.push_rest_quotes({_SYMBOL: _SECOND["answer"][_SYMBOL]["quote"]})
    quoted = ofls.rest_quotes([_SYMBOL])
    at = quoted[_SYMBOL][0]
    assert at == _SECOND["answer"][_SYMBOL]["quote"]["quoteTime"] / 1000
    older = overlay_sources([_SYMBOL], {_SYMBOL: _streamed_at(at - 60)}, {_SYMBOL}, quoted)
    assert older[_SYMBOL] is quoted[_SYMBOL]
    newer = {_SYMBOL: _streamed_at(at + 1)}
    assert overlay_sources([_SYMBOL], newer, {_SYMBOL}, quoted)[_SYMBOL] is newer[_SYMBOL]
    tie = {_SYMBOL: _streamed_at(at)}  # the pushed field is the producer on a tie (rule 3)
    assert overlay_sources([_SYMBOL], tie, {_SYMBOL}, quoted)[_SYMBOL] is tie[_SYMBOL]


def test_an_older_price_history_answer_never_replaces_a_newer_one():
    """Schwab's daily candles: an answer ending a day earlier, arriving later, is not held."""
    answers = json.loads(
        (_FIXTURES / "real_pricehistory_spy_tsla_2026_10_07.json").read_text(encoding="utf-8")
    )["answers"]
    sent = next(a for a in answers if a["symbol"] == "SPY" and a["series"] == "1d")
    candles = [
        Candle(c["datetime"] / 1000, c["open"], c["high"], c["low"], c["close"], c["volume"])
        for c in sent["body"]["candles"]
    ]
    key = ("SPY", "1d")
    try:
        assert bar_store.put_series(*key, candles)
        earlier = candles[:-1]  # INDUCED: the same answer a day shorter, arriving after it
        assert not bar_store.put_series(*key, earlier)
        assert bar_store._series[key] == candles
        assert bar_store.put_series(*key, [*candles[:-1], replace(candles[-1], CLOSE_PRICE=1.0)])
    finally:
        bar_store._series.pop(key, None)
