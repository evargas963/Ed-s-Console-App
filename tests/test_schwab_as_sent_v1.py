"""AGENTS.md rule 2: a Schwab field as sent.

Not a number: absent, -999, text, NaN or infinity, and a negative volume, size, open interest or
strike.
Everything else is taken as sent; a reported 0 is 0.
"""

import copy
import math

import pytest

from calc.math_exposure_core import bucket_metric, compute_exposures_by_strike
from numeric_contract import schwab_count, schwab_number
from option_contract import read_chain
from tests.real_chains import CRWD
from time_et import sessions


@pytest.mark.parametrize(
    "v", [None, -999, -999.0, "12.5", "", True, False, math.nan, math.inf, -math.inf, [1], {}]
)
def test_not_a_number(v):
    assert schwab_number(v) is None and schwab_count(v) is None


@pytest.mark.parametrize("v", [0, 0.0, -0.37, 12, 772.04, -998.99, 1e9])
def test_numbers_are_taken_as_sent(v):
    assert schwab_number(v) == float(v)


def test_counts_keep_zero_and_refuse_negatives():
    assert schwab_count(0) == 0.0 and schwab_count(1200) == 1200.0
    assert schwab_count(-1) is None


# ── Real captured data through the real readers ─────────────────────────────────────────────
# CRWD's 2026-10-16 chain captured 2026-10-07 10:38 ET (tests/real_chains.py), valued at its
# capture.


def test_a_reported_zero_open_interest_is_reported_not_missing():
    """Real CRWD chain: 25 of 244 contracts carry openInterest 0.

    Reported, so no strike counts them as unreported.
    """
    assert sum(1 for c in CRWD.chain if c["openInterest"] == 0) == 25
    books, _ = compute_exposures_by_strike(
        read_chain(CRWD.chain), spot=CRWD.spot, now=CRWD.now, sessions=sessions()
    )
    assert sum(b["oi_unreported"] for b in books.values()) == 0


def test_minus_999_open_interest_is_unreported():
    """Stand-in: one real CRWD contract has its open interest set to -999.

    No captured contract has carried -999 open interest (0 of 108 million captured messages,
    measured 2026-09-27), so one real CRWD contract has it set to -999.
    """
    chain = copy.deepcopy(CRWD.chain)
    chain[0]["openInterest"] = -999
    books, _ = compute_exposures_by_strike(
        read_chain(chain), spot=CRWD.spot, now=CRWD.now, sessions=sessions()
    )
    assert books[chain[0]["strikePrice"]]["oi_unreported"] == 1


def test_a_negative_strike_is_not_a_number_and_no_strike_of_the_book():
    """Schwab's strike is unsigned (Streamer API §3.2: the option symbol's strike digits).

    INDUCED: one real CRWD contract sent with a strike of -5 (no capture holds a strike at or
    below 0; the lowest is 0.5). Its reader gives no strike, so no book is keyed by -5, and the
    other contracts are read as sent.
    """
    chain = copy.deepcopy(CRWD.chain)
    chain[0]["strikePrice"] = -5.0
    read = read_chain(chain)
    assert read[0].strikePrice is None
    assert [c.strikePrice for c in read[1:]] == [c["strikePrice"] for c in chain[1:]]
    books, _ = compute_exposures_by_strike(read, spot=CRWD.spot, now=CRWD.now, sessions=sessions())
    assert -5.0 not in books


def test_a_strike_whose_open_interest_is_all_zero_shows_zero_not_absent():
    """Operator ruling 2026-09-27 (take what Schwab sends): an all-zero strike shows zero.

    A strike whose every contract reports openInterest 0 has OI 0 and exposure 0, not "—". Real
    CRWD chain.
    """
    by_strike = {}
    for c in CRWD.chain:
        by_strike.setdefault(c["strikePrice"], []).append(c["openInterest"])
    all_zero = [k for k, ois in by_strike.items() if all(o == 0 for o in ois)]
    assert all_zero
    books, _ = compute_exposures_by_strike(
        read_chain(CRWD.chain), spot=CRWD.spot, now=CRWD.now, sessions=sessions()
    )
    for k in all_zero:
        assert books[k]["call_oi"] in (0.0, None) and books[k]["put_oi"] in (0.0, None)
        for key in ("net_gex_1pct", "net_dex_dollars", "net_vanna"):
            assert bucket_metric(books[k], key) == 0.0, (k, key)
