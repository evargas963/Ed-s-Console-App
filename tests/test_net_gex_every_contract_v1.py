"""Net GEX at spot sums every contract Schwab sent a gamma for, and says which it left out.

AGENTS.md rule 5 (calculations use every contract) and Standard of care 7 (anything left out is
counted and shown). Net GEX at spot is the sum, over every contract with a gamma from Schwab, of
(+1 call, -1 put) x gamma x open interest x multiplier x spot^2 x 0.01 (docs/SOURCES.md
flashalpha-gex-formula); it is not known only when no contract has one. The contracts with open
interest and no gamma are counted, with their open interest, in one sentence the program serves
beside it.

Real data: NFLX's captured chain of 2026-10-07 (tests/real_chains.py NFLX), where Schwab sent
-999 for the Greeks of 8 contracts with open interest. The expected sum is worked out here from
the raw chain, outside the program.
"""

from __future__ import annotations

import math

from calc.terrain_engine import compute_terrain
from option_contract import read_chain
from tests.real_chains import NFLX
from time_et import sessions

#: Schwab's code for "no value" (docs/schwab/schwab_market_data_api_spec.pdf, the chain's Greeks)
NO_VALUE = -999.0


def _sent(v) -> bool:
    return isinstance(v, (int, float)) and v != NO_VALUE and math.isfinite(v)


def _gamma(c: dict) -> float | None:
    """The contract's gamma, or None: not sent, or sent beside a volatility of -999 (no value).

    Schwab's -999 on the contract's volatility leaves every Greek of it without a value
    (tests/test_canonical_gex_input_validity_v1.py).
    """
    g = c.get("gamma")
    return g if _sent(g) and c.get("volatility") != NO_VALUE else None


def _expected(chain: list[dict], spot: float) -> tuple[float, int, float]:
    """Return (net GEX at spot, contracts left out, their open interest) from the raw chain."""
    total = 0.0
    left_out = 0
    left_out_oi = 0.0
    for c in chain:
        oi, mult, gamma = c.get("openInterest"), c.get("multiplier"), _gamma(c)
        if not (_sent(oi) and _sent(mult)):
            continue
        if gamma is None:
            if oi > 0:
                left_out += 1
                left_out_oi += oi
            continue
        sign = 1.0 if c["putCall"] == "CALL" else -1.0
        total += sign * gamma * oi * mult * spot * spot * 0.01
    return total, left_out, left_out_oi


def test_net_gex_sums_every_contract_with_a_gamma_and_says_what_it_left_out():
    total, left_out, left_out_oi = _expected(NFLX.chain, NFLX.spot)
    assert (left_out, left_out_oi) == (8, 1921.0)
    snap = compute_terrain(
        NFLX.ticker, read_chain(NFLX.chain), NFLX.spot, now=NFLX.now, sessions=sessions()
    )
    assert snap.net_gex_at_spot is not None
    assert math.isclose(snap.net_gex_at_spot, total, rel_tol=1e-12), (snap.net_gex_at_spot, total)
    assert round(snap.net_gex_at_spot) == 2_757_063
    said = (
        "Net GEX at spot leaves out 8 contracts with open interest and no gamma from Schwab "
        "(open interest 1,921)."
    )
    assert snap.net_gex_left_out == said
    served = snap.to_dict()
    assert served["net_gex_left_out"] == said
    assert served["net_gex_at_spot"] == snap.net_gex_at_spot


def test_net_gex_is_not_known_only_when_no_contract_has_a_gamma():
    """INDUCED: NFLX's chain with every gamma removed; then with one contract's gamma kept."""
    none = [{**c, "gamma": NO_VALUE} for c in NFLX.chain]
    snap = compute_terrain(
        NFLX.ticker, read_chain(none), NFLX.spot, now=NFLX.now, sessions=sessions()
    )
    assert snap.net_gex_at_spot is None
    assert snap.to_dict()["net_gex_at_spot_text"] is None
    priced = next(c for c in NFLX.chain if _gamma(c) is not None and c["openInterest"] > 0)
    one = [priced if c is priced else {**c, "gamma": NO_VALUE} for c in NFLX.chain]
    total, _left_out, _oi = _expected(one, NFLX.spot)
    snap = compute_terrain(
        NFLX.ticker, read_chain(one), NFLX.spot, now=NFLX.now, sessions=sessions()
    )
    assert snap.net_gex_at_spot is not None
    assert math.isclose(snap.net_gex_at_spot, total, rel_tol=1e-12)


def test_a_chain_with_every_gamma_says_nothing_is_left_out():
    """NFLX's chain without the 8 contracts that have no gamma: nothing left out, no sentence."""
    kept = [c for c in NFLX.chain if _gamma(c) is not None or not c["openInterest"]]
    total, left_out, _oi = _expected(kept, NFLX.spot)
    assert left_out == 0
    snap = compute_terrain(
        NFLX.ticker, read_chain(kept), NFLX.spot, now=NFLX.now, sessions=sessions()
    )
    assert snap.net_gex_left_out is None
    assert snap.net_gex_at_spot is not None
    assert math.isclose(snap.net_gex_at_spot, total, rel_tol=1e-12)
