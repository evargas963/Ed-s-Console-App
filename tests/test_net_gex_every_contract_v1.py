"""Every sum of a Greek uses every contract with the value, and says which it left out.

AGENTS.md rule 5 (calculations use every contract) and Standard of care 7 (anything left out is
counted and shown). Net GEX at spot is the sum, over every contract with a gamma from Schwab, of
(+1 call, -1 put) x gamma x open interest x multiplier x spot^2 x 0.01 (docs/SOURCES.md
flashalpha-gex-formula); it is not known only when no contract has one. The contracts with open
interest whose gamma cannot be priced (no gamma or no multiplier from Schwab) are counted, with
their open interest, in one sentence the program serves beside it, the strike rows' own count.
Each strike's GEX, DEX, vanna and charm is likewise the sum over its contracts with the value, "-"
only where no contract with open interest has one.

Real data: AMZN's whole chain of 2026-10-29, where Schwab sent volatility -999 for 71 contracts
with open interest at the strikes 232.5 to 245, and NFLX's of 2026-10-07 (tests/real_chains.py).
Each Greek is taken as Schwab sent it, field by field, so those contracts carry the gamma and
delta Schwab sent beside the -999; no capture holds a contract with open interest and no gamma, so
that is INDUCED: those 71 contracts' gamma and delta set to Schwab's -999. The expected values are
worked out here from the raw chain, outside the program.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import TypeIs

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
#: INDUCED: AMZN's chain with the gamma and delta of each contract sent volatility -999 set to
#: -999 as well, as no capture holds a contract with open interest and no gamma
_AMZN_NO_GAMMA = [
    {**c, "gamma": NO_VALUE, "delta": NO_VALUE} if c.get("volatility") == NO_VALUE else c
    for c in _AMZN["chain"]
]


def _sent(v: object) -> TypeIs[float]:
    return isinstance(v, (int, float)) and v != NO_VALUE and math.isfinite(v)


def _gamma(c: dict) -> float | None:
    """Return the contract's gamma as Schwab sent it, or None: absent, -999, text or not finite."""
    g = c.get("gamma")
    return g if _sent(g) else None


def _expected(chain: list[dict], spot: float) -> tuple[float, int, float]:
    """Return (net GEX at spot, contracts left out, their open interest) from the raw chain."""
    total = 0.0
    left_out = 0
    left_out_oi = 0.0
    for c in chain:
        oi, mult, gamma = c.get("openInterest"), c.get("multiplier"), _gamma(c)
        if not _sent(oi):
            continue
        if gamma is None or not _sent(mult):
            if oi > 0:
                left_out += 1
                left_out_oi += oi
            continue
        sign = 1.0 if c["putCall"] == "CALL" else -1.0
        total += sign * gamma * oi * mult * spot * spot * 0.01
    return total, left_out, left_out_oi


def test_net_gex_sums_every_contract_with_a_gamma_and_says_what_it_left_out():
    """INDUCED: AMZN's chain with 71 contracts' gamma -999 (_AMZN_NO_GAMMA)."""
    total, left_out, left_out_oi = _expected(_AMZN_NO_GAMMA, float(_AMZN["spot"]))
    assert (left_out, left_out_oi) == (71, 129_828.0)
    snap = _amzn_terrain(_AMZN_NO_GAMMA)
    assert snap.net_gex_at_spot is not None
    assert math.isclose(snap.net_gex_at_spot, total, rel_tol=1e-12), (snap.net_gex_at_spot, total)
    assert round(snap.net_gex_at_spot) == 134_256_261
    said = (
        "Net GEX at spot leaves out 71 contracts with open interest whose gamma cannot be priced"
        " from what Schwab sent (open interest 129,828)."
    )
    assert snap.net_gex_left_out == said
    served = snap.to_dict()
    assert served["net_gex_left_out"] == said
    assert served["net_gex_at_spot"] == snap.net_gex_at_spot


def test_net_gex_and_the_strike_rows_say_one_count_of_what_they_leave_out():
    """INDUCED: _AMZN_NO_GAMMA with one more contract, one with a gamma, sent no multiplier.

    Its gamma cannot be scaled, so net GEX at spot and the strike rows' GEX both leave it out,
    counted once with its open interest: one count (calc.terrain_engine.gex_left_out), said by
    net GEX's sentence and carried by the strike rows alike, never two definitions of one fact.
    """
    unscaled = next(c for c in _AMZN_NO_GAMMA if _gamma(c) is not None and c["openInterest"] > 0)
    chain = [
        {k: v for k, v in c.items() if k != "multiplier"} if c is unscaled else c
        for c in _AMZN_NO_GAMMA
    ]
    _total, left_out, left_out_oi = _expected(chain, float(_AMZN["spot"]))
    assert (left_out, left_out_oi) == (72, 129_828.0 + unscaled["openInterest"])
    snap = _amzn_terrain(chain)
    assert snap.per_strike["gex_left_out"] == (left_out, left_out_oi, 0)
    assert snap.net_gex_left_out == (
        f"Net GEX at spot leaves out {left_out} contracts with open interest whose gamma cannot be"
        f" priced from what Schwab sent (open interest {left_out_oi:,.0f})."
    )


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
    """NFLX's chain, every contract with open interest sent a gamma: no sentence.

    Its 8 contracts with volatility -999 carry the gamma Schwab sent beside it.
    """
    kept = [c for c in NFLX.chain if _gamma(c) is not None or not c["openInterest"]]
    assert len(kept) == len(NFLX.chain)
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
    return d * c["openInterest"] * c["multiplier"] * float(_AMZN["spot"]) if _sent(d) else None


def test_each_strike_sums_every_contract_with_a_gamma_or_a_delta():
    """INDUCED (_AMZN_NO_GAMMA): a strike holding contracts with no gamma or delta sums the others.

    Each strike's net GEX and net DEX is the sum over its contracts with the value (AGENTS.md rule
    5: every contract used), worked out here from the raw chain; "-" only where no contract with
    open interest has one (237.5, 242.5), and the strikes' net GEX adds to net GEX at spot.
    """
    snap = _amzn_terrain(_AMZN_NO_GAMMA)
    gex = {r.strikePrice: r.value for r in snap.per_strike["gex"]}
    dex = {r.strikePrice: r.value for r in snap.per_strike["dex"]}
    want_gex = _net_by_strike(_AMZN_NO_GAMMA, _gex, -1.0)
    want_dex = _net_by_strike(_AMZN_NO_GAMMA, _dex, 1.0)
    assert [want_gex[k] is None for k in _AMZN_STRIKES] == [False, False, True, False, True, False]
    for k in _AMZN_STRIKES:
        got_gex, got_dex, wanted_gex, wanted_dex = gex[k], dex[k], want_gex[k], want_dex[k]
        assert (got_gex is None) == (wanted_gex is None), k
        assert got_gex is None or (
            wanted_gex is not None and math.isclose(got_gex, wanted_gex, rel_tol=1e-9)
        ), k
        assert (got_dex is None) == (wanted_dex is None), k
        assert got_dex is None or (
            wanted_dex is not None and math.isclose(got_dex, wanted_dex, rel_tol=1e-9)
        ), k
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
        rows = {r.strikePrice: r.value for r in full.per_strike[key]}
        want = {r.strikePrice: r.value for r in alone.per_strike[key]}
        for k in (232.5, 235.0, 240.0, 245.0):
            got, wanted = rows[k], want[k]
            assert got is not None and wanted is not None, (key, k)
            assert math.isclose(got, wanted, rel_tol=1e-12), (key, k)
        assert (rows[237.5], rows[242.5]) == (None, None), key
