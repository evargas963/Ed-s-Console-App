"""The expected move: the at-the-money straddle's close around the prior day's close.

Run on Schwab's own answers (tests/fixtures/real_spy_qqq_expected_move_2026_12_15.json): each
ticker's 2026-12-14 daily candle and its /chains answers of the 2026-12-15 expiry, read by the
one reader of a contract (option_contract.read_contract), unpatched. Expected values are the
definition's (calc.expected_move: Schwab's closePrice of the call and the put at the strike
nearest the prior close, added), read off the fixture by hand: SPY's 697 call closed 4.30 and
put 3.78; QQQ's 632 call 5.10 and put 5.04.
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from calc.expected_move import ExpectedMove, expected_move
from feed.schwab_client import flatten_chain_contracts
from option_contract import OptionContract, read_chain

FIXTURE = Path(__file__).parent / "fixtures" / "real_spy_qqq_expected_move_2026_12_15.json"
SESSION = date(2026, 12, 15)


def _ticker(tk: str) -> dict[str, Any]:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))["tickers"][tk]


def _by_expiry(answer: dict[str, Any]) -> dict[str | None, list[OptionContract]]:
    out: dict[str | None, list[OptionContract]] = defaultdict(list)
    for c in read_chain(flatten_chain_contracts(answer)):
        out[c.expirationDate].append(c)
    return dict(out)


def _moved(tk: str, when: str) -> ExpectedMove | str:
    t = _ticker(tk)
    close = t["daily_candle_2026_12_14"]["close"]
    return expected_move(_by_expiry(t["chains"][when]["chain"]), close, SESSION)


@pytest.mark.parametrize(
    ("tk", "strike", "call", "put", "low", "high"),
    [
        ("SPY", 697.0, 4.30, 3.78, 697.43 - 8.08, 697.43 + 8.08),
        ("QQQ", 632.0, 5.10, 5.04, 631.80 - 10.14, 631.80 + 10.14),
    ],
)
def test_the_move_is_the_straddles_close_around_the_prior_close(
    tk: str, strike: float, call: float, put: float, low: float, high: float
) -> None:
    """Schwab's closes of the session's expiry, at the strike nearest the prior close, added."""
    em = _moved(tk, "after_roll")
    assert isinstance(em, ExpectedMove)
    assert em.expirationDate.startswith("2026-12-15")
    assert (em.strikePrice, em.call_close, em.put_close) == (strike, call, put)
    assert em.expected_move == pytest.approx(call + put)
    assert (em.expected_move_low, em.expected_move_high) == (
        pytest.approx(low),
        pytest.approx(high),
    )


@pytest.mark.parametrize("tk", ["SPY", "QQQ"])
def test_closes_of_another_day_are_no_expected_move(tk: str) -> None:
    """Before Schwab moves the options' closes (Friday's, beside Monday's close): none, and why.

    Put-call parity places those closes' own close about 10 points from Monday's.
    """
    em = _moved(tk, "before_roll")
    assert isinstance(em, str)
    assert "put-call parity places their close at" in em


def test_no_expiry_on_or_after_the_session_is_no_expected_move() -> None:
    """A chain whose every expiry settled before the session holds no expected move."""
    t = _ticker("SPY")
    close = t["daily_candle_2026_12_14"]["close"]
    em = expected_move(_by_expiry(t["chains"]["after_roll"]["chain"]), close, date(2026, 12, 16))
    assert em == "no expiry settling on or after this session is in the chain"


def test_read_contract_reads_schwabs_close_as_sent() -> None:
    """The one reader of a contract keeps its closePrice as /chains sent it."""
    answer = _ticker("SPY")["chains"]["after_roll"]["chain"]
    by_symbol = {c.symbol: c for c in read_chain(flatten_chain_contracts(answer))}
    sent = answer["callExpDateMap"]["2026-12-15:0"]["697.0"][0]
    assert by_symbol[sent["symbol"]].closePrice == sent["closePrice"] == 4.30
