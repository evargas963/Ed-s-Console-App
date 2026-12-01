"""The Key Delta Strike through the terrain, on six captured chains.

A strike with one side's delta not known has no total, as total_gex_dollars_at_strike leaves one
with a side's gamma not known.
"""

from __future__ import annotations

import pytest

from calc.math_exposure_core import bucket_metric_abs, compute_exposures_by_strike
from calc.terrain_engine import compute_terrain
from option_contract import read_chain
from tests.real_chains import CRWD, MRVL, NFLX, SPY_0DTE, SPY_CLOSE, TSLA
from time_et import sessions


@pytest.mark.parametrize(
    "held", [CRWD, MRVL, NFLX, SPY_0DTE, SPY_CLOSE, TSLA], ids=lambda h: h.ticker
)
def test_a_strike_with_one_sides_delta_not_known_is_not_the_key_delta_strike(held):
    """Induced test condition: Schwab's no-value code on the smaller side's delta at the key strike.

    The delta of the smaller side at the chain's key strike, its gamma and volatility as sent.
    No captured chain holds that alone.
    """
    records = read_chain(held.chain)
    answers = sessions()
    key = compute_terrain(
        held.ticker, records, held.spot, now=held.now, sessions=answers
    ).key_delta_strike
    assert key is not None, held.ticker
    book, _ = compute_exposures_by_strike(records, spot=held.spot, now=held.now, sessions=answers)
    calls = bucket_metric_abs(book[key], "call_dex_dollars")
    puts = bucket_metric_abs(book[key], "put_dex_dollars")
    assert calls is not None and puts is not None, "the key strike's dex is known on both sides"
    side = "CALL" if calls < puts else "PUT"
    chain = [
        dict(c, delta=-999.0) if c["strikePrice"] == key and c["putCall"] == side else c
        for c in held.chain
    ]
    after = compute_terrain(
        held.ticker, read_chain(chain), held.spot, now=held.now, sessions=answers
    ).key_delta_strike
    assert after is not None and after != key
