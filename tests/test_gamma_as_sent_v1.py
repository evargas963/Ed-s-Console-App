"""One gamma source: the regime's gamma at spot is Schwab's gamma as sent.

It is summed over the same book the walls use (2026-09-27: it was a recomputed gamma, and on
Friday's SPY chain the two disagreed in sign). The chain's rate and dividend travel with each
contract as sent; the option stream keeps IV beside the gamma it overlays.
"""

from __future__ import annotations

import pytest

from app.options.order_flow.state import streamed_record
from calc.math_exposure_core import bucket_metric, compute_exposures_by_strike
from calc.terrain_engine import FLIP_CURVE_DISAGREES, compute_terrain, flip_note
from feed.schwab_client import flatten_chain_contracts
from option_contract import Received, read_chain
from stream_spine import MessageBus
from tests.feed_live_helper import on_the_bus
from tests.real_chains import CRWD, SPY_0DTE, SPY_FULL
from time_et import sessions


def test_gamma_at_spot_is_schwabs_gamma_summed_over_the_book():
    """SPY's same-day chain of 2026-10-07 12:32 ET, valued at its capture (tests/real_chains.py)."""
    chain, spot, now = read_chain(SPY_0DTE.chain), SPY_0DTE.spot, SPY_0DTE.now
    held = sessions()
    snap = compute_terrain("SPY", chain, spot, now=now, sessions=held)
    per, _ = compute_exposures_by_strike(chain, spot=spot, now=now, sessions=held)
    schwab = sum(v for b in per.values() if (v := bucket_metric(b, "net_gex_1pct")) is not None)
    assert snap.net_gex_at_spot == pytest.approx(schwab, rel=1e-9)
    assert snap.flip_note is None, "the flip's own curve has that gamma's sign at the price"


def test_each_contract_carries_the_chains_rate_and_dividend_as_sent():
    payload = {
        "interestRate": 4.07,
        "dividendYield": 0.979,
        "callExpDateMap": {"2030-01-18:30": {"100.0": [{"symbol": "X", "putCall": "CALL"}]}},
        "putExpDateMap": {},
    }
    (ct,) = flatten_chain_contracts(payload)
    assert ct["interestRate"] == 4.07 and ct["dividendYield"] == 0.979


def test_the_option_stream_keeps_iv_beside_gamma():
    sym = "SPY   301231C00700000"
    sent = {"key": sym, "GAMMA": 0.01, "VOLATILITY": 18.5}
    # Schwab sent it at 1000 s, and it reached us 0.6 s later: its time is Schwab's
    bus = MessageBus()
    g = streamed_record(on_the_bus(bus, "LEVELONE_OPTIONS", sent, 1000.6, 1_000_000)).greeks_sent
    assert g.GAMMA.sent_value == 0.01 and Received(18.5, 1000.0) == g.VOLATILITY


def test_a_flip_whose_curve_disagrees_with_schwab_says_so():
    """The flip's note is served with the levels, where a page draws it beside the flip.

    Failure this catches (2026-11-13): the note was added only to sentences no page read, so
    it never reached a screen. SPY's full chain (tests/real_chains.py): the curve's sign at
    its price differs from Schwab's gamma, so the note is served; CRWD's agree, so none is.
    """
    held = sessions()
    spy = compute_terrain(
        "SPY", read_chain(SPY_FULL.chain), SPY_FULL.spot, now=SPY_FULL.now, sessions=held
    )
    assert spy.flip_note == spy.to_dict()["flip_note"] == FLIP_CURVE_DISAGREES
    crwd = compute_terrain("CRWD", read_chain(CRWD.chain), CRWD.spot, now=CRWD.now, sessions=held)
    assert crwd.flip_note is None


def test_a_gamma_of_exactly_zero_has_no_sign_to_disagree_with():
    """INDUCED: Schwab's gamma at the price exactly 0, the curve's either sign, and the reverse.

    A 0 has no sign, so it neither agrees nor disagrees: no note, whichever side the other is on
    (register audit, task 3 row 10); signs that do differ still say so.
    """
    for gamma, curve in ((0.0, 1.0), (0.0, -1.0), (1.0, 0.0), (-1.0, 0.0)):
        assert flip_note(gamma, curve) is None, (gamma, curve)
    assert flip_note(-1.0, 1.0) == flip_note(1.0, -1.0) == FLIP_CURVE_DISAGREES
