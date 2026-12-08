"""Schwab's Greeks are used as Schwab sends them (option_contract.read_contract).

Not used as a number: Schwab's -999, its code for "no value", on the Greek itself: that contract
adds nothing and is counted left out (gex_left_out). A -999 on the contract's volatility voids no
Greek beside it (operator 2026-11-29: "we don't limit because of another issue"). A strike where no
contract carried a reported Greek has no value, never its 0.0 initialiser.
"""

from __future__ import annotations

from datetime import datetime

from calc.math_exposure_core import (
    BucketField,
    bucket_metric,
    compute_exposures_by_strike,
    exposure_books,
)
from calc.terrain_engine import gex_left_out
from numeric_contract import SCHWAB_NO_VALUE
from option_contract import read_chain, read_contract
from server import project_gamma_surface
from tests.real_chains import SPY_0DTE
from time_et import ET, sessions

SPOT = 100.0
#: the hand-built contracts below (expiring 2026-10-01, a date Schwab's /markets answers) are
#: valued the day before their expiry
NOW = datetime(2026, 9, 30, 12, 0, tzinfo=ET)


def _ct(strike: float, side: str, oi, *, gamma=0.04, delta=0.5, iv=20.0):
    # each case needs one exactly-controlled field
    return {
        "strikePrice": strike,
        "putCall": side,
        "openInterest": oi,
        "multiplier": 100.0,
        "delta": delta if side == "CALL" else -abs(delta),
        "gamma": gamma,
        "vega": 0.01,
        "volatility": iv,
        "totalVolume": 0,
        "expirationDate": "2026-10-01T20:00:00.000+00:00",
    }


def _gamma(gamma, iv):
    """INDUCED: SPY's real same-day contract of 2026-10-07 with this gamma and volatility.

    The contract is from tests/real_chains.py. Returns the gamma the one reader takes from it.
    """
    return read_contract({**SPY_0DTE.chain[0], "gamma": gamma, "volatility": iv}).contract_gamma


def test_every_value_schwab_sends_is_used_as_sent():
    for g in (0.0, 0.001, 0.04, 5.274, -91965.237):
        assert _gamma(g, 20.0) == g
    assert _gamma(1.0, 61.39) == 1.0 and _gamma(1.001, 20.0) == 1.001


def test_schwabs_no_value_code_is_not_a_number():
    assert _gamma(SCHWAB_NO_VALUE, 20.0) is None
    assert _gamma(0.04, SCHWAB_NO_VALUE) == 0.04
    assert _gamma(None, 20.0) is None


def test_a_no_value_contract_adds_nothing_and_leaves_only_its_own_leg_unknown():
    """A put with open interest and no value: its leg is unknown, the strike's net the call's.

    AGENTS.md rule 5: every contract with the value is used and one without adds nothing; a sum is
    not known only when no contract on it with open interest has the value. Open interest 0 adds
    a known 0 whatever its Greeks.
    """
    none = _ct(100.0, "PUT", 700, gamma=SCHWAB_NO_VALUE, delta=SCHWAB_NO_VALUE, iv=SCHWAB_NO_VALUE)
    call = _ct(100.0, "CALL", 500, gamma=0.04)
    exp, diag = compute_exposures_by_strike(
        read_chain([none, call]), spot=SPOT, now=NOW, sessions=sessions()
    )
    assert bucket_metric(exp[100.0], "call_gamma") == 0.04 * 500 * 100
    assert bucket_metric(exp[100.0], "put_gamma") is None
    legs_and_nets: tuple[tuple[BucketField, BucketField], ...] = (
        ("call_gex_1pct", "net_gex_1pct"),
        ("call_dex_dollars", "net_dex_dollars"),
    )
    for leg, net in legs_and_nets:
        assert bucket_metric(exp[100.0], leg) is not None, leg
        assert bucket_metric(exp[100.0], net) == bucket_metric(exp[100.0], leg), net
    # neither contract can be priced for vanna (no rate or dividend yield sent): not known
    assert bucket_metric(exp[100.0], "net_vanna") is None
    assert gex_left_out(exp.values()) == (1, 700.0, 0) and diag.gex_priced == 1
    no_oi = _ct(100.0, "PUT", 0, gamma=SCHWAB_NO_VALUE, iv=SCHWAB_NO_VALUE)
    exp, _ = compute_exposures_by_strike(
        read_chain([no_oi, call]), spot=SPOT, now=NOW, sessions=sessions()
    )
    assert bucket_metric(exp[100.0], "net_gex_1pct") == bucket_metric(exp[100.0], "call_gex_1pct")


def test_real_spy_capture_is_used_as_schwab_sent_it():
    """SPY's same-day chain of 2026-10-07 12:32 ET (tests/real_chains.py), as Schwab sent it.

    Valued at its capture: the in-the-money 767-769 calls report delta 1 / gamma 0 and count as
    reported; the 777 strike's call and put gamma are Schwab's own times open interest.
    """
    exp, diag = compute_exposures_by_strike(
        read_chain(SPY_0DTE.chain), spot=SPY_0DTE.spot, now=SPY_0DTE.now, sessions=sessions()
    )
    assert gex_left_out(exp.values()) == (0, 0.0, 0) and diag.gex_priced == len(SPY_0DTE.chain)
    assert bucket_metric(exp[767.0], "call_delta") == 1 * 1091 * 100.0
    assert bucket_metric(exp[767.0], "call_gamma") == 0.0
    assert bucket_metric(exp[777.0], "call_gamma") == 0.18283389 * 2898 * 100.0
    assert bucket_metric(exp[777.0], "put_gamma") == 0.18262005 * 7656 * 100.0


def test_a_strike_no_greek_reached_is_blank_not_zero():
    chain = read_chain([_ct(100.0, "CALL", 500, gamma=SCHWAB_NO_VALUE, iv=SCHWAB_NO_VALUE)])
    held = sessions()
    exp, _ = compute_exposures_by_strike(chain, spot=SPOT, now=NOW, sessions=held)
    assert bucket_metric(exp[100.0], "net_gex_1pct") is None
    surface = project_gamma_surface(chain, exposure_books(chain, spot=SPOT, now=NOW, sessions=held))
    row = [r for r in surface["cells"] if r["strikePrice"] == 100.0][0]
    # no put is listed at the strike: its OI is the call's 500 (strike_oi_legs, the one reader)
    assert row["gex"] == [None] and row["oi"] == [{"call": 500, "put": 0, "total": 500}]


def test_genuine_balanced_zero_is_a_zero():
    chain = read_chain([_ct(100.0, "CALL", 500), _ct(100.0, "PUT", 500)])
    held = sessions()
    exp, _ = compute_exposures_by_strike(chain, spot=SPOT, now=NOW, sessions=held)
    assert bucket_metric(exp[100.0], "net_gex_1pct") == 0.0
    surface = project_gamma_surface(chain, exposure_books(chain, spot=SPOT, now=NOW, sessions=held))
    assert [r for r in surface["cells"] if r["strikePrice"] == 100.0][0]["gex"] == [0]
