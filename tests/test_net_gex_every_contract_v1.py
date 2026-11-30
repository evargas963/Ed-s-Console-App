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

import json
import math
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from calc.terrain_engine import compute_terrain
from option_contract import read_chain
from tests.real_chains import NFLX
from time_et import ET, sessions

#: AMZN's whole chain of 2026-10-29, where Schwab sent volatility -999 for 71 contracts with open
#: interest at the strikes 232.5 to 245
_FX = Path(__file__).resolve().parent / "fixtures"
_AMZN = json.loads((_FX / "real_amzn_full_chain_2026_10_29.json").read_text(encoding="utf-8"))
#: the AMZN strikes holding a contract with volatility -999: each holds others with a value but
#: 237.5 and 242.5, where no contract with open interest has one
_AMZN_STRIKES = (232.5, 235.0, 237.5, 240.0, 242.5, 245.0)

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


def _amzn_terrain(chain: list[dict]):
    now = datetime.fromtimestamp(_AMZN["ts_utc"], ET)
    return compute_terrain(
        "AMZN", read_chain(chain), float(_AMZN["spot"]), now=now, sessions=sessions()
    )


def _net_by_strike(
    chain: list[dict], term: Callable[[dict], float | None], put_sign: float
) -> dict[float, float | None]:
    """Each strike's net of `term`, call + put_sign x put, over its contracts with one.

    A contract with open interest 0 adds nothing; a strike is None when no contract with open
    interest above 0 has the term and one does not.
    """
    sums: dict[float, float] = {}
    carried: set[float] = set()
    lacking: set[float] = set()
    for c in chain:
        k, oi, value = c["strikePrice"], c["openInterest"], term(c)
        if value is None:
            if oi > 0:
                lacking.add(k)
            continue
        if oi > 0:
            carried.add(k)
        sign = 1.0 if c["putCall"] == "CALL" else put_sign
        sums[k] = sums.get(k, 0) + sign * value
    return {k: sums[k] if k in carried else None for k in carried | lacking}


def _gex(c: dict) -> float | None:
    g, spot = _gamma(c), float(_AMZN["spot"])
    return None if g is None else g * c["openInterest"] * c["multiplier"] * spot * spot * 0.01


def _dex(c: dict) -> float | None:
    d = c.get("delta")
    if not _sent(d) or c.get("volatility") == NO_VALUE:
        return None
    return d * c["openInterest"] * c["multiplier"] * float(_AMZN["spot"])


def test_each_strike_sums_every_contract_with_a_gamma_or_a_delta():
    """AMZN 2026-10-29: a strike holding contracts with volatility -999 sums the others.

    Each strike's net GEX and net DEX is the sum over its contracts with the value (AGENTS.md rule
    5: every contract used), worked out here from the raw chain; "-" only where no contract with
    open interest has one (237.5, 242.5), and the strikes' net GEX adds to net GEX at spot.
    """
    snap = _amzn_terrain(_AMZN["chain"])
    gex = {r.strike: r.value for r in snap.per_strike["gex"]}
    dex = {r.strike: r.value for r in snap.per_strike["dex"]}
    want_gex = _net_by_strike(_AMZN["chain"], _gex, -1.0)
    want_dex = _net_by_strike(_AMZN["chain"], _dex, 1.0)
    assert [want_gex[k] is None for k in _AMZN_STRIKES] == [False, False, True, False, True, False]
    for k in _AMZN_STRIKES:
        assert (gex[k] is None) == (want_gex[k] is None), k
        assert gex[k] is None or math.isclose(gex[k], want_gex[k], rel_tol=1e-9), k
        assert (dex[k] is None) == (want_dex[k] is None), k
        assert dex[k] is None or math.isclose(dex[k], want_dex[k], rel_tol=1e-9), k
    assert snap.net_gex_at_spot is not None
    summed = sum(v for v in gex.values() if v is not None)
    assert math.isclose(summed, snap.net_gex_at_spot, rel_tol=1e-9)
    assert round(summed) == 134_256_261


def test_a_strike_s_vanna_and_charm_are_those_of_its_contracts_with_one():
    """AMZN 2026-10-29: a strike's vanna and charm are the same with the -999 contracts left out.

    A contract with volatility -999 cannot be priced, so it adds nothing to a strike's vanna or
    charm and does not blank it; a strike where no contract with open interest can be priced is
    "-".
    """
    full = _amzn_terrain(_AMZN["chain"])
    alone = _amzn_terrain([c for c in _AMZN["chain"] if c.get("volatility") != NO_VALUE])
    for key in ("vanna", "charm"):
        rows = {r.strike: r.value for r in full.per_strike[key]}
        want = {r.strike: r.value for r in alone.per_strike[key]}
        for k in (232.5, 235.0, 240.0, 245.0):
            assert rows[k] is not None and want[k] is not None, (key, k)
            assert math.isclose(rows[k], want[k], rel_tol=1e-12), (key, k)
        assert (rows[237.5], rows[242.5]) == (None, None), key
