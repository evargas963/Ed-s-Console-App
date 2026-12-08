"""A contract whose charm is not known adds nothing; a side is unknown only when none has one.

AGENTS.md rule 5: every contract with the value is used. A side's charm is the sum over its
contracts that can be priced, and not known only when no contract on it with open interest can
be; a strike whose every contract has settled is kept, with no charm. NFLX's captured calls of
2027-12-17 and 2028-01-21 at $3: Schwab sent their volatility as -999, open interest known.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from calc.math_levels import compute_charm_by_strike
from calc.terrain_engine import compute_terrain
from option_contract import read_chain
from tests.real_chains import NFLX
from time_et import ET, INDEX_OPTIONS, sessions


def test_a_contract_schwab_sent_no_volatility_leaves_its_side_and_net_unknown():
    snap = compute_terrain(
        NFLX.ticker, read_chain(NFLX.chain), NFLX.spot, now=NFLX.now, sessions=sessions()
    )
    bucket = snap.charm_by_strike[3.0]
    assert bucket["call_charm"] is None
    assert bucket["net_charm"] is None
    assert isinstance(bucket["put_charm"], float)


#: a strike's charm bucket when no contract at it has a charm: none has time left, so none is
#: left out of a sum
NO_CHARM = {
    "call_charm": None,
    "put_charm": None,
    "net_charm": None,
    "left_out_count": 0,
    "left_out_oi": 0.0,
    "not_known": 0,
}


def test_an_expired_contract_has_no_charm_left_and_its_strike_is_kept():
    after_all = datetime(2028, 2, 1, 12, 0, tzinfo=ET)
    book = compute_charm_by_strike(
        read_chain(NFLX.chain), NFLX.spot, now=after_all, sessions=sessions()
    )
    assert sorted(book) == sorted({c["strikePrice"] for c in NFLX.chain})
    assert all(b == NO_CHARM for b in book.values())


def test_a_live_contract_with_no_time_to_expiry_leaves_its_side_unknown():
    """$SPX's AM-settled 2027-12-17 contracts on 2027-01-04 are not known, never left out.

    2027-01-04 is a date within the year of it that the held /markets answers do not reach: not
    known to have settled, so not known, never left out.
    """
    fx = json.loads(
        (
            Path(__file__).parent / "fixtures" / "real_spx_chain_2026_10_07_2027_12_17.json"
        ).read_text(encoding="utf-8")
    )
    now = datetime(2027, 1, 4, 12, 0, tzinfo=ET)
    book = compute_charm_by_strike(
        read_chain(fx["chain"]), fx["spot"], now=now, sessions=sessions(), product=INDEX_OPTIONS
    )
    assert book and all(b["net_charm"] is None for b in book.values())


def test_a_contract_past_its_date_with_no_session_held_has_settled_and_its_strike_is_kept():
    """$SPX's AM-settled 2027-12-17 contracts on 2028-02-01.

    No /markets answer is held, and the date has passed: every contract has settled, so every
    strike is kept with no charm.
    """
    fx = json.loads(
        (
            Path(__file__).parent / "fixtures" / "real_spx_chain_2026_10_07_2027_12_17.json"
        ).read_text(encoding="utf-8")
    )
    now = datetime(2028, 2, 1, 12, 0, tzinfo=ET)
    chain = read_chain(fx["chain"])
    book = compute_charm_by_strike(
        chain, fx["spot"], now=now, sessions=sessions(), product=INDEX_OPTIONS
    )
    assert sorted(book) == sorted({c["strikePrice"] for c in fx["chain"]})
    assert all(b == NO_CHARM for b in book.values())


def test_a_reported_multiplier_of_0_adds_0_and_a_missing_one_adds_nothing():
    """Induced test condition: NFLX's $5 call, which has a charm, with its multiplier changed.

    The $5 calls of the other expiries are priced, so the side is theirs either way; with no
    other call priced, a missing multiplier leaves the call side not known.
    """
    call = next(
        c
        for c in NFLX.chain
        if c["strikePrice"] == 5.0
        and c["putCall"] == "CALL"
        and c["expirationDate"].startswith("2027-12-17")
    )
    book = [c for c in NFLX.chain if c["strikePrice"] == 5.0 and c is not call]
    zero_chain = read_chain([*book, dict(call, multiplier=0)])
    gone_chain = read_chain([*book, dict(call, multiplier=None)])
    zero = compute_charm_by_strike(zero_chain, NFLX.spot, now=NFLX.now, sessions=sessions())
    gone = compute_charm_by_strike(gone_chain, NFLX.spot, now=NFLX.now, sessions=sessions())
    rest = compute_charm_by_strike(read_chain(book), NFLX.spot, now=NFLX.now, sessions=sessions())
    assert zero[5.0]["call_charm"] is not None
    assert zero[5.0]["call_charm"] == gone[5.0]["call_charm"] == rest[5.0]["call_charm"]
    puts = [c for c in book if c["putCall"] == "PUT"]
    alone = compute_charm_by_strike(
        read_chain([*puts, dict(call, multiplier=None)]),
        NFLX.spot,
        now=NFLX.now,
        sessions=sessions(),
    )
    assert alone[5.0]["call_charm"] is None


def test_a_contract_with_no_readable_date_adds_nothing_to_its_side_in_the_terrain():
    """Induced test condition: NFLX's $5 call put back with its expirationDate removed.

    It cannot be priced, so the side is the other $5 calls' charm, as the chain alone gives it.
    """
    call = next(
        c
        for c in NFLX.chain
        if c["strikePrice"] == 5.0 and c["putCall"] == "CALL" and c["openInterest"] > 0
    )
    chain = [*NFLX.chain, {k: v for k, v in call.items() if k != "expirationDate"}]
    snap = compute_terrain(
        NFLX.ticker, read_chain(chain), NFLX.spot, now=NFLX.now, sessions=sessions()
    )
    alone = compute_terrain(
        NFLX.ticker, read_chain(NFLX.chain), NFLX.spot, now=NFLX.now, sessions=sessions()
    )
    assert snap.charm_by_strike[5.0]["call_charm"] is not None
    assert snap.charm_by_strike[5.0]["call_charm"] == alone.charm_by_strike[5.0]["call_charm"]
