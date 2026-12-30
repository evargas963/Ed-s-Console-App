"""The expected move: the at-the-money straddle's close around the prior day's close.

Run on Schwab's own data (tests/fixtures/real_spy_qqq_expected_move_2026_12_15.json): each
ticker's 2026-12-14 daily candle, its /chains answer of the 2026-12-15 expiry (which names the
contracts, read by option_contract.read_chain) and the LEVELONE_OPTIONS messages Schwab's stream
sent of the at-the-money call and put that carry CLOSE_PRICE, as recorded, taken in by the
console's own intake (streaming._ingest_pushed), unpatched. Expected values are the
definition's (calc.expected_move: the stream's CLOSE_PRICE of the call and the put at the strike
nearest the prior close, added), read off the fixture by hand. The stream sent each contract
three closes that night: Friday 12/11's at 17:30 CT (SPY 697 call 12.5, put 2.385), another at
19:05 CT (5.195, 2.935; put-call parity places it at 699.26, Monday's close was 697.43) and
Monday's at 02:58 CT (4.3047, 3.7799; QQQ 632: 5.1033, 5.0368), its digits as sent (/chains
rounds them to two decimals and moved its own at 06:30 CT).
"""

from __future__ import annotations

import json
import math
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pytest

from app.options.order_flow import state as of_state
from calc.expected_move import (
    NO_EXPIRY,
    NO_REALIZED,
    NOT_MARKED,
    NOT_OPENED,
    PRICED_ELSEWHERE,
    ExpectedMove,
    Straddle,
    day_move,
    expected_move,
    priced_elsewhere,
    straddle,
)
from calc.micro_structure import Candle
from calc.obligations import realized_move, realized_volatility
from feed.schwab_client import flatten_chain_contracts
from option_contract import OptionContract, read_chain, streamed_top
from push import confluence as push_confluence
from stream_spine import verbatim_msg
from tests.feed_live_helper import forget_streamed, pushed
from time_et import ET, sessions

FIXTURE = Path(__file__).parent / "fixtures" / "real_spy_qqq_expected_move_2026_12_15.json"
SESSION = date(2026, 12, 15)
#: receive times, seconds since the epoch: Mon 12-14 18:00 CT (Friday's closes held), 20:00 CT
#: (the 19:05 closes held) and Tue 12-15 07:00 CT (Monday's, sent at 02:58 CT)
FRIDAYS, AT_19_05, AFTER_ROLL = 1797292800.0, 1797300000.0, 1797339600.0


def _ticker(tk: str) -> dict[str, Any]:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))["tickers"][tk]


def _by_expiry(answer: dict[str, Any]) -> dict[str | None, list[OptionContract]]:
    out: dict[str | None, list[OptionContract]] = defaultdict(list)
    for c in read_chain(flatten_chain_contracts(answer)):
        out[c.expirationDate].append(c)
    return dict(out)


def _prior_close(tk: str) -> float:
    return _ticker(tk)["daily_candle_2026_12_14"]["close"]


def _straddle(tk: str) -> Straddle:
    at = straddle(_by_expiry(_ticker(tk)["chain"]), _prior_close(tk), SESSION)
    assert isinstance(at, Straddle)
    return at


def _moved(tk: str, until: float) -> ExpectedMove | str:
    """The expected move with the stream's messages received by `until` taken in."""
    at = _straddle(tk)
    of_state.clear_all_live_state()
    forget_streamed()
    try:
        for m in sorted(_ticker(tk)["stream"], key=lambda m: m["ts_recv"]):
            if m["ts_recv"] <= until:
                pushed(
                    f"optquote.{m['key']}",
                    verbatim_msg(
                        key=m["key"],
                        content=m["content"],
                        src="schwab_options_l1",
                        ts_recv=m["ts_recv"],
                        timestamp=m["timestamp"],
                    ),
                )
        sent = of_state.streamed_values(at.symbol)
        call, put = (
            sent[s].greeks_sent.CLOSE_PRICE.sent_value if s in sent else None for s in at.symbol
        )
    finally:
        of_state.clear_all_live_state()
        forget_streamed()
    return expected_move(at, call, put, _prior_close(tk))


@pytest.mark.parametrize(
    ("tk", "strike", "call", "put", "low", "high"),
    [
        ("SPY", 697.0, 4.3047, 3.7799, 697.43 - 8.0846, 697.43 + 8.0846),
        ("QQQ", 632.0, 5.1033, 5.0368, 631.80 - 10.1401, 631.80 + 10.1401),
    ],
)
def test_the_move_is_the_straddles_streamed_close_around_the_prior_close(
    tk: str, strike: float, call: float, put: float, low: float, high: float
) -> None:
    """The stream's closes of the session's expiry, at the strike nearest the prior close, added."""
    em = _moved(tk, AFTER_ROLL)
    assert isinstance(em, ExpectedMove)
    assert em.expirationDate.startswith("2026-12-15")
    assert (em.strikePrice, em.CLOSE_PRICE) == (strike, (call, put))
    assert em.expected_move == pytest.approx(call + put)
    assert (em.expected_move_low, em.expected_move_high) == (
        pytest.approx(low),
        pytest.approx(high),
    )


@pytest.mark.parametrize(
    ("tk", "until", "parity"),
    [
        ("SPY", FRIDAYS, "707.12"),
        ("SPY", AT_19_05, "699.26"),
        ("QQQ", FRIDAYS, "641.53"),
        ("QQQ", AT_19_05, "633.93"),
    ],
)
def test_closes_of_another_session_are_no_expected_move(tk: str, until: float, parity: str) -> None:
    """Before Schwab moves the options' closes to Monday's: none, and why.

    Put-call parity places those closes' own close more than half a strike width from Monday's.
    """
    em = _moved(tk, until)
    assert isinstance(em, str)
    assert f"put-call parity places their close at {parity}" in em


def test_a_straddle_with_no_streamed_close_is_no_expected_move() -> None:
    """Nothing streamed of the straddle: no move, and why, never a stand-in."""
    em = _moved("SPY", 0.0)
    assert em == "Schwab's stream has sent no close of the 12/15/2026 697 call and put"


def test_no_expiry_on_or_after_the_session_is_no_straddle() -> None:
    """A chain whose every expiry settled before the session holds no straddle."""
    chain = _by_expiry(_ticker("SPY")["chain"])
    assert straddle(chain, _prior_close("SPY"), date(2026, 12, 16)) == NO_EXPIRY


OPENING = Path(__file__).parent / "fixtures" / "real_spy_opening_straddle_2026_12_21.json"


def test_the_days_move_is_over_the_straddle_schwab_opened() -> None:
    """SPY 2026-12-21, 10:00 ET: Schwab's own opening prices, marks and bars, by the definition.

    The 731 call's and put's OPEN_PRICE (1.98 and 1.71, sent 2 seconds after the open), the 730
    call's and put's MARK before 10:00 and the realized move of Schwab's 30 one-minute bars,
    each through the program's own reader. Before the open Schwab sent an OPEN_PRICE of 0 for
    both: no opening price, and the reading is none and says why.
    """
    real = json.loads(OPENING.read_text(encoding="utf-8"))
    assert real["stock_open"]["content"]["OPEN_PRICE"] == 731.34
    candles = [
        Candle(c["datetime"] / 1000, c["open"], c["high"], c["low"], c["close"], c["volume"])
        for c in real["candles"]
    ]
    at = datetime(2026, 12, 21, 10, 0, tzinfo=ET)
    held = realized_volatility(candles, sessions(), at)
    assert held is not None
    realized = realized_move(730.0, held[0])["realized_move"]
    assert realized is not None
    opened, now, before = (
        tuple(streamed_top(real[part][side]["content"]) for side in "CP")
        for part in ("opening", "at_ten", "before_open")
    )
    first = Straddle("2026-12-21", 731.0, ("C", "P"), 1.0)
    here = Straddle("2026-12-21", 730.0, ("C", "P"), 1.0)
    got = day_move(
        realized,
        (first, (opened[0].OPEN_PRICE, opened[1].OPEN_PRICE)),
        (here, (now[0].MARK, now[1].MARK)),
    )
    assert got["opening_straddle"] == pytest.approx(1.98 + 1.71)
    assert got["straddle_now"] == pytest.approx(1.465 + 1.785)
    scale = math.sqrt(2.0 / math.pi)
    want = math.sqrt(realized**2 + (3.25 / scale) ** 2) / (3.69 / scale)
    assert got["day_move_ratio"] == pytest.approx(want, rel=1e-12)
    assert 1.0 < want < 1.1 and got["day_move_ratio_text"] == f"{want:.2f}"
    assert got["day_move_reason"] is None
    assert got["opening_straddle_said"] == f"{first.said} call 1.98 + put 1.71"
    # before the open: Schwab's OPEN_PRICE is 0 on both sides
    assert (before[0].OPEN_PRICE, before[1].OPEN_PRICE) == (0, 0)
    closed = day_move(realized, (first, (before[0].OPEN_PRICE, before[1].OPEN_PRICE)), NO_EXPIRY)
    assert closed["day_move_ratio"] is None and closed["opening_straddle"] is None
    assert closed["day_move_reason"] == NOT_OPENED.format(straddle=first.said)
    # each other missing part says why, in the order it is needed
    assert day_move(realized, NO_EXPIRY, NO_EXPIRY)["day_move_reason"] == NO_EXPIRY
    unmarked = day_move(realized, (first, (1.98, 1.71)), (here, (None, 1.785)))
    assert unmarked["day_move_reason"] == NOT_MARKED.format(straddle=here.said)
    assert (
        day_move(None, (first, (1.98, 1.71)), (here, (1.465, 1.785)))["day_move_reason"]
        == NO_REALIZED
    )


#: Schwab's recorded /chains answers of 2026-12-29 (ed.db rest_chains_raw, read that day):
#: the contracts' expirationDate, the strike nearest the underlyingPrice Schwab named and
#: its width, the mark of its call and put, and that underlyingPrice; received at 14:44:11
#: CT (SPY, expiring that day), 12:58:23 (SPY, two days out) and 15:03:59 ($SPX, four
#: minutes after its options stopped: the largest reading of the day off $VIX)
ON_THE_PRICE = [
    ("2026-12-29T21:00:00.000+00:00", 736.0, 1.0, (0.41, 0.25), 736.14),
    ("2026-12-31T21:00:00.000+00:00", 735.0, 1.0, (3.09, 2.41), 735.22),
    ("2026-12-29T21:00:00.000+00:00", 7395.0, 5.0, (0.03, 1.3), 7393.4),
]
#: $VIX's, received 12:55:58, 08:37:42 and 12:55:58 CT, then by hand their own price
#: K + C - P and its distance from the index in their expected moves, |own - price| x
#: sqrt(2 / pi) / (C + P): 0.39 x 0.7979 / 0.49, 0.45 x 0.7979 / 0.96, 1.62 x 0.7979 / 1.66
ON_ITS_FUTURE = [
    ("2026-12-30T21:00:00.000+00:00", 16.0, 1.0, (0.35, 0.14), 15.82, "16.21", "0.64"),
    ("2026-12-30T21:00:00.000+00:00", 15.0, 0.5, (0.94, 0.02), 15.47, "15.92", "0.37"),
    ("2027-01-06T21:00:00.000+00:00", 16.0, 1.0, (1.55, 0.11), 15.82, "17.44", "0.78"),
]


def test_options_priced_on_another_price_are_said_to_be_and_the_rest_are_not() -> None:
    """Schwab's marks of 2026-12-29: $VIX's options are on its future, the others on the price.

    Put-call parity (docs/SOURCES.md put-call-parity) places SPY's and $SPX's options within
    0.20 of their expected move of the price Schwab named, and $VIX's 0.37 to 0.78 of theirs
    above the index. INDUCED: each Straddle's symbols, which the rule does not read. What is
    not known (no straddle, a mark not sent, no price) is not said to be elsewhere.
    """
    for expiry, strike, width, marks, price in ON_THE_PRICE:
        at = Straddle(expiry, strike, ("call", "put"), width)
        assert priced_elsewhere((at, marks), price) is None
    for expiry, strike, width, marks, price, own, moves in ON_ITS_FUTURE:
        at = Straddle(expiry, strike, ("call", "put"), width)
        assert priced_elsewhere((at, marks), price) == PRICED_ELSEWHERE.format(
            straddle=at.said, own=own, price=f"{price:.2f}", moves=moves
        )
        assert priced_elsewhere((at, (marks[0], None)), price) is None
        assert priced_elsewhere((at, marks), None) is None
    assert priced_elsewhere(NO_EXPIRY, 15.82) is None


def test_the_panel_reads_the_straddle_from_what_the_stream_holds() -> None:
    """SPY 2026-12-21: Schwab's recorded messages through the intake, read as the panel reads them.

    The 731 and 730 calls' and puts' messages are Schwab's as the Recorder stored them, taken
    in as the console takes them. INDUCED: the chain's listing of the two strikes (their
    symbols are the messages' own keys): no chain of that day is captured. With the realized
    move of Schwab's bars, the day's move is the one the definition gives; a strike the
    stream has sent nothing of reads none on both sides.
    """
    real = json.loads(OPENING.read_text(encoding="utf-8"))
    parts = ("opening", "at_ten")
    chain: dict[str | None, list[OptionContract]] = {
        "2026-12-21T21:00:00.000+00:00": read_chain(
            {
                "symbol": real[part][side]["key"],
                "putCall": {"C": "CALL", "P": "PUT"}[side],
                "strikePrice": strike,
                "expirationDate": "2026-12-21T21:00:00.000+00:00",
                "nonStandard": False,
            }
            for part, strike in zip(parts, (731.0, 730.0), strict=True)
            for side in "CP"
        )
    }
    day = date(2026, 12, 21)
    of_state.clear_all_live_state()
    forget_streamed()
    try:
        none_yet = push_confluence._straddle_sent(chain, 731.34, day, lambda top: top.OPEN_PRICE)
        for m in (real[part][side] for part in parts for side in "CP"):
            pushed(
                f"optquote.{m['key']}",
                verbatim_msg(
                    key=m["key"],
                    content=m["content"],
                    src="schwab_options_l1",
                    ts_recv=m["ts_recv"],
                    timestamp=m["timestamp"],
                ),
            )
        opened = push_confluence._straddle_sent(chain, 731.34, day, lambda top: top.OPEN_PRICE)
        marked = push_confluence._straddle_sent(chain, 729.59, day, lambda top: top.MARK)
    finally:
        of_state.clear_all_live_state()
        forget_streamed()
    assert not isinstance(none_yet, str) and none_yet[1] == (None, None)
    assert not isinstance(opened, str) and not isinstance(marked, str)
    assert (opened[0].strikePrice, opened[1]) == (731.0, (1.98, 1.71))
    assert (marked[0].strikePrice, marked[1]) == (730.0, (1.465, 1.785))
    # SPY's options are priced on SPY: 730 + 1.465 - 1.785 is 729.68, 9 cents from the price,
    # 0.02 of their expected move; a straddle with no mark sent yet is not said to be elsewhere
    assert priced_elsewhere(marked, 729.59) is None
    assert priced_elsewhere(none_yet, 731.34) is None
    got = day_move(2.67, opened, marked)
    scale = math.sqrt(2.0 / math.pi)
    assert got["day_move_ratio"] == pytest.approx(
        math.sqrt(2.67**2 + (3.25 / scale) ** 2) / (3.69 / scale), rel=1e-12
    )
    assert got["day_move_ratio_text"] == "1.05"
    # no price: the reason, and no straddle
    assert push_confluence._straddle_sent(chain, None, day, lambda top: top.MARK) == (
        push_confluence.NO_STOCK_OPEN
    )
