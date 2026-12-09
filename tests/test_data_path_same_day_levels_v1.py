"""Same-day levels: one producer, every ticker.

The levels of the nearest listed expiry alone, by the whole book's own producers. An expiry that
settles today is read from Schwab's gamma and delta as sent. With none today, the next listed
expiry keeps its open interest and implied volatility; gamma and delta are rebuilt to that
ticker's option close today. A name with no listed same-day expiry still gets them. Their
largest total gamma strike is not the highest open interest strike near the price, which is read on
open interest (tests/test_pin_by_open_interest_v1.py).
"""

from __future__ import annotations

import cProfile
import math
import pstats
import statistics

import pytest

from calc import terrain_engine
from calc.terrain_engine import SAME_DAY_LEVELS, compute_terrain
from option_contract import read_chain
from push import levels as push_levels
from tests.real_chains import CRWD, MRVL, NFLX, SPY_0DTE, SPY_CLOSE, SPY_FULL, TSLA, charm_walls
from time_et import (
    EQUITY_OPTIONS,
    INDEX_OPTIONS,
    et_date,
    expiration_day,
    expiration_text,
    option_close_product,
    sessions,
    time_to_expiry_years,
)


def test_the_option_close_follows_the_ticker():
    """A symbol on the exchanges' 4:15 p.m. list and an index stop at the index close.

    A stock stops at the equity close. The list is the source's (docs/SOURCES.md,
    nasdaq-options-hours), held to it by tests/test_source_register_v1.py.
    """
    assert option_close_product("SPY") == INDEX_OPTIONS
    assert option_close_product("QQQ") == INDEX_OPTIONS
    assert option_close_product("IWM") == INDEX_OPTIONS
    assert option_close_product("DIA") == INDEX_OPTIONS
    assert option_close_product("GLD") == INDEX_OPTIONS
    assert option_close_product("$SPX") == INDEX_OPTIONS
    assert option_close_product("DELL") == EQUITY_OPTIONS
    assert option_close_product("MRVL") == EQUITY_OPTIONS
    day = et_date(SPY_0DTE.now).isoformat()
    held = sessions()
    spy_left = time_to_expiry_years(
        day, SPY_0DTE.now, sessions=held, product=option_close_product("SPY")
    )
    dell_left = time_to_expiry_years(
        day, SPY_0DTE.now, sessions=held, product=option_close_product("DELL")
    )
    assert spy_left is not None and dell_left is not None and spy_left > dell_left


def test_every_ticker_gets_same_day_levels_from_its_nearest_expiry():
    """SPY 2026-10-07 12:32 ET expires that day. MRVL, CRWD and TSLA that morning do not.

    Each still gets a same-day absolute-gamma strike, and no second listed-expiry one beside it.
    """
    for book in (SPY_0DTE, MRVL, CRWD, TSLA):
        snap = compute_terrain(
            book.ticker, read_chain(book.chain), book.spot, now=book.now, sessions=sessions()
        )
        same = snap.to_dict()["same_day"]
        assert set(same) == {name for name, _label in SAME_DAY_LEVELS}
        assert same["absolute_gamma_strike"] is not None, book.ticker
        assert same["call_wall"] is not None, book.ticker
        assert same["put_wall"] is not None, book.ticker

    mrvl = compute_terrain(
        MRVL.ticker, read_chain(MRVL.chain), MRVL.spot, now=MRVL.now, sessions=sessions()
    ).to_dict()
    assert "zero_dte_abs_gamma_strike" not in mrvl
    assert mrvl["same_day"]["absolute_gamma_strike"] != mrvl["absolute_gamma_strike"]


def test_a_same_day_expiry_reads_the_charm_every_contract_was_priced_with_once():
    """SPY expires 2026-10-07, the day this chain was captured.

    The rail charm is that expiry's map. Every contract's charm is priced once (charm_terms), for
    the expiries' maps and the whole book's alike, and not again for the rail: Python's own
    profiler counts the real calls.
    """
    held = SPY_0DTE
    profile = cProfile.Profile()
    snap = profile.runcall(
        terrain_engine.compute_terrain,
        held.ticker,
        read_chain(held.chain),
        held.spot,
        now=held.now,
        sessions=sessions(),
    )
    calls = {
        name: counts[1]
        for (_file, _line, name), counts in pstats.Stats(profile).stats.items()
        if name in ("charm_terms", "bs_charm_array", "compute_charm_by_strike")
    }
    assert calls == {"charm_terms": 1, "bs_charm_array": 1}, calls
    # worked out from the raw chain outside the program: BSM delta's time derivative per contract
    assert (snap.same_day["call_charm_wall"], snap.same_day["put_charm_wall"]) == charm_walls(held)
    assert snap.same_day["call_charm_wall"] == 780.0
    assert snap.same_day["put_charm_wall"] == 779.0


def test_a_later_front_expiry_keeps_its_charm_at_todays_close():
    """TSLA on 2026-10-07 expires 2026-10-09.

    The rail charm is that front expiry at today's close. It is not the charm of the Friday
    settlement.
    """
    snap = compute_terrain(
        TSLA.ticker, read_chain(TSLA.chain), TSLA.spot, now=TSLA.now, sessions=sessions()
    )
    assert snap.same_day["call_charm_wall"] == 372.5
    assert snap.same_day["put_charm_wall"] == 380.0
    # the book's own expiry, worked out from the raw chain outside the program
    assert (snap.call_charm_wall, snap.put_charm_wall) == charm_walls(TSLA)
    assert snap.call_charm_wall == 390.0
    assert snap.put_charm_wall == 370.0


@pytest.mark.parametrize(
    ("book", "pin"), [(CRWD, 270.0), (MRVL, 285.0), (NFLX, 69.0), (TSLA, 375.0)]
)
def test_gamma_rebuilt_to_todays_close_is_not_refused_at_the_listed_expiry(book, pin):
    """A front expiry later than today: gamma rebuilt to today's close is largest at the price.

    It is above any gamma the contract can have at its listed expiry. The strike there stays a
    level. The expected strike is worked out from the raw chain outside the program
    (_front_walls with _at_todays_close: Black-Scholes-Merton gamma to today's close).
    """
    same = compute_terrain(
        book.ticker, read_chain(book.chain), book.spot, now=book.now, sessions=sessions()
    ).same_day
    worked_out = _front_walls(book, _at_todays_close)["absolute_gamma_strike"]
    assert same["absolute_gamma_strike"] == worked_out == pin


def _as_sent(contract: dict, _book) -> tuple[float, float]:
    return contract["gamma"], contract["delta"]


def _at_todays_close(contract: dict, book) -> tuple[float, float]:
    """Return the contract's gamma and delta as if it expired at today's option close.

    Black-Scholes-Merton (Hull, ch. 19) on Schwab's volatility, rate and dividend yield as sent,
    each a percent.
    """
    day = et_date(book.now).isoformat()
    t = time_to_expiry_years(
        day, book.now, sessions=sessions(), product=option_close_product(book.ticker)
    )
    assert t is not None, day
    sigma, r, q = (contract[f] / 100.0 for f in ("volatility", "interestRate", "dividendYield"))
    vt = sigma * math.sqrt(t)
    d1 = (math.log(book.spot / contract["strikePrice"]) + (r - q + sigma**2 / 2.0) * t) / vt
    normal = statistics.NormalDist()
    cdf = normal.cdf(d1)
    discount = math.exp(-q * t)
    return (
        discount * normal.pdf(d1) / (book.spot * vt),
        discount * (cdf if contract["putCall"] == "CALL" else cdf - 1.0),
    )


def _front_walls(book, greeks) -> dict[str, float]:
    """Return the nearest expiry's walls, worked out from the raw chain outside the program.

    Per contract, the size of gamma x open interest x multiplier x spot^2 x 1% (GEX) and of
    delta x open interest x multiplier x spot (DEX). Call wall: the strike of the largest call
    GEX. Put wall: of the largest put GEX. Absolute gamma: of the largest call GEX + put GEX
    (SpotGamma). Key delta: of the largest call DEX + put DEX. Each captured front expiry lists
    one call and one put at every strike, and Schwab sent every field read here as a value: none
    absent, none -999.
    """
    day = et_date(book.now).isoformat()
    front = min(c["expirationDate"][:10] for c in book.chain if c["expirationDate"][:10] >= day)
    gex, dex = {}, {}
    for c in book.chain:
        if c["expirationDate"][:10] == front:
            gamma, delta = greeks(c, book)
            size = c["openInterest"] * c["multiplier"]
            gex[c["putCall"], c["strikePrice"]] = abs(gamma) * size * book.spot**2 * 0.01
            dex[c["putCall"], c["strikePrice"]] = abs(delta) * size * book.spot
    strikes = sorted({strike for _side, strike in gex})
    return {
        "call_wall": max(strikes, key=lambda k: gex["CALL", k]),
        "put_wall": max(strikes, key=lambda k: gex["PUT", k]),
        "absolute_gamma_strike": max(strikes, key=lambda k: gex["CALL", k] + gex["PUT", k]),
        "key_delta_strike": max(strikes, key=lambda k: dex["CALL", k] + dex["PUT", k]),
        "call_delta_wall": max(strikes, key=lambda k: dex["CALL", k]),
        "put_delta_wall": max(strikes, key=lambda k: dex["PUT", k]),
    }


@pytest.mark.parametrize("book", [SPY_0DTE, SPY_FULL], ids=lambda b: f"{b.now:%Y-%m-%d}")
def test_an_expiry_that_settles_today_is_read_from_schwabs_greeks_as_sent(book):
    """SPY lists an expiry on 2026-10-07 (its whole chain) and on 2026-11-09 (one of 35).

    Its walls are those of Schwab's gamma and delta as sent. On 2026-10-07 the put wall as sent
    is 777; priced to the close it would be 775.
    """
    same = compute_terrain(
        book.ticker, read_chain(book.chain), book.spot, now=book.now, sessions=sessions()
    ).same_day
    expected = _front_walls(book, _as_sent)
    assert {name: same[name] for name in expected} == expected


@pytest.mark.parametrize("book", [CRWD, MRVL, NFLX, TSLA], ids=lambda b: b.ticker)
def test_with_no_expiry_today_the_next_one_is_priced_to_todays_close(book):
    """None of the four lists an expiry on 2026-10-07; Schwab sends no Greek at that day's close.

    The walls are those of the next expiry's gamma and delta at today's close. On each chain they
    differ from the walls of Schwab's gamma and delta as sent.
    """
    same = compute_terrain(
        book.ticker, read_chain(book.chain), book.spot, now=book.now, sessions=sessions()
    ).same_day
    expected = _front_walls(book, _at_todays_close)
    assert {name: same[name] for name in expected} == expected
    assert expected != _front_walls(book, _as_sent)


@pytest.mark.parametrize(
    ("book", "modeled"),
    [(SPY_0DTE, False), (SPY_FULL, False), (CRWD, True), (MRVL, True), (NFLX, True), (TSLA, True)],
    ids=["SPY-0dte", "SPY-full", "CRWD", "MRVL", "NFLX", "TSLA"],
)
def test_the_hover_says_modeled_exactly_when_the_levels_are_repriced(book, modeled):
    """SPY's same-day expiry is read as sent: no note. The four with none today are re-priced.

    Their note names the expiry re-priced (the front listed one) and says it is a model, on hover
    (push.levels.same_day_note, operator 2026-11-14: "label with a tooltip ... so it doesn't get in
    the way").
    """
    snap = compute_terrain(
        book.ticker, read_chain(book.chain), book.spot, now=book.now, sessions=sessions()
    )
    note = push_levels.same_day_note(snap)
    if not modeled:
        assert snap.same_day_repriced_from is None and note is None
        return
    today = book.now.date()
    front = min(
        c["expirationDate"] for c in book.chain if expiration_day(c["expirationDate"]) > today
    )
    assert snap.same_day_repriced_from == front
    words = f"Modeled: the {expiration_text(front)} expiry re-priced"
    assert note is not None and note.startswith(words), note


def test_the_hover_says_which_contracts_the_same_day_curve_could_not_price():
    """SPY's close capture of 2026-10-22, begun at 16:17 ET, past its 16:15 option close.

    Today's expiry is read as held (no model note), and every one of its contracts with open
    interest is settled: the same-day curve prices none of them, and the hover says how many it
    left out and why (AGENTS.md rule 7), counted on the raw chain.
    """
    book = SPY_CLOSE
    snap = compute_terrain(
        book.ticker, read_chain(book.chain), book.spot, now=book.now, sessions=sessions()
    )
    held = [ct for ct in book.chain if ct["openInterest"] > 0]
    assert snap.same_day_repriced_from is None and held
    assert push_levels.same_day_note(snap) == (
        f"The gamma curve leaves out {len(held)} contracts it cannot price: {len(held)} settled."
    )


def _with_a_call_at(strike: float, book) -> dict:
    """Induced test condition: the captured call at `strike` is put back on the captured chain.

    The call has its volatility absent and its own open interest kept. No capture holds a
    contract that cannot be rebuilt beside a good one on the other side.
    """
    chain = [dict(ct) for ct in book.chain]
    seed = next(
        ct
        for ct in chain
        if ct.get("putCall") == "CALL" and float(ct["strikePrice"]) == float(strike)
    )
    absent = dict(seed)
    absent["volatility"] = None
    chain.append(absent)
    snap = compute_terrain(
        book.ticker, read_chain(chain), book.spot, now=book.now, sessions=sessions()
    )
    return snap.to_dict()["same_day"]


def _same_day(name: str, book) -> float:
    snap = compute_terrain(
        book.ticker, read_chain(book.chain), book.spot, now=book.now, sessions=sessions()
    )
    level = snap.same_day[name]
    assert level is not None, name
    return level


def test_a_contract_with_no_rebuilt_gamma_adds_nothing_and_no_level_moves():
    """TSLA's front expiry is later than today, so its gamma is rebuilt.

    A call that cannot be rebuilt is put at each level's strike in turn. It adds nothing to its
    strike (AGENTS.md rule 5: the strike is the sum over its contracts with a value), so every
    level stays where it was.
    """
    names = ("call_wall", "absolute_gamma_strike", "hvp", "lvp", "key_delta_strike")
    same = compute_terrain(
        TSLA.ticker, read_chain(TSLA.chain), TSLA.spot, now=TSLA.now, sessions=sessions()
    ).same_day
    for strike in {same[name] for name in names}:
        assert strike is not None, "each level is at a strike"
        after = _with_a_call_at(strike, TSLA)
        assert {name: after[name] for name in names} == {name: same[name] for name in names}


def test_a_contract_with_no_rebuilt_gamma_leaves_the_other_side_known():
    strike = _same_day("put_wall", TSLA)
    assert _with_a_call_at(strike, TSLA)["put_wall"] == strike


@pytest.mark.parametrize("book", [SPY_0DTE, TSLA])
def test_a_contract_with_no_rebuilt_gamma_adds_nothing_to_its_sides_charm(book):
    """SPY's front expiry settles today (the held map), TSLA's does not (the rebuilt map).

    A call that cannot be priced adds nothing to its side, so neither charm wall moves.
    """
    strike = _same_day("call_charm_wall", book)
    assert _with_a_call_at(strike, book)["call_charm_wall"] == strike
    strike = _same_day("put_charm_wall", book)
    assert _with_a_call_at(strike, book)["put_charm_wall"] == strike
