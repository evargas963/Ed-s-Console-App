"""Schwab -> the confluence matrix: the chain already priced, read per strike once."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import app.options.order_flow.state as ofls
import app.options.order_flow.streaming as ofs
import live_market_plane as lmp
import server
from calc import obligations, order_flow
from calc.confluence_composite import (
    IV_REASON,
    LOOK_REASON,
    NO_CALL_VOLUME,
    NO_OPEN_INTEREST,
    NOT_HELD,
    SCORE_PEAKS,
    Matrix,
    Shades,
    at_price,
    build_matrix,
    near_price,
    out_of_the_money,
    pressure,
    readings,
    side_volatility,
    under_strike,
    window_rows,
)
from calc.leveraged_funds import FUNDS, funds_not_sent
from calc.math_exposure_core import bucket_metric, compute_exposures_by_strike
from calc.math_levels import (
    compute_charm_by_strike,
    contract_inputs,
    expiry_gamma,
    gamma_at_strikes,
)
from calc.quote_flow import NO_QUOTES
from calc.terrain_engine import compute_terrain
from calibration.complete_chain_capture import CAPTURE_BASIS
from numeric_contract import (
    dollars_text,
    fixed_text,
    price_text,
    signed_count_text,
    strike_text,
)
from option_contract import read_chain, sent_at
from push import chain as push_chain
from push import confluence as push_confluence
from push import strike_rows
from push import verdict as push_verdict
from push.asked import PanelAsk
from push.confluence import (
    BOOK_ALONE_WHY,
    LEG_PEAKS,
    ROW_PEAKS,
    MatrixAnswer,
    MatrixUnavailable,
)
from state import capture_store, level_store
from stream_spine import verbatim_msg
from tests.capture_store import store_capture
from tests.conftest import MARKETS_ANSWERS
from tests.feed_live_helper import (
    ROUND_SEC,
    daemon_status,
    forget_bars,
    levels_of,
    mark_feed_down,
    publish_capture,
    pushed,
    recorder,
    repriced,
)
from tests.real_chains import (
    CRWD,
    MRVL,
    NFLX,
    SPY_0DTE,
    SPY_AFTER_HOURS_PRINT,
    SPY_CLOSE,
    SPY_PRINT_A_STRIKE_AWAY,
    TSLA,
    gamma_here_worked_out,
    quoted,
)
from tests.shared_helpers import (
    counted,
    decimals,
    expiration_of,
    fixture_json,
    rail_levels,
    signed,
)
from tests.test_e2e_panels_two_day_v1 import SPY, build_e2e_panels
from tests.test_order_flow_book_payload_v1 import _same
from tests.test_served_numbers_v1 import screen_text
from time_et import (
    ET,
    INDEX_OPTIONS,
    age_text,
    ct_label,
    et_date,
    expiration_day,
    option_close_product,
    record_markets,
    sessions,
    valuation_instant,
)

_FX = Path(__file__).resolve().parent / "fixtures"

_QUOTE = fixture_json("real_crwd_quote_2026_10_07.json")
#: SPY's and TSLA's LEVELONE_EQUITIES messages at their 2026-10-07 chain captures (SPY_0DTE, TSLA)
_AT_CAPTURE = {
    q["ticker"]: q
    for q in fixture_json("real_spy_tsla_quotes_at_chain_capture_2026_10_07.json")["quotes"]
}
_SPY_TWO_CLOSES = fixture_json("real_spy_2026_10_23_expiry_two_closes_2026_10_21_22.json")
_SPY_MONDAY = fixture_json("real_spy_2026_10_19_close_capture_and_premarket_zero_volume.json")
_IWM_ON_A_STRIKE = fixture_json("real_iwm_0dte_chain_priced_on_a_strike_2026_10_23.json")
_SPY_PRINT_ON_A_STRIKE = fixture_json("real_spy_print_on_a_strike_2026_10_22.json")
_SPY_PRINT_ABOVE = fixture_json("real_spy_print_above_the_0dte_strikes_2026_10_23.json")
#: SPY_CLOSE's same-day expiry and NFLX's 2027-12-17 one, as Schwab's expirationDate sent them
_CLOSE_EXPIRY = expiration_of(SPY_CLOSE.chain, "2026-10-22")
_NFLX_2027 = expiration_of(NFLX.chain, "2027-12-17")


def _chain_spot(tk: str, quote: dict) -> tuple:
    """Return the spot the daemon sends with a chain completed when `quote` was its last message.

    `quote` is Schwab's LEVELONE_EQUITIES message, the last it had: that message taken in by the
    daemon's plane at its receipt time, and the price row's LAST_PRICE and trade time (epoch s)
    then, as the program's one reader of the pair gives them (server.resolve_spot).
    """
    at = quote["ts_recv"]
    lmp.record_from_level_one_equity(tk, quote["content"], received_ts=at)
    lmp.record_feed_heartbeat(
        daemon_status(
            at,
            schwab_socket_open=True,
            held_symbols={"LEVELONE_EQUITIES": [tk]},
            chain_round_sec=ROUND_SEC,  # a running daemon reports its round of the watchlist
        )
    )
    spot, _source, traded = server.resolve_spot(tk, now=at)
    return spot, traded


def _forget(tk: str) -> None:
    with level_store._lock:
        level_store._levels.pop(tk, None)
    lmp._by_ticker.pop(tk, None)
    lmp.record_feed_heartbeat(daemon_status(0.0, schwab_socket_open=True))
    mark_feed_down()


def _schwab_time(tk: str, chain: list[dict]) -> float:
    """Return the published levels' time, said to be Schwab's newest on the chain's contracts."""
    published = level_store.published_levels(tk)
    assert published is not None
    sent = [t for c in chain if (t := sent_at(c)) is not None]
    assert published.levels_ts_utc == max(sent)  # Schwab's times on the chain, never our fetch
    assert published.levels_ts_utc is not None
    return published.levels_ts_utc


def _matrix_answer(body: MatrixAnswer | MatrixUnavailable) -> MatrixAnswer:
    """Return the matrix's answer, said to be the matrix (an unavailable answer has no rows)."""
    assert "rows" in body, body
    return body


def _spy_0dte_twice(
    second: list, first_at: datetime, second_ts: datetime, now: datetime
) -> tuple[MatrixAnswer, MatrixAnswer]:
    """SPY's captured 0DTE chain delivered at `first_at`, then `second` taken at `second_ts`.

    Each with SPY's quote at the capture as its chain spot. Return the matrix of the chain's
    expiry as served after each: at `first_at`, then at `now`, when the second is priced.
    """
    tk, expiry = "SPY", SPY_0DTE.chain[0]["expirationDate"]
    try:
        spot = _chain_spot(tk, _AT_CAPTURE[SPY_0DTE.ticker])
        server._publish_levels(
            tk, read_chain(SPY_0DTE.chain), first_at.timestamp(), chain_spot=spot, now=first_at
        )
        first = _matrix_answer(push_confluence.confluence_payload(tk, expiry, first_at))
        server._publish_levels(
            tk, read_chain(second), second_ts.timestamp(), chain_spot=spot, now=now
        )
        return first, _matrix_answer(push_confluence.confluence_payload(tk, expiry, now))
    finally:
        _forget(tk)


def _store_by_expiry(tk: str, chain: list, spot: float, at: datetime) -> None:
    """`chain` stored as the capture taken at `at`, one capture per expiry, at Schwab's `spot`."""
    by_expiry: dict = {}
    for ct in chain:
        by_expiry.setdefault(str(ct["expirationDate"])[:10], []).append(ct)
    for exp, cts in by_expiry.items():
        store_capture(
            server.get_db().db_path,
            ticker=tk,
            expiry=exp,
            contracts=[dict(c) for c in cts],
            spot=spot,
            chain_spot=spot,
            completeness_basis=CAPTURE_BASIS,
            ts_utc=at.timestamp(),
        )


def _published_0dte() -> level_store.PublishedLevels:
    """SPY's captured 0DTE chain (SPY_0DTE) published by the levels producer.

    Published as the stored capture it is, at Schwab's price in it.
    """
    held = SPY_0DTE
    publish_capture(
        "SPY", held.chain, held.now.timestamp(), held.spot, held.now.date().isoformat(), held.now
    )
    return levels_of("SPY")


def _hold_with(levels: level_store.PublishedLevels, **snap_fields) -> None:
    """`levels` held with its snapshot's `snap_fields` in their place.

    The request reads the expiry it shows on them (push.confluence._matrix).
    """
    level_store.publish("SPY", replace(levels, snap=replace(levels.snap, **snap_fields)))


def _published_matrix(tk: str, fx_chain: list, ts_utc: float, spot: float, expiry: str):
    """One expiry of `tk`'s captured chain, published by the levels producer, as its matrix.

    Every strike's readings, read on the published snapshot (no prior day, no session's visits
    held).
    """
    at = datetime.fromtimestamp(ts_utc, ET)
    try:
        publish_capture(tk, fx_chain, ts_utc, spot, at.date().isoformat(), at)
        published = levels_of(tk)
    finally:
        _forget(tk)
    live = published.snap
    book = next(b for (e, _d), (b, _x) in live.exposure_books.items() if e == expiry)
    assert live.valued_at is not None, tk
    gamma, _unpriced = expiry_gamma(
        [c for c in published.priced_chain if c.expirationDate == expiry],
        live.valued_at,
        sessions=sessions(),
        product=option_close_product(tk),
    )
    return build_matrix(
        book,
        live.charm_by_expiry[expiry],
        side_volatility([c for c in published.priced_chain if c.expirationDate == expiry]),
        spot,
        gamma,
        None,
        {},
        {},
    )


def test_an_expiry_sent_two_day_counts_has_no_count_in_the_matrix_list():
    """INDUCED: one of NFLX's contracts of its first expiry sent one more daysToExpiration.

    The terrain says that expiry's count is not known (daysToExpiration: None), and the matrix's
    list of expiries says the same, never one of the two counts picked.
    """
    chain = [dict(c) for c in NFLX.chain]
    chain[0]["daysToExpiration"] = NFLX.chain[0]["daysToExpiration"] + 1
    snap = compute_terrain(
        NFLX.ticker, read_chain(chain), NFLX.spot, now=NFLX.now, sessions=sessions()
    )
    expiry = NFLX.chain[0]["expirationDate"]
    assert snap.daysToExpiration[expiry] is None
    listed = {
        e["expirationDate"]: e["daysToExpiration"]
        for e in push_confluence._confluence_expiries(snap)
    }
    assert listed[expiry] is None
    assert listed == snap.daysToExpiration


def _rank_worked_out(sizes: dict[float, float | None], strike: float) -> float | None:
    """Return a strike's percentile rank by its definition (docs/derived_register.md, Pressure).

    100 times the share of the other known sizes below it, a tie counting half; a size of 0
    ranks 0; None when it is not known or fewer than two are.
    """
    known = [v for v in sizes.values() if v is not None]
    mine = sizes[strike]
    if mine is None or len(known) < 2:
        return None
    if mine == 0:
        return 0.0
    below, same = sum(v < mine for v in known), sum(v == mine for v in known)
    return 100.0 * (below + (same - 1) / 2) / (len(known) - 1)


def _standing_worked_out(m: Matrix, among: list[float], strike: float) -> float | None:
    """Return a strike's standing pressure by its definition: the mean of its known ranks."""
    oi = {s: m.readings[s].oi for s in among}
    total = {s: m.readings[s].total_gex for s in among}
    ranks = [
        r for r in (_rank_worked_out(oi, strike), _rank_worked_out(total, strike)) if r is not None
    ]
    return sum(ranks) / len(ranks) if ranks else None


def test_a_gamma_schwab_did_not_send_leaves_the_strike_ranked_on_its_open_interest_alone():
    """NFLX's 2027-12-17 expiry (tests/real_chains.py NFLX, captured 2026-10-07).

    As sent, every strike has a total GEX: the contracts Schwab sent with a volatility of -999
    carry the gamma it sent beside it. A strike where Schwab sent no gamma (-999) on a contract
    with open interest has no total GEX, so its standing pressure is its open interest's rank
    alone and names that one input (INDUCED: the $3 call's gamma sent as -999, which none of
    this chain's contracts was); every strike with a total GEX is the mean of both ranks, the
    definition's (operator, messages 130, 131 and 138: matrix decisions 66 and 67).
    """
    expiry, at = _NFLX_2027, NFLX.now.timestamp()
    sent = _published_matrix("NFLX", NFLX.chain, at, NFLX.spot, expiry)
    assert all(r.total_gex is not None for r in sent.readings.values())
    induced = [
        {**c, "gamma": -999.0} if c["symbol"] == "NFLX  271217C00003000" else c for c in NFLX.chain
    ]
    assert induced != NFLX.chain
    m = _published_matrix("NFLX", induced, at, NFLX.spot, expiry)
    blank = [s for s, r in m.readings.items() if r.total_gex is None]
    known = {
        s: r.total_gex
        for s, r in m.readings.items()
        if r.total_gex is not None and r.gamma_here is not None
    }
    assert blank == [3.0] and len(known) > 10
    ranked = pressure(m, m.strikes)
    assert all(ranked[s].standing_inputs == ("open interest",) for s in blank)
    for s in (*blank, *known):
        p = ranked[s]
        assert p.standing_pressure == pytest.approx(_standing_worked_out(m, m.strikes, s)), s
        assert p.ranked_among == len(m.strikes)
    assert all(ranked[s].standing_inputs == ("open interest", "total GEX") for s in known)
    # no look-back is held, so nothing is known to be trading: no active pressure, no imbalance
    assert all(p.active_pressure is None and p.order_imbalance is None for p in ranked.values())
    rows = at_price(window_rows(m, blank, None), m.strikes, None, None, ranked)
    for row in rows:
        score, said = ranked[row["strikePrice"]].standing_pressure, row["standing_pressure_hover"]
        assert score is not None and said is not None
        assert row["standing_pressure_text"] == decimals(score, 0)
        assert "1 of 2 inputs: open interest." in said
    assert all(r["active_pressure_text"] is None and r["active_pressure_reason"] for r in rows)
    assert all(r["order_imbalance_text"] is None and r["order_imbalance_reason"] for r in rows)


def test_the_matrix_says_which_contracts_its_gamma_could_not_price():
    """NFLX's 2027-12-17 expiry (tests/real_chains.py NFLX, captured 2026-10-07).

    Schwab sent -999 for the volatility of some of its contracts with open interest: the gamma
    if the price were at each strike cannot price them, and the matrix's notes say how many it
    left out and why (AGENTS.md rule 7), counted on the raw chain. Nor can the vanna and charm
    the matrix shows by strike: a note each says those, with their open interest.
    """
    expiry = _NFLX_2027
    sent_none = [
        ct
        for ct in NFLX.chain
        if ct["expirationDate"] == expiry and ct["volatility"] == -999 and ct["openInterest"] > 0
    ]
    at = NFLX.now
    try:
        publish_capture("NFLX", NFLX.chain, at.timestamp(), NFLX.spot, at.date().isoformat(), at)
        body = push_confluence.confluence_payload("NFLX", expiry, at)
    finally:
        _forget("NFLX")
    assert sent_none
    assert "notes" in body, body
    assert (
        f"The gamma curve leaves out {len(sent_none)} contracts it cannot price: "
        f"{len(sent_none)} with no volatility."
    ) in body["notes"], body["notes"]
    oi = sum(ct["openInterest"] for ct in sent_none)
    for term in ("vanna", "charm"):
        assert (
            f"Leaves out {len(sent_none)} contracts with open interest whose {term} cannot be"
            f" priced from what Schwab sent (open interest {oi:,})."
        ) in body["notes"], (term, body["notes"])


def test_an_am_settled_expiry_past_the_year_has_its_readings():
    """$SPX's AM-settled 2027-12-17 expiry, captured 2026-10-07.

    The expiry is past the year Schwab's /markets answers: each strike with open interest has
    its charm, its vanna, its gamma if the price were there, and a standing pressure.
    """
    fx = fixture_json("real_spx_chain_2026_10_07_2027_12_17.json")
    tk = server.ticker_storage_key(fx["ticker"])
    expiry = expiration_of(fx["chain"], "2027-12-17")
    m = _published_matrix(tk, fx["chain"], fx["ts_utc"], fx["spot"], expiry)
    held = [s for s, r in m.readings.items() if r.oi]
    assert len(held) > 10
    ranked = pressure(m, m.strikes)
    for s in held:
        r = m.readings[s]
        assert r.charm is not None and r.vanna is not None and r.gamma_here is not None
        assert ranked[s].standing_pressure is not None


#: the sign of a gamma in the industry's words
_GAMMA_WORDS = {-1: "Negative gamma", 1: "Positive gamma"}


def _sign(x: float) -> int:
    return (x > 0) - (x < 0)


def test_each_strike_is_the_expirys_gamma_if_the_price_were_there():
    """SPY's captured 0DTE chain (SPY_0DTE), one expiry, published by the levels producer.

    Each strike's gamma reading is the expiry's net GEX if the price were at that strike, worked
    out from the raw chain outside the program (tests/real_chains.gamma_here_worked_out): the
    producer's map at the snapshot's valuation instant on the convention alone, and every shown
    row with the puts within 1% of the price on no side, for the expiry settles at the next close
    (calc.dealer_position.on_no_side), its words the sign's, a model with the convention said on
    hover.
    """
    held = SPY_0DTE
    expiry = held.chain[0]["expirationDate"]
    assert {c["expirationDate"] for c in held.chain} == {expiry}
    try:
        live = _published_0dte()
        body = _matrix_answer(push_confluence.confluence_payload("SPY", expiry, held.now))
    finally:
        _forget("SPY")
    expected = gamma_here_worked_out(held)
    assert live.snap.valued_at == held.now
    produced, unpriced = expiry_gamma(
        live.priced_chain, held.now, sessions=sessions(), product=option_close_product("SPY")
    )
    assert produced == pytest.approx(expected, rel=1e-9)
    assert unpriced == {} and body["notes"] == [strike_rows.WINDOW_NO_PRICE]
    assert len(body["rows"]) == 11
    near = [
        c["putCall"] == "PUT" and abs(c["strikePrice"] - held.spot) <= 0.01 * held.spot
        for c in held.chain
    ]
    assert 0 < sum(near) < sum(c["putCall"] == "PUT" for c in held.chain)
    taken = [{**c, "openInterest": 0} if n else c for c, n in zip(held.chain, near, strict=True)]
    shown = gamma_here_worked_out(replace(held, chain=taken))
    for row in body["rows"]:
        g = shown[row["strikePrice"]]
        assert row["gamma_here"] == pytest.approx(g, rel=1e-9)
        assert row["gamma_here_text"] == _GAMMA_WORDS[_sign(g)]
        assert row["gamma_here_hover"] is not None, row["strikePrice"]
        assert "dealers long calls, short puts" in row["gamma_here_hover"]
        assert row["gamma_here_reason"] is None


def test_each_shown_strikes_standing_pressure_is_the_mean_rank_of_oi_and_total_gex():
    """SPY's captured 0DTE chain: each shown strike's pressure, worked out from the definition.

    Its standing pressure is the mean of two ranks among the strikes near the price (those within
    one implied move of the live price, and the rows shown): its open interest's and its total
    GEX's (the calls' size plus the puts', which rests on no convention), each 100 times the
    share of the other strikes below it (operator, messages 130, 131 and 138: matrix decisions
    66 and 67). With no look-back held nothing is known to be trading, so the
    active pressure and the order imbalance are "-" with why.
    """
    held = SPY_0DTE
    expiry = held.chain[0]["expirationDate"]
    at = held.now.timestamp()
    try:
        live = _published_0dte()
        body = _matrix_answer(push_confluence.confluence_payload("SPY", expiry, held.now))
        spot, _source, _traded = server.resolve_spot("SPY", now=at)
        move = push_confluence._sigma_root_t(live, "SPY", expiry, held.now)
    finally:
        _forget("SPY")
    matrix = _published_matrix("SPY", held.chain, at, held.spot, expiry)
    shown = [r["strikePrice"] for r in body["rows"]]
    among = near_price(matrix.strikes, spot, move, shown)
    assert set(shown) <= set(among)
    for row in body["rows"]:
        standing = _standing_worked_out(matrix, among, row["strikePrice"])
        assert standing is not None, row["strikePrice"]
        assert row["standing_pressure"] == pytest.approx(standing, rel=1e-9)
        assert row["standing_pressure_text"] == decimals(standing, 0)
        said = row["standing_pressure_hover"]
        assert said is not None
        assert f"ranked among the {len(among)} strikes near the price" in said
        assert "2 of 2 inputs: open interest, total GEX." in said
        assert row["standing_pressure_reason"] is None
        assert row["active_pressure"] is None and row["active_pressure_reason"]
        assert row["order_imbalance"] is None and row["order_imbalance_reason"]
    assert body["peaks"] == {**body["peaks"], **SCORE_PEAKS}


def _matrix_of(tk: str, contracts: list, spot: float, at: datetime):
    """Return the matrix of one expiry's contracts as the levels producer prices them.

    Its book, charm map, each side's volatility and gamma profile at Schwab's `spot`, valued at `at`
    for `tk`'s option close; no prior day and no session's visits held.
    """
    chain, product = read_chain(contracts), option_close_product(tk)
    book, _diag = compute_exposures_by_strike(
        chain, spot=spot, now=at, sessions=sessions(), product=product
    )
    charm = compute_charm_by_strike(chain, spot, now=at, sessions=sessions(), product=product)
    priced, _unpriced = contract_inputs(chain, at, sessions=sessions(), product=product)
    gamma = gamma_at_strikes(priced, book)
    return build_matrix(book, charm, side_volatility(chain), spot, gamma, None, {}, {})


def _expiry(held, expiry: str) -> list:
    return [c for c in held.chain if c["expirationDate"] == expiry]


#: each column the matrix shows: its text, and the reason served beside it when it is missing
_REASONS = {
    "net_gex_text": ("net_reason", "net gamma is missing"),
    "oi_text": ("oi_reason", "open interest is missing"),
    "dex_text": ("dex_reason", "delta exposure is missing"),
    "vanna_text": ("vanna_reason", "vanna is missing"),
    "iv_legs_text": ("iv_reason", IV_REASON),
    "charm_text": ("charm_reason", "charm is missing"),
}


def test_each_missing_column_says_why_and_an_unreported_count_is_not_called_zero():
    """Every row of two books: a column with no value serves its reason, one with a value none.

    NFLX's 2027-12-17 expiry (tests/real_chains.py NFLX), where Schwab sent -999 for some
    contracts' Greeks; and SPY's 2026-10-22 close capture (SPY_CLOSE) with, INDUCED until a
    capture holds it, the totalVolume of the call at the lowest strike with no open interest and
    no volume left out, and the openInterest of the call at the next such strike. Those two show
    "-" for the count not reported, never 0; the other untraded strikes show the 0 Schwab sent.
    """
    untraded = sorted(
        {
            c["strikePrice"]
            for c in SPY_CLOSE.chain
            if all(
                d["openInterest"] == 0 and d["totalVolume"] == 0
                for d in SPY_CLOSE.chain
                if d["strikePrice"] == c["strikePrice"]
            )
        }
    )
    no_volume, no_oi = untraded[0], untraded[1]
    spy = []
    for c in _expiry(SPY_CLOSE, _CLOSE_EXPIRY):
        row = dict(c)
        if row["putCall"] == "CALL" and row["strikePrice"] == no_volume:
            row.pop("totalVolume")
        if row["putCall"] == "CALL" and row["strikePrice"] == no_oi:
            row.pop("openInterest")
        spy.append(row)
    nflx = _matrix_of("NFLX", _expiry(NFLX, _NFLX_2027), NFLX.spot, NFLX.now)
    close = _matrix_of("SPY", spy, SPY_CLOSE.spot, SPY_CLOSE.now)
    # the two captures above hold no quotes, so no side has a bid and every volatility is "-";
    # SPY's chain of 2026-11-12 holds them (real_chains.quoted): its front expiry's volatilities
    real = quoted("spy")
    front = min(c["expirationDate"] for c in real.chain)
    with_bids = _matrix_of("SPY", _expiry(real, front), real.spot, real.now)
    rows = [
        *window_rows(nflx, nflx.strikes, None),
        *window_rows(close, close.strikes, None),
        *window_rows(with_bids, with_bids.strikes, None),
    ]
    for row in rows:
        for text, (reason, words) in _REASONS.items():
            assert row[reason] == (words if row[text] is None else None), (row["strikePrice"], text)
    for text in _REASONS:
        assert any(r[text] is None for r in rows) and any(r[text] is not None for r in rows), text
    # the two ratios: over a count of 0 there is no ratio and the cell says that, a 0 being a
    # value; "missing" is said only when a count was not reported (the shared rules: zero is a
    # value, missing is unknown; the audit of 2026-12-09, D7; operator, message 138)
    said: dict[str, set[str | None]] = {"pc_vol_reason": set(), "vol_oi_reason": set()}
    for matrix in (nflx, close, with_bids):
        for row in window_rows(matrix, matrix.strikes, None):
            r = matrix.readings[row["strikePrice"]]
            no_call = r.volume_legs is not None and r.volume_legs[0] == 0
            want_pc = NO_CALL_VOLUME if no_call else "put/call volume is missing"
            want_oi = NO_OPEN_INTEREST if r.oi == 0 else "volume/open interest is missing"
            assert row["pc_vol_reason"] == (want_pc if row["pc_vol_text"] is None else None)
            assert row["vol_oi_reason"] == (want_oi if row["vol_oi_text"] is None else None)
            said["pc_vol_reason"].add(row["pc_vol_reason"])
            said["vol_oi_reason"].add(row["vol_oi_reason"])
    assert said["pc_vol_reason"] == {None, NO_CALL_VOLUME, "put/call volume is missing"}
    assert said["vol_oi_reason"] == {None, NO_OPEN_INTEREST, "volume/open interest is missing"}
    counts = {
        r["strikePrice"]: (r["oi_text"], r["volume_hover"])
        for r in window_rows(close, close.strikes, None)
        if r["strikePrice"] in untraded
    }
    zero = "Today: calls 0 · puts 0"
    assert counts == {
        s: (None, zero) if s == no_oi else ("0", None) if s == no_volume else ("0", zero)
        for s in untraded
    }


def test_the_oi_change_says_which_days_open_interest_is_missing():
    """INDUCED on SPY's 2026-10-22 close capture: the book held as its own prior day.

    The change since the prior day is "-" with why: no prior day held; else today's open
    interest at the strike not reported; else the prior day's (register audit, task 3 row 18).
    The prior day is never said to be missing while it is held.
    """
    rows = _expiry(SPY_CLOSE, _CLOSE_EXPIRY)
    strike = rows[0]["strikePrice"]
    unsent = [{k: v for k, v in r.items() if k != "openInterest"} for r in rows[:1]] + rows[1:]
    at, spot = SPY_CLOSE.now, SPY_CLOSE.spot

    def book(contracts: list) -> dict:
        return compute_exposures_by_strike(
            read_chain(contracts), spot=spot, now=at, sessions=sessions()
        )[0]

    def reason(today: list, prior: dict | None) -> tuple:
        matrix = build_matrix(book(today), {}, {}, spot, {}, prior, {}, {})
        (row,) = window_rows(matrix, [strike], None)
        return row["oi_change_text"], row["oi_change_reason"]

    assert reason(rows, book(rows)) == ("0", None)
    assert reason(rows, None) == (None, "no prior day's chain is held")
    assert reason(unsent, book(rows)) == (None, "today's open interest is missing")
    assert reason(rows, book(unsent)) == (None, "the prior day's open interest is missing")
    # INDUCED: the prior day held, listing no contract at the strike: the strike is new, which
    # is no change and nothing missing
    unlisted = [r for r in rows if r["strikePrice"] != strike]
    assert reason(rows, book(unlisted)) == ("new", None)


def test_a_negative_gamma_is_taken_as_sent_in_both_legs():
    """SPY's captured 0DTE chain (SPY_0DTE), the call at the strike nearest the price INDUCED.

    Its gamma made negative (no capture holds a negative gamma; Schwab's -999 stays not sent
    in the reader). AGENTS rule 2: a gamma is taken as sent whatever its size, so that strike's
    net gamma, and its total in the standing pressure (the two legs' sizes added), come from
    both legs as sent: each leg gamma x open interest x multiplier x price^2 x 1%, worked out
    here from the raw chain.
    """
    held = SPY_0DTE
    strike = min({c["strikePrice"] for c in held.chain}, key=lambda k: abs(k - held.spot))
    chain = []
    for c in held.chain:
        row = dict(c)
        if row["strikePrice"] == strike and row["putCall"] == "CALL":
            row["gamma"] = -abs(row["gamma"])
        chain.append(row)
    legs = {
        side: sum(
            c["gamma"] * c["openInterest"] * c["multiplier"] * held.spot * held.spot * 0.01
            for c in chain
            if c["strikePrice"] == strike and c["putCall"] == side
        )
        for side in ("CALL", "PUT")
    }
    call, put = legs["CALL"], legs["PUT"]
    assert call < 0 < put
    matrix = _matrix_of("SPY", chain, held.spot, held.now)
    readings = matrix.readings[strike]
    assert readings.net_gex == pytest.approx(call - put, rel=1e-12)
    assert readings.total_gex == pytest.approx(abs(call) + abs(put), rel=1e-12)
    ranked = pressure(matrix, matrix.strikes)[strike]
    assert ranked.standing_inputs == ("open interest", "total GEX")
    assert ranked.standing_pressure == pytest.approx(
        _standing_worked_out(matrix, matrix.strikes, strike), rel=1e-12
    )
    row = window_rows(matrix, [strike], None)[0]
    assert row["net_gex"] == pytest.approx(call - put, rel=1e-12)
    assert row["net_gex_text"] == screen_text(call - put, "dollars")
    assert row["net_reason"] is None


def _publish_close(tk: str = "SPY") -> level_store.PublishedLevels:
    """SPY's 2026-10-22 close capture, published as the stored capture it is, at Schwab's price."""
    held = SPY_CLOSE
    publish_capture(
        tk, held.chain, held.now.timestamp(), held.spot, held.now.date().isoformat(), held.now
    )
    return levels_of(tk)


def test_the_matrix_reads_the_priced_book_and_the_open_interest_as_sent():
    """SPY's 2026-10-22 close capture, its same-day expiry.

    The matrix reads the book the publication priced, each row's net gamma that book's own
    number (millions, two decimals, signed), and its open interest the calls' and the puts'
    as Schwab sent them, the two on hover.
    """
    try:
        live = _publish_close()
        book = live.snap.exposure_books[(_CLOSE_EXPIRY, 0.0)][0]
        body = push_confluence.confluence_payload("SPY", _CLOSE_EXPIRY, SPY_CLOSE.now)
    finally:
        level_store._levels.pop("SPY", None)
    assert body["available"] is True
    assert body["expirationDate"] == _CLOSE_EXPIRY
    sent = {
        (c["strikePrice"], c["putCall"]): c["openInterest"]
        for c in SPY_CLOSE.chain
        if c["expirationDate"] == _CLOSE_EXPIRY
    }
    traded = {
        (c["strikePrice"], c["putCall"]): c["totalVolume"]
        for c in SPY_CLOSE.chain
        if c["expirationDate"] == _CLOSE_EXPIRY
    }
    checked = held = 0
    for row in body["rows"]:
        bucket = book[row["strikePrice"]]
        # a whole strike shows no decimals, one with a fraction its own (docs/decisions.md)
        assert row["strikePrice_text"] == strike_text(row["strikePrice"])
        net = bucket_metric(bucket, "net_gex_1pct")
        if net is not None and abs(net) >= 5_000:
            assert row["net_gex_text"] == screen_text(net, "dollars")
            assert body["peaks"]["net_gex"] is not None, row["strikePrice"]
            assert row["net_gex"] == net and abs(net) <= body["peaks"]["net_gex"]
            checked += 1
        calls, puts = sent[(row["strikePrice"], "CALL")], sent[(row["strikePrice"], "PUT")]
        assert row["oi"] == calls + puts
        assert row["oi_hover"] == f"Open interest: calls {calls:,} · puts {puts:,}"
        # the legs the selected strike's split bar is drawn by: Schwab's two counts, as sent
        assert row["oi_legs"] == [calls, puts]
        assert row["volume_legs"] == [
            traded[(row["strikePrice"], side)] for side in ("CALL", "PUT")
        ]
        held += calls + puts > 0
    assert checked > 5 and held > 5


def test_each_key_level_is_a_tag_on_the_row_of_its_nearest_strike():
    """SPY's 2026-10-22 close capture: the server, not the page, places each level.

    Each key level inside the shown strikes is a tag on the row of the strike nearest its price
    (the lower on a tie, decision 64 O-5), saying its own price, the option levels with "no record
    yet" for a hold rate; a level above the highest strike or below the lowest is listed past
    them. An answer with no chain has no rows and no levels.
    """
    try:
        live = _publish_close()
        body = _matrix_answer(
            push_confluence.confluence_payload("SPY", _CLOSE_EXPIRY, SPY_CLOSE.now)
        )
    finally:
        level_store._levels.pop("SPY", None)
    top, bottom = body["rows"][0]["strikePrice"], body["rows"][-1]["strikePrice"]
    assert top > bottom, "the rows run highest strike first"
    assert all(lv["key_level_price"] > top for lv in body["levels_above"])
    assert all(lv["key_level_price"] < bottom for lv in body["levels_below"])
    strikes = [r["strikePrice"] for r in body["rows"]]
    tagged = {r["strikePrice"]: [t["text"] for t in r["tags"]] for r in body["rows"]}
    # this close's key levels all sit inside its strikes; one past them is
    # tests/test_matrix_key_levels_v1.py's (SPY's and AMZN's 2026-11-12)
    call = live.snap.call_wall
    assert call is not None
    assert bottom <= call <= top
    nearest = min(strikes, key=lambda s: (abs(s - call), s))
    assert f"Gamma Call {price_text(call)}" in tagged[nearest]
    for row in body["rows"]:
        for tag in row["tags"]:
            price = float(tag["text"].rsplit(" ", 1)[1])
            assert row["strikePrice"] == min(strikes, key=lambda s: (abs(s - price), s))
            if tag["lane"] == "options":
                assert tag["hover"].endswith("hold rate: no record yet")
    _forget("ZZNOCHAIN")
    none = push_confluence.confluence_payload("ZZNOCHAIN", None, SPY_CLOSE.now)
    assert none["available"] is False and "rows" not in none
    assert none["levels_above"] == none["levels_below"] == []


def test_the_prior_close_has_no_hold_rate_while_a_start_holds_the_posted_levels(tmp_path):
    """SPY's 2026-10-22 close capture beside its price levels as a start holds them, posted.

    SPY's daily answer as the daemon recorded it on 2026-11-10 (its candle of 2026-10-21, the
    prior day) through the bar writer's reader, SPY's levels for 2026-10-22 built by their
    producer from it and no 1-minute bar (no volume profile, as an index's), posted to the
    Recorder and read back as a start reads them (server._load_posted_price_levels). While those
    are the levels held, the prior close's tag says "no record yet" for its hold rate: the hold
    rates are counted from bars a start may still be reading back (push.liquidity.held_counts).
    """
    daily = fixture_json("real_spy_day_fields_and_daily_candles_2026_11_10.json")["daily"]
    recorder(tmp_path / "ed.db")
    try:
        server._write_price_history(
            {"ticker": "SPY", "history_series": "1d", "pricehistory": daily}
        )
        server._publish_price_levels("SPY", SPY_CLOSE.now)  # posted to the Recorder
        forget_bars("SPY")  # the restart: nothing held
        held = server._load_posted_price_levels(tmp_path / "ed.db")
        _publish_close()
        body = _matrix_answer(
            push_confluence.confluence_payload("SPY", _CLOSE_EXPIRY, SPY_CLOSE.now)
        )
    finally:
        ofs.bind_daemon(None)
        forget_bars("SPY")
        level_store._levels.pop("SPY", None)
    tags = [
        t
        for t in [*(t for r in body["rows"] for t in r["tags"]), *body["levels_above"]]
        + body["levels_below"]
        if t["abbrev"] == "PDC"
    ]
    prior_close = [  # the newest candle before the session: 2026-10-21's
        c for c in daily["candles"] if et_date(c["datetime"] / 1000) < SPY_CLOSE.now.date()
    ][-1]
    assert held == 1
    assert [t["key_level_price"] for t in tags] == [prior_close["close"]]
    assert tags[0]["hover"].endswith("hold rate: no record yet")


def test_a_zero_book_is_zero_charm_and_the_wall_is_drawn_at_its_own_price():
    """SPY's 2026-10-22 close capture: a strike with open interest 0 everywhere has charm 0.

    A strike whose every contract Schwab sent with open interest 0 is 0 on the charm map (its
    one producer), and its charm reading is that 0; with no charm entry it is not known. The
    publication's largest call gamma strike is a level at its own price, in the options lane,
    its text two decimals.
    """
    zero_oi = sorted(
        k
        for k in {c["strikePrice"] for c in SPY_CLOSE.chain}
        if all(c["openInterest"] == 0 for c in SPY_CLOSE.chain if c["strikePrice"] == k)
    )
    strike = zero_oi[0]
    inside = datetime(2026, 10, 22, 15, 0, tzinfo=ET)  # before the close: charm has time
    legs = read_chain([c for c in SPY_CLOSE.chain if c["strikePrice"] == strike])
    charm = compute_charm_by_strike(legs, SPY_CLOSE.spot, now=inside, sessions=sessions())
    assert charm == {
        strike: {
            "call_charm": 0.0,
            "put_charm": 0.0,
            "net_charm": 0.0,
            "left_out_count": 0,
            "left_out_oi": 0.0,
            "not_known": 0,
        }
    }
    try:
        live = _publish_close()
        bucket = live.snap.exposure_books[(_CLOSE_EXPIRY, 0.0)][0][strike]
        body = _matrix_answer(
            push_confluence.confluence_payload("SPY", _CLOSE_EXPIRY, SPY_CLOSE.now)
        )
    finally:
        level_store._levels.pop("SPY", None)

    def charm_of(c):
        return readings(
            strike, bucket, c, (None, None), SPY_CLOSE.spot, None, None, False, None, NOT_HELD
        ).charm

    assert charm_of(charm[strike]) == 0.0
    assert charm_of(None) is None
    walls = [tag for tag in rail_levels(body) if tag["text"].startswith("Gamma Call ")]
    assert [(w["text"], w["lane"]) for w in walls] == [
        (f"Gamma Call {price_text(live.snap.call_wall)}", "options")
    ]


def test_a_served_strike_with_no_open_interest_shows_zero_charm_and_zero_counts():
    """SPY's 2026-10-14 expiry as the console served it 2026-10-01 08:59:47 ET.

    From tests/fixtures/real_spy_2026_10_14_chain_oi_zero.json: strikes 761 to 764, inside the
    window, have open interest 0 on both legs and no volume. Each one's charm on the matrix is
    0.00, not missing, and its open interest, volume and net gamma the 0 Schwab sent, values,
    never "-". The served chain carries no interest rate or dividend yield, so the gamma if the
    price were there is not known: "-" with why. A strike with nothing there ranks 0, a value.
    """
    fx = json.loads(
        (
            Path(__file__).resolve().parent / "fixtures" / "real_spy_2026_10_14_chain_oi_zero.json"
        ).read_text(encoding="utf-8")
    )
    at = datetime.fromtimestamp(fx["chain_as_of_ts_utc"], ET)
    zero = {
        k
        for k in {c["strikePrice"] for c in fx["contracts"]}
        if all(c["openInterest"] == 0 for c in fx["contracts"] if c["strikePrice"] == k)
    }
    # STAND-IN: the served copy kept only the fields the exposure book reads, so Schwab's own
    # time on each contract (quoteTimeInLong) is the chain's time it was served with
    timed = [
        {**c, "quoteTimeInLong": round(fx["chain_as_of_ts_utc"] * 1000)} for c in fx["contracts"]
    ]
    try:
        publish_capture(
            "SPY",
            timed,
            fx["chain_as_of_ts_utc"],
            fx["priced_at_spot"],
            at.date().isoformat(),
            at,
        )
        expiry = expiration_of(fx["contracts"], fx["expiry"])
        body = _matrix_answer(push_confluence.confluence_payload("SPY", expiry, at))
    finally:
        level_store._levels.pop("SPY", None)
    shown = [r for r in body["rows"] if r["strikePrice"] in zero]
    assert len(shown) >= 4
    assert all(r["charm_text"] == "0" and r["charm_reason"] is None for r in shown)
    assert all(
        r["oi_text"] == "0" and r["volume_hover"] == "Today: calls 0 · puts 0" for r in shown
    )
    assert all(r["net_gex"] == 0 and r["net_gex_text"] is not None for r in shown)
    assert all(c.get("interestRate") is None for c in fx["contracts"])
    assert all(r["gamma_here"] is None and r["gamma_here_reason"] for r in body["rows"])
    assert all(r["standing_pressure"] == 0 and r["standing_pressure_text"] == "0" for r in shown)


def _around(listed: list[float], price: float) -> list[float]:
    """Return the window as defined for every per-strike panel.

    docs/DATA_FLOW.md "Strike windows", Auto: the eleven listed strikes centred on the one
    nearest the price, held inside the list, lowest first.
    """
    on = min(range(len(listed)), key=lambda i: abs(listed[i] - price))
    first = min(max(0, on - 5), len(listed) - 11)
    return listed[first : first + 11]


def _close_then_print(quote: dict) -> MatrixAnswer:
    """SPY's 2026-10-22 close capture, then `quote`, a print of SPY's after it.

    The print is taken in by the plane and made the price row by the daemon's own function.
    Return the matrix of the capture's same-day expiry as served when the print was received.
    """
    tk, at = "SPY", datetime.fromtimestamp(quote["ts_recv"], ET)
    try:
        _publish_close(tk)
        _chain_spot(tk, quote)
        return _matrix_answer(push_confluence.confluence_payload(tk, _CLOSE_EXPIRY, at))
    finally:
        _forget(tk)


def _close_strikes() -> list[float]:
    """Return the strikes listed on SPY's 2026-10-22 close capture for that day, lowest first."""
    return sorted(
        {float(c["strikePrice"]) for c in SPY_CLOSE.chain if c["expirationDate"] == _CLOSE_EXPIRY}
    )


def test_with_no_live_price_the_window_is_the_chains_middle_and_says_so():
    """IWM's same-day expiry captured 2026-10-23 15:37:16 ET, with no live price held.

    Priced at the underlyingPrice Schwab sent in it, 276.00, with no live price held: the rows
    are the eleven middle strikes of the chain, not those around the chain's price, and the
    notes say why (operator 2026-10-29: one window for every per-strike panel).
    """
    fx = _IWM_ON_A_STRIKE
    tk, at = fx["ticker"], datetime.fromtimestamp(fx["ts_utc"], ET)
    listed = sorted({float(c["strikePrice"]) for c in fx["chain"]})
    try:
        publish_capture(tk, fx["chain"], fx["ts_utc"], fx["spot"], at.date().isoformat(), at)
        expiry = expiration_of(fx["chain"], "2026-10-23")
        body = _matrix_answer(push_confluence.confluence_payload(tk, expiry, at))
    finally:
        _forget(tk)
    on, middle = listed.index(fx["spot"]), len(listed) // 2
    assert abs(on - middle) > 10
    assert "priced_at_spot" not in body and "spot" not in body  # the price is the price row's
    assert sorted(r["strikePrice"] for r in body["rows"]) == listed[middle - 5 : middle + 6]
    assert body["notes"][-1] == strike_rows.WINDOW_NO_PRICE
    assert not any(r["spot_line"] for r in body["rows"])


def test_the_window_follows_the_live_price_off_the_chains_price():
    """SPY's 2026-10-22 close capture and SPY's first print after it a whole strike away.

    The capture is priced at Schwab's price in it; the print (SPY_PRINT_A_STRIKE_AWAY) is taken
    in by the plane and made the price row by the daemon's own function: the window is every
    panel's, centred on the strike nearest that live price, not on the price the chain was
    ranked at (operator 2026-10-29).
    """
    quote = SPY_PRINT_A_STRIKE_AWAY
    live = quote["content"]["LAST_PRICE"]
    body = _close_then_print(quote)
    listed = _close_strikes()
    assert "priced_at_spot" not in body and "spot" not in body  # the price is the price row's
    assert (
        sorted(r["strikePrice"] for r in body["rows"])
        == _around(listed, live)
        != _around(listed, SPY_CLOSE.spot)
    )


def test_a_price_on_a_strike_has_its_spot_line_there_and_a_rounded_distance_keeps_its_sign():
    """SPY's 2026-10-22 close capture, and SPY's first print after it on one of its strikes.

    The print (LAST_PRICE 764.00, received 16:33:27 ET) is taken in by the plane and made the
    price row by the daemon's own function: the window is that strike and the five listed
    strikes each side of it, and the spot line is that strike's row, not the one above it. Each
    row's distance is its strike less the price, signed, and that strike's 0.00 unsigned (no
    direction). For a price a rounding above it (INDUCED), whose spot line is the strike above,
    that strike is 0.004 below the price: "-0.00", its true direction kept (operator, message
    461: "a bank never shows a debit as +0.00").
    """
    quote = _SPY_PRINT_ON_A_STRIKE
    on = quote["content"]["LAST_PRICE"]
    body = _close_then_print(quote)
    listed = _close_strikes()
    k = listed.index(on)
    assert k >= 5
    assert sorted(r["strikePrice"] for r in body["rows"]) == listed[k - 5 : k + 6]
    assert [r["strikePrice"] for r in body["rows"] if r["spot_line"]] == [on]
    assert [r["distance_text"] for r in body["rows"]] == [
        signed(r["strikePrice"] - on, 2) for r in body["rows"]
    ]
    # each row's heading, whole: its strike and its distance (AGENTS.md rule 4)
    assert [r["heading_said"] for r in body["rows"]] == [
        f"{r['strikePrice_text']} · {r['distance_text']} points from the price"
        for r in body["rows"]
    ]
    # INDUCED: no live price, so no distance: the heading is the strike alone, never "-" inside
    unpriced = at_price(body["rows"], listed, None, None, {})
    assert [r["heading_said"] for r in unpriced] == [r["strikePrice_text"] for r in unpriced]
    above = on + 0.004  # INDUCED: a LAST_PRICE a rounding above the strike (four decimals sent)
    nudged = at_price(body["rows"], listed, above, None, {})
    assert [r["distance_text"] for r in nudged] == [
        signed(r["strikePrice"] - above, 2) for r in nudged
    ]
    assert next(r for r in nudged if r["strikePrice"] == on)["distance_text"] == "-0.00"
    assert [r["strikePrice"] for r in nudged if r["spot_line"]] == [listed[k + 1]]


def test_a_price_above_every_listed_strike_has_no_spot_line():
    """SPY's 2026-10-07 chain as captured here and SPY's first kept print above all its strikes.

    The chain's 20 strikes nearest the price, 767 to 786, and SPY's first kept print above all
    of them (LAST_PRICE 787.5169, received 2026-10-23 17:09:50 ET): no listed strike is at or
    above the price, so no row carries the spot line; every row's distance is from that price.
    """
    held, price = SPY_0DTE, _SPY_PRINT_ABOVE["content"]["LAST_PRICE"]
    chain = read_chain(held.chain)
    book, _diag = compute_exposures_by_strike(
        chain, spot=held.spot, now=held.now, sessions=sessions(), product=INDEX_OPTIONS
    )
    matrix = build_matrix(book, {}, side_volatility(chain), held.spot, {}, None, {}, {})
    rows = window_rows(matrix, _around(matrix.strikes, price), None)
    assert price > max(matrix.strikes)
    assert under_strike(price, matrix.strikes) is None
    shown = at_price(rows, matrix.strikes, price, None, {})
    assert [r["distance_text"] for r in shown] == [
        signed(r["strikePrice"] - price, 2) for r in rows
    ]
    assert shown and not any(r["spot_line"] for r in shown)
    assert all("spot_line" not in r for r in rows), "the rows given are not changed"


#: Sunday 2026-10-11, after MRVL's front expiry (2026-10-09) passed
_SUNDAY = datetime(2026, 10, 11, 12, 0, tzinfo=ET)
#: the answers tests/e2e/console-confluence.spec.js draws, kept equal to the route's own
#: (mrvl_answers), never hand written; tests/conftest.py, imported first, sets the tests'
#: environment:
#:   python -c "import tests.conftest, tests.test_data_path_confluence_v1 as t
#:   t.write_mrvl_e2e_fixture()"
_MRVL_ANSWERS = _FX / "real_mrvl_confluence_payloads_2026_10_07.json"
#: MRVL's front expiry on its 2026-10-07 chain, Friday 2026-10-09, as Schwab sent it
_MRVL_FRONT = expiration_of(MRVL.chain, "2026-10-09")


def _publish_mrvl() -> None:
    """MRVL's full chain, published as the stored capture it is, at the price Schwab sent."""
    publish_capture(
        "MRVL", MRVL.chain, MRVL.now.timestamp(), MRVL.spot, MRVL.now.date().isoformat(), MRVL.now
    )


def mrvl_answers() -> dict:
    """Return the confluence panel on MRVL's published chain, no live price row.

    Its first two expiries asked
    at the capture instant, and the front one asked on Sunday, after it passed. The daemon's last
    status stands, its round of the watchlist reported (ROUND_SEC), its feed down: none left by
    another test decides the verdict.
    """
    lmp.record_feed_heartbeat(daemon_status(MRVL.now.timestamp(), chain_round_sec=ROUND_SEC))
    mark_feed_down()
    try:
        _publish_mrvl()
        by_expiry = {
            e: push_confluence.confluence_payload("MRVL", e, MRVL.now)
            for e in (_MRVL_FRONT, expiration_of(MRVL.chain, "2026-10-16"))
        }
        front_passed = push_confluence.confluence_payload("MRVL", _MRVL_FRONT, _SUNDAY)
    finally:
        level_store._levels.pop("MRVL", None)
    return json.loads(
        json.dumps(
            {
                "source": "/api/confluence (push.confluence.confluence_payload) on MRVL's full "
                "chain captured 2026-10-07 10:31:20 ET (tests/fixtures/real_mrvl_full_chain_"
                "2026_10_07.json), published as the stored capture at the price Schwab sent; no "
                "live price row (spot absent). by_expiry: each expiry asked at the capture "
                "instant; front_passed: the front expiry asked on Sunday 2026-10-11, after it "
                "passed. Written by tests/test_data_path_confluence_v1.py write_mrvl_e2e_fixture.",
                "by_expiry": by_expiry,
                "front_passed": front_passed,
            }
        )
    )


def test_each_row_has_its_gamma_over_every_expiry_and_each_sides_volume_over_open_interest():
    """MRVL's full chain of 2026-10-07, its front expiry's rows.

    A row's net gamma over every expiry is the levels' own per-strike number: the sum of the
    strike's net gamma in each expiry's book, and at most strikes not the chosen expiry's alone.
    Each side's volume over open interest is Schwab's totalVolume over its openInterest for that
    contract; a side with no open interest is "-", never 0 or infinity.
    """
    try:
        _publish_mrvl()
        live = levels_of("MRVL")
        body = _matrix_answer(push_confluence.confluence_payload("MRVL", _MRVL_FRONT, MRVL.now))
    finally:
        level_store._levels.pop("MRVL", None)
    sent = {
        (c["strikePrice"], c["putCall"]): (c["totalVolume"], c["openInterest"])
        for c in MRVL.chain
        if c["expirationDate"] == _MRVL_FRONT
    }
    apart = 0
    for row in body["rows"]:
        strike = row["strikePrice"]
        parts = [
            bucket_metric(book[strike], "net_gex_1pct")
            for book, *_rest in live.snap.exposure_books.values()
            if strike in book
        ]
        assert len(parts) > 1, "the strike is listed in more than one expiry: not vacuous"
        whole = sum(p for p in parts if p is not None)
        assert row["net_gex_all"] == pytest.approx(whole, rel=1e-9)
        assert row["net_gex_all_reason"] is None
        if abs(whole) >= 5_000:
            assert row["net_gex_all_text"] == screen_text(whole, "dollars")
        apart += row["net_gex_all"] != row["net_gex"]
        for i, side in enumerate(("CALL", "PUT")):
            volume, oi = sent[(strike, side)]
            want = volume / oi if oi else None
            assert row["vol_oi_legs"][i] == want
            assert row["vol_oi_legs_text"][i] == (None if want is None else f"{want:,.2f}")
    assert apart > 5


def write_mrvl_e2e_fixture() -> None:
    """Regeneration utility (never called by a test).

    Schwab's /markets answers held as the tests
    hold them (tests/conftest.py), then the route's answers written to the browser test's
    fixture.
    """
    for a in json.loads(MARKETS_ANSWERS.read_text(encoding="utf-8"))["answers"].values():
        if a["status"] == 200:
            record_markets(json.loads(a["body"]))
    _MRVL_ANSWERS.write_text(json.dumps(mrvl_answers(), indent=1) + "\n", encoding="utf-8")


def test_the_mrvl_answers_the_browser_draws_are_the_routes_own_with_every_peak():
    """The confluence browser test's answers are the route's on MRVL's captured chain.

    Each column's shading number and peak served beside its text. Every key and text equal; a
    number to its last digits (MRVL's GRC, a level of the gamma curve, differs in its 17th
    digit between Windows and Linux).
    """
    served = mrvl_answers()
    assert _same(json.loads(_MRVL_ANSWERS.read_text(encoding="utf-8")), served), (
        "drifted from the route; regenerate with write_mrvl_e2e_fixture()"
    )
    front = served["by_expiry"][_MRVL_FRONT]
    # every shaded column's peak, the scores' and the imbalance's too (the page holds none)
    assert set(front["peaks"]) == (
        Shades.__required_keys__
        | set(SCORE_PEAKS)
        | {*obligations.SCALED, *obligations.FIXED_PEAKS}
        | {*LEG_PEAKS, *ROW_PEAKS}
    )
    assert SCORE_PEAKS == {
        "standing_pressure": 100.0,
        "active_pressure": 100.0,
        "order_imbalance": 1.0,
    }
    assert any(r["net_gex"] is not None and r["net_gex"] < 0 for r in front["rows"])
    # a column drawn a side: its peak is the largest of either side among the rows shown
    rows = front["rows"]
    for key in ("oi_legs", "volume_legs"):
        assert front["peaks"][key] == max(n for r in rows for n in r[key] if n is not None)
    assert front["peaks"]["net_gex_all"] == max(
        abs(r["net_gex_all"]) for r in rows if r["net_gex_all"] is not None
    )
    # the hedging flow of the day's trades reads against the strikes shown too, never the
    # whole expiry's largest
    flows = [abs(r["flow"]) for r in rows if r["flow"] is not None]
    assert front["peaks"]["flow"] == (max(flows) if flows else None)
    # a column with no value at any strike shown has no peak: nothing is shaded against 0
    assert all(r["traded_now"] is None for r in rows) and front["peaks"]["traded_now"] is None


def test_a_passed_expiry_is_not_the_one_the_matrix_opens_on():
    """MRVL's full chain captured Wednesday 2026-10-07 still holds Friday's 2026-10-09 expiry.

    On Sunday, with no expiry chosen (All Expirations), the matrix ranks the front one still
    open: the matrix ranks one expiry, its preset set by that expiry's days to expiration. Friday's
    expiry chosen is said, never answered with the next one's ranking.
    """
    tk = "MRVL"
    listed = sorted({c["expirationDate"] for c in MRVL.chain})
    try:
        _publish_mrvl()
        opened = push_confluence.confluence(tk, _SUNDAY, {"expirationDate": None, "centre": None})
        asked = push_confluence.confluence(
            tk, _SUNDAY, {"expirationDate": listed[0], "centre": None}
        )
        unread = push_confluence.confluence(tk, _SUNDAY, {})
        uncentred = push_confluence.confluence(tk, _SUNDAY, {"expirationDate": None})
        miscentred = push_confluence.confluence(
            tk, _SUNDAY, {"expirationDate": None, "centre": "305"}
        )
    finally:
        level_store._levels.pop(tk, None)
    assert listed[:2] == [_MRVL_FRONT, expiration_of(MRVL.chain, "2026-10-16")]
    assert (opened["available"], opened.get("expirationDate")) == (True, listed[1])
    assert "expiries" not in opened  # the page's one dropdown lists them, not the matrix
    assert (asked["available"], asked.get("expirationDate")) == (False, _MRVL_FRONT)
    assert asked["reason"] == "the chain lists no open contracts for 10/09/2026"
    assert "rows" not in asked
    assert unread["reason"] == "the request names no expirationDate"
    # a centre not sent is not a centre of None; one that is no strike is said (centre_asked)
    assert (uncentred["available"], uncentred["reason"]) == (False, "the window names no centre")
    assert miscentred["reason"] == "centre '305' is not a strike"


def test_the_matrix_reads_the_expiry_charm_map_and_does_not_rebuild_it():
    """Charm is the map the book stored for this expiry.

    SPY's captured 0DTE chain valued an hour
    before its capture is a different charm map than the chain valued at its capture would build;
    stored with the book, it is the charm on the matrix (thousands, two decimals, signed).
    """
    held = SPY_0DTE
    chain = read_chain(held.chain)
    expiry = held.chain[0]["expirationDate"]
    book, _diag = compute_exposures_by_strike(
        chain, spot=held.spot, now=held.now, sessions=sessions(), product=INDEX_OPTIONS
    )
    earlier = compute_charm_by_strike(
        chain,
        held.spot,
        now=held.now - timedelta(hours=1),
        sessions=sessions(),
        product=INDEX_OPTIONS,
    )
    at_capture = compute_charm_by_strike(
        chain, held.spot, now=held.now, sessions=sessions(), product=INDEX_OPTIONS
    )
    strike = min(book, key=lambda s: abs(s - held.spot))
    try:
        levels = _published_0dte()
        _hold_with(levels, charm_by_expiry=levels.snap.charm_by_expiry | {expiry: earlier})
        body = _matrix_answer(push_confluence.confluence_payload("SPY", expiry, held.now))
    finally:
        level_store._levels.pop("SPY", None)
    row = next(r for r in body["rows"] if r["strikePrice"] == strike)
    assert earlier[strike]["net_charm"] != at_capture[strike]["net_charm"]
    net_charm = earlier[strike]["net_charm"]
    assert net_charm is not None, strike
    assert row["charm_text"] == screen_text(net_charm, "compact")


def test_each_sides_volatility_is_schwabs_as_sent_and_a_bid_of_0_reads_dash():
    """A strike's volatility is its call's and its put's, each Schwab's VOLATILITY as sent.

    Never blended (operator, message 116). A side whose BID_PRICE is 0 or not sent reads "-"
    (Cboe's VIX method counts only an option with a non-zero bid, docs/SOURCES.md
    cboe-vix-methodology); so does a side whose two contracts at the strike carry two
    volatilities. SPY's chain of 2026-11-12 with its quotes (real_chains.quoted): Schwab sent one
    volatility for both sides at 6,441 of its 6,498 strikes, so the strike is the nearest the
    price of those where the two differ and both have a bid; INDUCED: the bids of 0 and not sent,
    and the second call.
    """
    real = quoted("spy")
    sides: dict[tuple, dict] = {}
    for c in read_chain(real.chain):
        sides.setdefault((c.expirationDate, c.strikePrice), {})[c.putCall] = c
    pairs = [
        (s["CALL"], s["PUT"])
        for s in sides.values()
        if "CALL" in s and "PUT" in s and s["CALL"].VOLATILITY != s["PUT"].VOLATILITY
    ]
    call, put = min(
        ((c, p) for c, p in pairs if c.BID_PRICE and p.BID_PRICE),
        key=lambda cp: abs(cp[0].strikePrice - real.spot),
    )
    strike = call.strikePrice
    assert call.VOLATILITY is not None and put.VOLATILITY is not None, "not vacuous"
    assert side_volatility([call, put])[strike] == (call.VOLATILITY, put.VOLATILITY)
    assert side_volatility([replace(call, BID_PRICE=0.0), put])[strike] == (None, put.VOLATILITY)
    assert side_volatility([call, replace(put, BID_PRICE=None)])[strike] == (call.VOLATILITY, None)
    twin = replace(call, VOLATILITY=call.VOLATILITY + 1)
    assert side_volatility([call, twin, put])[strike] == (None, put.VOLATILITY)
    assert side_volatility([call, call, put])[strike] == (call.VOLATILITY, put.VOLATILITY)


def test_the_cell_shades_by_the_out_of_the_money_side():
    """Below the price the put's, above it the call's, at it the mean of both (Cboe's VIX method).

    A side not known is None, never the other side's.
    """
    assert out_of_the_money((20.0, 30.0), 99.0, 100.0) == 30.0
    assert out_of_the_money((20.0, 30.0), 101.0, 100.0) == 20.0
    assert out_of_the_money((20.0, 30.0), 100.0, 100.0) == 25.0
    assert out_of_the_money((20.0, None), 99.0, 100.0) is None
    assert out_of_the_money((None, 30.0), 100.0, 100.0) is None


def test_a_strike_with_no_open_interest_and_no_volume_shows_each_side_as_sent():
    """NFLX's captured 2027-12-17 45 strike: open interest 0 and volume 0 on both sides.

    Each side's volatility stands on its own, Schwab's 55.33169981 on the call and 37.13971241 on
    the put while each has a bid, never their mean (operator, message 116).
    """
    legs = [
        c
        for c in read_chain(NFLX.chain)
        if c.expirationDate == _NFLX_2027 and c.strikePrice == 45.0
    ]
    assert sorted((c.putCall for c in legs), key=str) == ["CALL", "PUT"]
    assert all(c.openInterest == 0 and c.TOTAL_VOLUME == 0 for c in legs)
    call = next(c for c in legs if c.putCall == "CALL")
    put = next(c for c in legs if c.putCall == "PUT")
    assert (call.VOLATILITY, put.VOLATILITY) == (55.33169981, 37.13971241)
    bids = tuple(c.VOLATILITY if c.BID_PRICE else None for c in (call, put))
    assert side_volatility(legs)[45.0] == bids


def test_the_hover_reads_each_side_against_the_at_the_money_volatility_handed_in():
    """The hover's at-the-money volatility is the one handed in: no second producer.

    INDUCED on NFLX's 45 strike: an at-the-money of 40 and each side with a bid; a side with
    none reads "-" on hover with why.
    """
    legs = [
        replace(c, BID_PRICE=1.0)
        for c in read_chain(NFLX.chain)
        if c.expirationDate == _NFLX_2027 and c.strikePrice == 45.0
    ]

    def hover(contracts: list, at_the_money: float | None) -> str | None:
        book = compute_exposures_by_strike(
            contracts, spot=NFLX.spot, now=NFLX.now, sessions=sessions()
        )[0]
        matrix = build_matrix(book, {}, side_volatility(contracts), NFLX.spot, {}, None, {}, {})
        return window_rows(matrix, [45.0], at_the_money)[0]["iv_hover"]

    assert hover(legs, 40.0) == (
        "Schwab's volatility, and in brackets each less the at-the-money 40.00, in vol points: "
        "call 55.33 (+15.33) · put 37.14 (-2.86)."
    )
    unbid = [replace(c, BID_PRICE=0.0) if c.putCall == "PUT" else c for c in legs]
    said = hover(unbid, 40.0)
    assert said is not None and said.endswith(f"call 55.33 (+15.33) · put not known. {IV_REASON}.")
    assert hover(legs, None) is None


def _window_has(rows: list, key: str) -> bool:
    return any(row.get(key) is not None for row in rows)


def test_the_close_keeps_the_vanna_a_settled_clock_drops():
    """SPY's captured 0DTE chain settles at the index close: no time left, no vanna or charm.

    Operator 2026-11-15: no floor of ours on the time left ("yes the formula needs to account for
    time"), and a settled value is "-" like every value not known ("no settled just a dash"). At
    the close and after it alike, vanna, charm and the gamma if the price were there (a model
    that needs time left) are missing.
    """
    held = SPY_0DTE
    at = datetime(2026, 10, 7, 18, 0, tzinfo=ET)
    valued = valuation_instant(at, INDEX_OPTIONS)
    chain = read_chain(held.chain)
    on_file = sessions()
    at_close, _diag = compute_exposures_by_strike(
        chain, spot=held.spot, now=valued, sessions=on_file, product=INDEX_OPTIONS
    )
    after, _diag = compute_exposures_by_strike(
        chain, spot=held.spot, now=at, sessions=on_file, product=INDEX_OPTIONS
    )
    strike = min(at_close, key=lambda s: abs(s - held.spot))
    assert bucket_metric(at_close[strike], "net_vanna") is None
    assert bucket_metric(after[strike], "net_vanna") is None
    iv = side_volatility(chain)
    charm_close = compute_charm_by_strike(
        chain, held.spot, now=valued, sessions=on_file, product=INDEX_OPTIONS
    )
    charm_late = compute_charm_by_strike(
        chain, held.spot, now=at, sessions=on_file, product=INDEX_OPTIONS
    )
    gamma_close = gamma_at_strikes(
        contract_inputs(chain, valued, sessions=on_file, product=INDEX_OPTIONS)[0], at_close
    )
    gamma_late = gamma_at_strikes(
        contract_inputs(chain, at, sessions=on_file, product=INDEX_OPTIONS)[0], after
    )
    assert gamma_close == gamma_late == {}
    close = build_matrix(at_close, charm_close, iv, held.spot, gamma_close, None, {}, {})
    late = build_matrix(after, charm_late, iv, held.spot, gamma_late, None, {}, {})
    close_rows = window_rows(close, _around(close.strikes, held.spot), None)
    late_rows = window_rows(late, _around(late.strikes, held.spot), None)
    assert not _window_has(close_rows, "vanna_text")
    assert not _window_has(close_rows, "charm_text")
    assert not _window_has(close_rows, "gamma_here_text")
    assert not _window_has(late_rows, "vanna_text")
    assert not _window_has(late_rows, "charm_text")
    assert not _window_has(late_rows, "gamma_here_text")


def test_spy_keeps_vanna_until_the_index_close():
    """SPY settles at the index close.

    At 4:10 PM ET the equity-option close has passed
    and the index close has not, so this captured chain's vanna still stands.
    """
    held = SPY_0DTE
    at = datetime(2026, 10, 7, 16, 10, tzinfo=ET)
    chain = read_chain(held.chain)
    on_file = sessions()
    book, _diag = compute_exposures_by_strike(
        chain, spot=held.spot, now=at, sessions=on_file, product=INDEX_OPTIONS
    )
    equity, _diag = compute_exposures_by_strike(chain, spot=held.spot, now=at, sessions=on_file)
    strike = min(book, key=lambda s: abs(s - held.spot))
    assert bucket_metric(book[strike], "net_vanna") is not None
    assert bucket_metric(equity[strike], "net_vanna") is None


def test_a_chain_delivered_after_the_close_still_fills_the_matrix():
    """The page reads the publication.

    SPY's captured 0DTE chain, delivered after the index close, is valued at that close: the
    matrix is served, and the contracts, settled with no time left, have no vanna, charm or
    gamma there: "-" (operator 2026-11-15). The capture holds no quotes, so no side has a bid and
    each volatility is "-" with its reason (operator, message 116).
    """
    held = SPY_0DTE
    tk = "SPY"
    at = datetime(2026, 10, 7, 18, 0, tzinfo=ET)
    expiry = held.chain[0]["expirationDate"]
    try:
        spot = _chain_spot(tk, _AT_CAPTURE[held.ticker])
        snap = server._publish_levels(
            tk, read_chain(held.chain), at.timestamp(), chain_spot=spot, now=at
        )
        body = push_confluence.confluence_payload(tk, expiry, at)
    finally:
        _forget(tk)
    assert snap is not None
    assert body["available"] is True
    assert not _window_has(body["rows"], "vanna_text")
    assert not _window_has(body["rows"], "charm_text")
    assert not _window_has(body["rows"], "gamma_here_text")
    # the capture holds no quotes: no side has a bid, so each volatility is "-" with its reason
    # (Cboe's rule, docs/SOURCES.md cboe-vix-methodology), never a number without one
    assert all(c.BID_PRICE is None for c in read_chain(held.chain))
    assert all(r["iv_legs_text"] is None and r["iv_reason"] == IV_REASON for r in body["rows"])
    assert all(r["iv_legs"] == [None, None] for r in body["rows"])


def test_an_expiry_settled_at_the_close_keeps_its_last_known_values_with_their_time():
    """Operator 2026-11-15: "yes the last known value. this gives me data to look at and study".

    SPY's captured 0DTE chain published at 16:12 ET, while it had time left, then delivered again
    after the index close: the 15:59 publication stands, the last values computed while the market
    was open (operator 2026-11-15: "we keep the last known data on the screen until we get new
    data"), its vanna, charm and gamma there with them, and the matrix says CLOSE (current at the
    16:15 close, within two of the daemon's rounds) with the chain's time, 16:12, and its age.
    Nothing is priced after the close, so never a value of a made-up time left.
    """
    held = SPY_0DTE
    tk = "SPY"
    before = datetime(2026, 10, 7, 16, 12, tzinfo=ET)
    after = datetime(2026, 10, 7, 18, 0, tzinfo=ET)
    expiry = held.chain[0]["expirationDate"]
    try:
        spot = _chain_spot(tk, _AT_CAPTURE[held.ticker])
        alive = server._publish_levels(
            tk, read_chain(held.chain), before.timestamp(), chain_spot=spot, now=before
        )
        live_rows = _matrix_answer(push_confluence.confluence_payload(tk, expiry, before))["rows"]
        settled = server._publish_levels(
            tk, read_chain(held.chain), after.timestamp(), chain_spot=spot, now=after
        )
        body = _matrix_answer(push_confluence.confluence_payload(tk, expiry, after))
        sent = _schwab_time(tk, held.chain)
    finally:
        _forget(tk)
    assert _window_has(live_rows, "vanna_text") and _window_has(body["rows"], "vanna_text")
    assert settled is alive
    assert settled is not None and alive is not None
    assert settled.same_day == alive.same_day
    by_strike = {
        r["strikePrice"]: (r["vanna_text"], r["charm_text"], r["gamma_here_text"])
        for r in live_rows
    }
    assert _window_has(live_rows, "gamma_here_text")
    for row in body["rows"]:
        if row["strikePrice"] in by_strike:
            kept = (row["vanna_text"], row["charm_text"], row["gamma_here_text"])
            assert kept == by_strike[row["strikePrice"]]
    assert body["status_text"] == (
        f"CLOSE · as of {ct_label(sent)}, {age_text(after.timestamp() - sent)} old"
    )


def test_the_matrix_says_the_levels_word_and_the_chains_time_and_age():
    """AGENTS rule 5: every value is shown with its time, and its age once it has stopped.

    SPY's captured chain, delivered after the index close and read an hour later: the matrix's
    line says CLOSE (the levels' one verdict, push.verdict.terrain_staleness), the chain's time and
    its age.
    """
    tk = "SPY"
    at = datetime(2026, 10, 7, 18, 0, tzinfo=ET)
    later = datetime(2026, 10, 7, 19, 0, tzinfo=ET)
    expiry = SPY_0DTE.chain[0]["expirationDate"]
    try:
        spot = _chain_spot(tk, _AT_CAPTURE[SPY_0DTE.ticker])
        server._publish_levels(
            tk, read_chain(SPY_0DTE.chain), at.timestamp(), chain_spot=spot, now=at
        )
        body = _matrix_answer(push_confluence.confluence_payload(tk, expiry, later))
        sent = _schwab_time(tk, SPY_0DTE.chain)
        verdict = push_verdict.terrain_staleness(
            at.timestamp(), tk, now=later.timestamp(), levels_ts_utc=sent
        )
    finally:
        _forget(tk)
    assert verdict["levels_state"] == "CLOSE"
    assert body["status_text"] == f"CLOSE · as of {ct_label(sent)}, " + (
        f"{age_text(later.timestamp() - sent)} old"
    )


def test_the_window_since_the_open_starts_at_schwabs_open_and_before_it_says_why():
    """The matrix's window "since the open": from the minute Schwab's /markets says it opened.

    Read Thursday 2026-10-08 at 10:00 ET, the window starts at that day's regular open as
    Schwab sent it (09:30 ET); read at 09:00 ET, before it, there is no window, and why.
    """
    opened = sessions()["2026-10-08"].regular_hours[0][0]
    assert opened == datetime(2026, 10, 8, 9, 30, tzinfo=ET)
    after = push_confluence._window_start("open", datetime(2026, 10, 8, 10, 0, tzinfo=ET))
    before = push_confluence._window_start("open", datetime(2026, 10, 8, 9, 0, tzinfo=ET))
    assert after == int(opened.timestamp() // 60)
    assert before == "the regular session has not opened"


def test_a_day_with_no_regular_session_says_so_never_that_it_has_not_opened():
    """NFLX's captured chain (2026-10-07) read on Saturday 2026-10-10, then before Thursday's open.

    Schwab's /markets answer for that Saturday holds no regular session: the look-back "since
    the open" and each strike's visits say so, never that the session has not opened (register
    audit, task 3 row 35). Before Thursday's 09:30 ET open they say it has not opened.
    """
    expiry, at = _NFLX_2027, NFLX.now
    saturday, thursday = (
        datetime(2026, 10, 10, 12, 0, tzinfo=ET),
        datetime(2026, 10, 8, 9, 0, tzinfo=ET),
    )
    assert not sessions()["2026-10-10"].regular_hours, "as Schwab sent it: no regular session"
    try:
        publish_capture("NFLX", NFLX.chain, at.timestamp(), NFLX.spot, at.date().isoformat(), at)
        said = {
            when: _matrix_answer(push_confluence.confluence_payload("NFLX", expiry, when, "open"))
            for when in (saturday, thursday)
        }
    finally:
        _forget("NFLX")
    for when, why in (
        (saturday, "no regular session today"),
        (thursday, "the regular session has not opened"),
    ):
        body = said[when]
        assert push_confluence._window_start("open", when) == why, when
        assert body["rows"] and {r["visits_reason"] for r in body["rows"]} == {why}, when


def test_an_expiry_sent_without_its_days_or_its_strikes_says_why():
    """INDUCED: an expiry sent without daysToExpiration, another whose contracts lack strikePrice.

    On MRVL's captured chain of 20 expiries. The expiry with no days to expiration is listed last
    and, chosen, has its matrix: the matrix reads no day count, so none is withheld for want of
    one (operator's order, message 452). The one with no strike has a matrix of no rows: nothing
    inside it, above or below, and a contract with no strike is read at none.
    """
    tk = "MRVL"
    expiries = sorted({c["expirationDate"] for c in MRVL.chain})
    undated, unstruck = expiries[1], expiries[2]
    sent = [
        {k: v for k, v in c.items() if k != "daysToExpiration"}
        if c["expirationDate"] == undated
        else {k: v for k, v in c.items() if k != "strikePrice"}
        if c["expirationDate"] == unstruck
        else c
        for c in MRVL.chain
    ]
    at = MRVL.now
    try:
        server._publish_levels(
            tk, read_chain(sent), at.timestamp(), chain_spot=(MRVL.spot, at.timestamp()), now=at
        )
        listed = push_confluence.confluence_payload(tk, None, at)
        days = _matrix_answer(push_confluence.confluence_payload(tk, undated, at))
        rows = _matrix_answer(push_confluence.confluence_payload(tk, unstruck, at, "1"))
    finally:
        _forget(tk)
    assert listed["available"] is True and listed["expirationDate"] == expiries[0]
    assert (days["available"], days["reason"], days["expirationDate"]) == (True, None, undated)
    assert days["rows"], "the undated expiry's strikes are read"
    assert (rows["rows"], rows["levels_above"], rows["levels_below"]) == ([], [], [])


def test_a_later_expiry_keeps_its_columns_at_that_expirys_close():
    """TSLA's captured Friday chain, delivered after that Friday's equity close, is valued then.

    It is valued at that close, when its contracts (all Friday's) settle: no time is left, so no
    vanna, charm or gamma there, "-" (operator 2026-11-15). Asked again, the request reads the same
    publication.
    """
    held = TSLA
    tk = "TSLA"
    at = datetime(2026, 10, 9, 18, 0, tzinfo=ET)
    expiry = held.chain[0]["expirationDate"]
    try:
        spot = _chain_spot(tk, _AT_CAPTURE[held.ticker])
        snap = server._publish_levels(
            tk, read_chain(held.chain), at.timestamp(), chain_spot=spot, now=at
        )
        body = push_confluence.confluence_payload(tk, expiry, at)
        again = _matrix_answer(push_confluence.confluence_payload(tk, expiry, at))
    finally:
        _forget(tk)
    assert snap is not None
    assert expiration_day(expiry).isoformat() == "2026-10-09"
    assert body["available"] is True
    assert not _window_has(body["rows"], "vanna_text")
    assert not _window_has(body["rows"], "charm_text")
    assert not _window_has(body["rows"], "gamma_here_text")
    assert again["rows"] == body["rows"]


def _no_value_quote(chain):
    """Schwab's after-the-close quote: gamma 0, delta -1, volatility the no-value code."""
    poisoned = []
    for ct in chain:
        row = dict(ct)
        row["gamma"] = 0.0
        row["delta"] = -1.0
        row["volatility"] = -999.0
        poisoned.append(row)
    return poisoned


def test_a_no_value_quote_after_the_close_keeps_the_last_reported_greek():
    """SPY's captured chain is published after the index close, valued at that close.

    A later quote that sends Schwab's no-value code does not erase that quote's gamma (net GEX,
    Schwab's gamma as sent). Its contracts, settled at that close with no time left, have no
    vanna, charm or gamma there: "-" both times (operator 2026-11-15).
    """
    held = SPY_0DTE
    after = datetime(2026, 10, 7, 18, 0, tzinfo=ET)
    first, second = _spy_0dte_twice(_no_value_quote(held.chain), after, after, after)
    near = min(first["rows"], key=lambda row: abs(row["strikePrice"] - held.spot))
    kept = (near["net_gex_text"], near["vanna_text"], near["charm_text"], near["gamma_here_text"])
    assert kept[0] is not None and kept[1:] == (None, None, None)
    again = min(second["rows"], key=lambda row: abs(row["strikePrice"] - held.spot))
    assert (
        again["net_gex_text"],
        again["vanna_text"],
        again["charm_text"],
        again["gamma_here_text"],
    ) == kept


def test_during_the_session_a_no_value_quote_does_not_keep_the_old_greek():
    """During the session Schwab's no-value code is not a greek. It does not keep the older one."""
    held = SPY_0DTE
    session = datetime(2026, 10, 7, 12, 32, tzinfo=ET)
    later = datetime(2026, 10, 7, 12, 40, tzinfo=ET)
    _first, body = _spy_0dte_twice(_no_value_quote(held.chain), session, later, later)
    near = min(body["rows"], key=lambda row: abs(row["strikePrice"] - held.spot))
    assert near["vanna_text"] is None and near["charm_text"] is None
    assert near["gamma_here_text"] is None


def _zero_counts(chain):
    """Return the chain Schwab sends after the close: open interest and volume both zero."""
    zeroed = []
    for ct in chain:
        row = dict(ct)
        row["openInterest"] = 0
        row["totalVolume"] = 0
        zeroed.append(row)
    return zeroed


def test_a_zero_count_after_the_close_keeps_the_last_reported_count():
    """SPY's captured chain is published after the index close: the close values.

    They are the balance until the next open: a later chain that reports zero open interest and
    zero volume does not replace those counts. Its contracts, settled at that close with no time
    left, have no gamma there or vanna: "-" both times (operator 2026-11-15).
    """
    held = SPY_0DTE
    after = datetime(2026, 10, 7, 18, 0, tzinfo=ET)
    first, second = _spy_0dte_twice(_zero_counts(held.chain), after, after, after)
    near = min(first["rows"], key=lambda row: abs(row["strikePrice"] - held.spot))
    kept = (near["oi_text"], near["volume_hover"], near["gamma_here_text"], near["vanna_text"])
    assert None not in kept[:2] and kept[2:] == (None, None)
    again = min(second["rows"], key=lambda row: abs(row["strikePrice"] - held.spot))
    assert (
        again["oi_text"],
        again["volume_hover"],
        again["gamma_here_text"],
        again["vanna_text"],
    ) == kept


def _first_chain_keeps_the_capture(now, capture_at):
    """No chain is in memory.

    The delivered chain reports zero counts. The stored capture taken after the close is the
    balance, so put/call volume stays.
    """
    held = SPY_0DTE
    tk = "SPYKEEP"
    expiry = held.chain[0]["expirationDate"]
    fresh = [dict(c) for c in held.chain]
    try:
        spot = _chain_spot(tk, _AT_CAPTURE[held.ticker])
        server._publish_levels(tk, read_chain(fresh), now.timestamp(), chain_spot=spot, now=now)
        first = _matrix_answer(push_confluence.confluence_payload(tk, expiry, now))
        shown = next(row for row in first["rows"] if row["pc_vol_text"] is not None)
        kept = (shown["oi_text"], shown["volume_hover"], shown["pc_vol_text"])
        with level_store._lock:  # a restart: no levels and no captures held
            level_store._levels.pop(tk, None)
        capture_store.clear()
        _store_by_expiry(tk, fresh, held.spot, capture_at)
        server._publish_levels(
            tk, read_chain(_zero_counts(fresh)), now.timestamp(), chain_spot=spot, now=now
        )
        second = _matrix_answer(push_confluence.confluence_payload(tk, expiry, now))
        again = next(row for row in second["rows"] if row["strikePrice"] == shown["strikePrice"])
        assert (again["oi_text"], again["volume_hover"], again["pc_vol_text"]) == kept
    finally:
        _forget(tk)


def test_the_first_chain_after_the_close_keeps_the_stored_counts():
    """A restart after the close has no chain in memory.

    The chain the daemon delivers
    reports zero open interest and zero volume. The stored close capture is the balance, so
    put/call volume stays.
    """
    _first_chain_keeps_the_capture(
        datetime(2026, 10, 7, 18, 0, tzinfo=ET), datetime(2026, 10, 7, 16, 15, tzinfo=ET)
    )


def test_a_chain_before_the_next_open_keeps_the_stored_counts():
    """A delivered chain of zeros does not erase the stored close capture's volume.

    Before the next option window opens.
    """
    _first_chain_keeps_the_capture(
        datetime(2026, 10, 7, 8, 0, tzinfo=ET), datetime(2026, 10, 6, 16, 0, tzinfo=ET)
    )


def _no_value_counts(chain):
    """Return the chain with Schwab's no-value code on open interest and volume."""
    coded = []
    for ct in chain:
        row = dict(ct)
        row["openInterest"] = -999
        row["totalVolume"] = -999
        coded.append(row)
    return coded


def test_a_no_value_count_after_the_close_is_not_the_last_count():
    """A chain after the close, here with Schwab's no-value code for its counts, replaces nothing.

    The last values while the market was open stand (operator 2026-11-15): the 16:10 counts.
    """
    inside = datetime(2026, 10, 7, 16, 10, tzinfo=ET)
    after = datetime(2026, 10, 7, 18, 0, tzinfo=ET)
    first, second = _spy_0dte_twice(_no_value_counts(SPY_0DTE.chain), inside, after, after)
    assert any(row["pc_vol_text"] is not None for row in first["rows"])
    assert second["rows"] == first["rows"]


def test_a_chain_begun_inside_the_window_keeps_its_reported_zero():
    """A chain fetched before the close but reaching the pricing after it is priced no more.

    The last values priced while the market was open stand (operator 2026-11-15): nothing is
    priced after the close.
    """
    inside = datetime(2026, 10, 7, 16, 10, tzinfo=ET)
    after = datetime(2026, 10, 7, 16, 20, tzinfo=ET)
    first, second = _spy_0dte_twice(_zero_counts(SPY_0DTE.chain), inside, inside, after)
    assert any(row["pc_vol_text"] is not None for row in first["rows"])
    assert second["rows"] == first["rows"]


def test_a_close_capture_of_zeros_is_the_balance_not_the_capture_before_it():
    """SPY's chain with its counts stored at 16:00, then one begun after the close with zeros.

    A chain begun after the option close with every count zero, stored before the console hears
    of it, on a console holding no earlier chain: the newest capture after the close is the
    balance, and its reported zeros stand; the 16:00 capture's counts are not carried. Induced
    test condition: one chain stored twice, once with its counts set to 0.
    """
    held = SPY_0DTE
    tk = "SPYOWN"
    fresh = [dict(c) for c in held.chain]
    expiry = fresh[0]["expirationDate"]
    at_close = datetime(2026, 10, 7, 16, 0, tzinfo=ET)
    after = datetime(2026, 10, 7, 16, 20, tzinfo=ET)
    try:
        spot = _chain_spot(tk, _AT_CAPTURE[held.ticker])
        for when, contracts in ((at_close, fresh), (after, _zero_counts(fresh))):
            store_capture(
                server.get_db().db_path,
                ticker=tk,
                expiry=expiry,
                contracts=contracts,
                spot=held.spot,
                chain_spot=held.spot,
                completeness_basis=CAPTURE_BASIS,
                ts_utc=when.timestamp(),
            )
        server._publish_levels(
            tk, read_chain(_zero_counts(fresh)), after.timestamp(), chain_spot=spot, now=after
        )
        served = _matrix_answer(push_confluence.confluence_payload(tk, expiry, after))
        assert served["rows"] and all(row["pc_vol_text"] is None for row in served["rows"])
    finally:
        _forget(tk)


def test_a_closed_day_zero_book_keeps_the_last_count_through_the_next_open():
    """A day Schwab says is closed is outside every option window.

    Sunday's zero book does not
    replace the balance, the stored close capture; and Monday before the open it still stands.
    """
    held = SPY_0DTE
    tk = "SPYMON"
    fresh = [dict(c) for c in held.chain]
    expiry = fresh[0]["expirationDate"]
    before = datetime(2026, 10, 5, 8, 0, tzinfo=ET)
    try:
        spot = _chain_spot(tk, _AT_CAPTURE[held.ticker])
        server._publish_levels(
            tk, read_chain(fresh), before.timestamp(), chain_spot=spot, now=before
        )
        first = _matrix_answer(push_confluence.confluence_payload(tk, expiry, before))
        shown = next(row for row in first["rows"] if row["pc_vol_text"] is not None)
        kept = shown["pc_vol_text"]
        with level_store._lock:  # a restart: no levels and no captures held
            level_store._levels.pop(tk, None)
        capture_store.clear()
        _store_by_expiry(tk, fresh, held.spot, datetime(2026, 10, 2, 16, 0, tzinfo=ET))
        closed = datetime(2026, 10, 4, 12, 0, tzinfo=ET)
        server._publish_levels(
            tk, read_chain(_zero_counts(fresh)), closed.timestamp(), chain_spot=spot, now=closed
        )
        held_closed = _matrix_answer(push_confluence.confluence_payload(tk, expiry, closed))
        assert (
            next(row for row in held_closed["rows"] if row["strikePrice"] == shown["strikePrice"])[
                "pc_vol_text"
            ]
            == kept
        )
        server._publish_levels(
            tk, read_chain(_zero_counts(fresh)), before.timestamp(), chain_spot=spot, now=before
        )
        second = _matrix_answer(push_confluence.confluence_payload(tk, expiry, before))
        again = next(row for row in second["rows"] if row["strikePrice"] == shown["strikePrice"])
        assert again["pc_vol_text"] == kept
    finally:
        _forget(tk)


def test_a_streamed_zero_before_the_next_open_does_not_replace_the_capture():
    """SPY's 2026-10-19 expiry from the 2026-10-16 close capture, published before Monday's open.

    Published Monday 2026-10-19 before the open: the LEVELONE_OPTIONS messages Schwab sent that
    morning with TOTAL_VOLUME 0, taken in as the daemon received them, are values sent after the
    close: none is put over the capture, and each contract keeps the volume it reported.
    """
    held, messages = _SPY_MONDAY["close"], _SPY_MONDAY["zero_volume_messages"]
    tk = "SPY"
    after = datetime.fromtimestamp(max(m["ts_recv"] for m in messages) + 1.0, ET)
    traded = {ct["symbol"]: ct["totalVolume"] for ct in held["chain"]}
    symbols = [m["key"] for m in messages]
    ofls.clear_all_live_state()
    try:
        lmp.record_feed_heartbeat(
            daemon_status(
                after.timestamp(),
                schwab_socket_open=True,
                held_symbols={"LEVELONE_EQUITIES": [tk], "LEVELONE_OPTIONS": symbols},
            )
        )
        for m in messages:
            pushed(
                f"optquote.{m['key']}",
                verbatim_msg(
                    key=m["key"], content=m["content"], src=m["src"], ts_recv=m["ts_recv"]
                ),
            )
        publish_capture(tk, held["chain"], held["ts_utc"], held["spot"], "2026-10-16", after)
        book = levels_of(tk)
        overlaid = repriced(book)
        kept = {ct.symbol: ct.TOTAL_VOLUME for ct in book.priced_chain if ct.symbol in traded}
        panel = push_chain.chain(
            tk, after.timestamp(), {"expirationDate": held["chain"][0]["expirationDate"]}
        )
        shown = {
            c.get("symbol"): c["TOTAL_VOLUME_text"]
            for r in panel["ladder"]
            for c in (r["call"], r["put"])
            if c
        }
    finally:
        ofls.clear_all_live_state()
        _forget(tk)
    assert None not in shown, "every contract the panel shows has its symbol"
    assert overlaid == []
    assert all(m["content"]["TOTAL_VOLUME"] == 0 for m in messages)
    assert all(traded[s] > 0 and kept[s] == traded[s] for s in symbols)
    # the chain panel shows the contracts as the levels priced them
    assert all(shown[s] == counted(traded[s]) for s in symbols)


def _drop_counts(chain):
    """Return the chain with open interest and volume absent."""
    dropped = []
    for ct in chain:
        row = dict(ct)
        row.pop("openInterest", None)
        row.pop("totalVolume", None)
        dropped.append(row)
    return dropped


def test_a_missing_count_after_the_close_is_not_the_last_count():
    """A chain after the close, here with counts Schwab did not send, replaces nothing.

    The last values while the market was open stand (operator 2026-11-15): the 16:10 counts.
    """
    inside = datetime(2026, 10, 7, 16, 10, tzinfo=ET)
    after = datetime(2026, 10, 7, 18, 0, tzinfo=ET)
    first, second = _spy_0dte_twice(_drop_counts(SPY_0DTE.chain), inside, after, after)
    assert any(row["pc_vol_text"] is not None for row in first["rows"])
    assert second["rows"] == first["rows"]


def test_a_date_with_no_session_keeps_a_reported_zero():
    """A date Schwab has not answered is not outside an option window. A reported zero stays."""
    held = SPY_0DTE
    tk = "SPYNOSN"
    fresh = [dict(c) for c in held.chain]
    expiry = fresh[0]["expirationDate"]
    unknown = datetime(2026, 9, 29, 12, 0, tzinfo=ET)
    try:
        spot = _chain_spot(tk, _AT_CAPTURE[held.ticker])
        _store_by_expiry(tk, fresh, held.spot, datetime(2026, 10, 7, 16, 15, tzinfo=ET))
        server._publish_levels(
            tk, read_chain(_zero_counts(fresh)), unknown.timestamp(), chain_spot=spot, now=unknown
        )
        body = _matrix_answer(push_confluence.confluence_payload(tk, expiry, unknown))
        assert body["rows"]
        assert all(row["pc_vol_text"] is None for row in body["rows"])
    finally:
        _forget(tk)


def test_a_newer_capture_is_the_count_the_next_chain_keeps():
    """SPY's 2026-10-23 expiry: after 2026-10-22's close, that session's values stand.

    Its 2026-10-21 close capture is read before 2026-10-22's open; the chain priced at 12:32 in
    that session reports zero volume, a reported 0; after the close neither the newer close
    capture nor the chain delivered then replaces it (operator 2026-11-15: the last values while
    the market was open stand). Priced at SPY's quote at the first capture (LAST_PRICE 773.50).
    """
    older, newer = _SPY_TWO_CLOSES["older"], _SPY_TWO_CLOSES["newer"]
    tk = "SPYNEW"
    fresh = [dict(c) for c in older["chain"]]
    later = {ct["symbol"]: ct["totalVolume"] for ct in newer["chain"]}
    target = next(
        ct
        for ct in fresh
        if ct["totalVolume"] > 0 and later.get(ct["symbol"], ct["totalVolume"]) != ct["totalVolume"]
    )
    before = datetime(2026, 10, 22, 8, 0, tzinfo=ET)
    session = datetime(2026, 10, 22, 12, 32, tzinfo=ET)
    after = datetime(2026, 10, 22, 18, 0, tzinfo=ET)

    def store(capture):
        store_capture(
            server.get_db().db_path,
            ticker=tk,
            expiry=_SPY_TWO_CLOSES["expiry"],
            contracts=[dict(c) for c in capture["chain"]],
            spot=capture["spot"],
            chain_spot=capture["spot"],
            completeness_basis=CAPTURE_BASIS,
            ts_utc=capture["ts_utc"],
        )

    try:
        spot = _chain_spot(tk, _SPY_TWO_CLOSES["quote_at_older"])
        store(older)
        server._publish_levels(
            tk, read_chain(_zero_counts(fresh)), before.timestamp(), chain_spot=spot, now=before
        )
        store(newer)
        server._publish_levels(
            tk, read_chain(_zero_counts(fresh)), session.timestamp(), chain_spot=spot, now=session
        )
        server._publish_levels(
            tk, read_chain(_zero_counts(fresh)), after.timestamp(), chain_spot=spot, now=after
        )
        kept = next(ct for ct in levels_of(tk).priced_chain if ct.symbol == target["symbol"])
    finally:
        _forget(tk)
    assert kept.TOTAL_VOLUME == 0.0 != later[target["symbol"]]


def test_the_close_values_stand_until_the_next_open():
    """SPY's 2026-10-21 close capture, delivered after that close, is the balance.

    Until 2026-10-22's open neither a reprice on a value pushed after the close nor a later
    chain replaces it. Induced test condition: the chain delivered before the open is SPY's
    2026-10-22 close capture, a real chain with other counts.
    """
    older, newer = _SPY_TWO_CLOSES["older"], _SPY_TWO_CLOSES["newer"]
    tk = "SPYBAL"
    after = datetime(2026, 10, 21, 18, 0, tzinfo=ET)
    # before 07:30 ET, the option pre-market Schwab answered on 2026-10-22 itself
    before = datetime(2026, 10, 22, 7, 0, tzinfo=ET)
    later = {ct["symbol"]: ct["totalVolume"] for ct in newer["chain"]}
    try:
        spot = _chain_spot(tk, _SPY_TWO_CLOSES["quote_at_older"])
        server._publish_levels(
            tk, read_chain(older["chain"]), after.timestamp(), chain_spot=spot, now=after
        )
        balance = levels_of(tk)
        server._publish_levels(tk, now=before)
        server._publish_levels(
            tk, read_chain(newer["chain"]), before.timestamp(), chain_spot=spot, now=before
        )
        held = level_store.published_levels(tk)
    finally:
        _forget(tk)
    other = [
        ct.symbol
        for ct in balance.priced_chain
        if ct.TOTAL_VOLUME is not None and later.get(ct.symbol, ct.TOTAL_VOLUME) != ct.TOTAL_VOLUME
    ]
    assert other
    assert held is balance


def test_during_the_session_a_zero_count_replaces_the_old_count():
    """During the session a count of zero is the count. It does not keep the older one."""
    held = SPY_0DTE
    session = datetime(2026, 10, 7, 12, 32, tzinfo=ET)
    later = datetime(2026, 10, 7, 12, 40, tzinfo=ET)
    _first, body = _spy_0dte_twice(_zero_counts(held.chain), session, later, later)
    near = min(body["rows"], key=lambda row: abs(row["strikePrice"] - held.spot))
    assert (near["oi_text"], near["volume_hover"]) == ("0", "Today: calls 0 · puts 0")
    assert near["oi"] == 0


def test_an_after_hours_print_keeps_the_close_book():
    """SPY's 2026-10-22 close capture is published at the price Schwab sent in it.

    The capture was begun 16:17:04 ET, after the index close. SPY's after-hours print at 18:00
    ET (LAST_PRICE as the daemon received it), with no new chain, reprices nothing: the strike's
    gamma (Schwab's, as sent), vanna and charm and the publication's price stay the close's. Its
    contracts settled at that close, so vanna and charm are "-" both times (operator 2026-11-15).
    """
    held, print_ = SPY_CLOSE, SPY_AFTER_HOURS_PRINT
    tk = "SPY"
    at = datetime.fromtimestamp(print_["ts_recv"], ET)
    expiry = held.chain[0]["expirationDate"]
    try:
        _publish_close(tk)
        first = _matrix_answer(push_confluence.confluence_payload(tk, expiry, held.now))
        near = min(first["rows"], key=lambda row: abs(row["strikePrice"] - held.spot))
        close_texts = (near["net_gex_text"], near["vanna_text"], near["charm_text"])
        assert close_texts[0] is not None and close_texts[1:] == (None, None)
        lmp.record_from_level_one_equity(tk, print_["content"], received_ts=print_["ts_recv"])
        lmp.record_feed_heartbeat(
            daemon_status(
                at.timestamp(), schwab_socket_open=True, held_symbols={"LEVELONE_EQUITIES": [tk]}
            )
        )
        second_snap = server._publish_levels(tk, now=at)
        second = _matrix_answer(push_confluence.confluence_payload(tk, expiry, at))
        again = min(second["rows"], key=lambda row: abs(row["strikePrice"] - held.spot))
    finally:
        _forget(tk)
    assert print_["content"]["LAST_PRICE"] != held.spot
    assert (again["net_gex_text"], again["vanna_text"], again["charm_text"]) == close_texts
    assert second_snap is not None
    assert second_snap.computed_spot == held.spot and "priced_at_spot" not in second
    # the distances are from the print, the live price
    live = print_["content"]["LAST_PRICE"]
    rows = second["rows"]
    assert all(
        r["distance_text"] is not None
        and abs(float(r["distance_text"]) - (r["strikePrice"] - live)) <= 0.005
        for r in rows
    )


def test_a_chain_whose_every_expiry_has_passed_says_so():
    """SPY's 2026-10-22 close capture holds only that day's expiry.

    On Sunday 2026-10-25 the
    matrix says no expiry on the chain is still open.
    """
    sunday = datetime(2026, 10, 25, 12, 0, tzinfo=ET)
    try:
        _publish_close()
        body = push_confluence.confluence_payload("SPY", None, sunday)
    finally:
        level_store._levels.pop("SPY", None)
    assert body["available"] is False
    assert body["reason"] == "no expiry on this chain is still open"


def test_the_matrix_rows_are_the_live_prices_and_serve_no_copy_of_it():
    """CRWD's captured chain (2026-10-16 expiry, captured 2026-10-07 10:38:40 ET) and a print.

    The chain is published at the price Schwab sent in that chain answer (its stored capture's
    spot, 269.04), and CRWD's LEVELONE_EQUITIES message the daemon received at 10:38:00 ET
    (LAST_PRICE 269.395), taken in by the plane and made the price row by the daemon's own
    function. The matrix stays ranked at the chain's price; its window and each row's distance
    are the live price's. The price itself, its time and whether it is live are the price row's,
    which the page draws (one producer): the matrix serves no copy of them.
    """
    tk, at = server.ticker_storage_key(CRWD.ticker), CRWD.now
    live = _QUOTE["content"]["LAST_PRICE"]
    lmp.record_from_level_one_equity(tk, _QUOTE["content"], received_ts=_QUOTE["ts_recv"])
    lmp.record_feed_heartbeat(
        daemon_status(
            at.timestamp(), schwab_socket_open=True, held_symbols={"LEVELONE_EQUITIES": [tk]}
        )
    )
    try:
        publish_capture(tk, CRWD.chain, at.timestamp(), CRWD.spot, at.date().isoformat(), at)
        body = _matrix_answer(
            push_confluence.confluence_payload(tk, CRWD.chain[0]["expirationDate"], at)
        )
    finally:
        _forget(tk)
    listed = sorted({float(c["strikePrice"]) for c in CRWD.chain})
    assert live not in listed
    assert sorted(r["strikePrice"] for r in body["rows"]) == _around(listed, live)
    assert "priced_at_spot" not in body
    copies = {"spot", "spot_text", "spot_time_ct", "spot_not_live_text", "spot_as_of_ts_utc"}
    assert not copies & body.keys(), copies & body.keys()
    assert all(
        r["distance_text"] is not None
        and abs(float(r["distance_text"]) - (r["strikePrice"] - live)) <= 0.005
        for r in body["rows"]
    )
    assert [r["strikePrice"] for r in body["rows"] if r["spot_line"]] == [
        min(r["strikePrice"] for r in body["rows"] if r["strikePrice"] >= live)
    ]


def test_the_rows_hold_while_the_price_moves_among_them_and_follow_it_out():
    """CRWD's captured chain (2026-10-16 expiry, captured 2026-10-07 10:38:40 ET) and its print.

    The rows are centred on the strike nearest CRWD's print (LAST_PRICE 269.395). Asked again
    with that centre, as the page sends back the one it was served, they hold while the price
    moves among them, as a trading ladder's rows do, even past the middle of the next strike
    (INDUCED: the price two strikes higher), and are centred on the price again once it has left
    them (INDUCED: a price above the top row). Each answer's rows are every row's distance from
    the price of its own moment.
    """
    tk, at = server.ticker_storage_key(CRWD.ticker), CRWD.now
    expiry = CRWD.chain[0]["expirationDate"]
    listed = sorted({float(c["strikePrice"]) for c in CRWD.chain})

    def asked(last: float, n: int, centre: float | None) -> MatrixAnswer:
        native = {**_QUOTE["content"], "LAST_PRICE": last}
        lmp.record_from_level_one_equity(tk, native, received_ts=_QUOTE["ts_recv"] + n)
        params: PanelAsk = {"expirationDate": expiry, "lookback": "5", "centre": centre}
        return _matrix_answer(push_confluence.confluence(tk, at, params))

    live = _QUOTE["content"]["LAST_PRICE"]
    lmp.record_feed_heartbeat(
        daemon_status(
            at.timestamp(), schwab_socket_open=True, held_symbols={"LEVELONE_EQUITIES": [tk]}
        )
    )
    try:
        publish_capture(tk, CRWD.chain, at.timestamp(), CRWD.spot, at.date().isoformat(), at)
        first = asked(live, 0, None)
        held = first["view"]["centre"]
        strikes = sorted(r["strikePrice"] for r in first["rows"])
        assert held is not None, first["view"]
        moved = listed[listed.index(held) + 2]  # two strikes up, still among the rows
        among = asked(moved, 1, held)
        out = max(strikes) + 1.0  # past the top row
        left = asked(out, 2, held)
    finally:
        _forget(tk)
    assert strikes == _around(listed, live) and held == min(listed, key=lambda s: abs(s - live))
    assert min(strikes) < moved < max(strikes)
    assert sorted(r["strikePrice"] for r in among["rows"]) == strikes != _around(listed, moved)
    assert among["view"]["centre"] == held
    rows = among["rows"]
    assert all(
        r["distance_text"] is not None
        and abs(float(r["distance_text"]) - (r["strikePrice"] - moved)) <= 0.005
        for r in rows
    )
    assert sorted(r["strikePrice"] for r in left["rows"]) == _around(listed, out) != strikes
    assert left["view"]["centre"] == min(listed, key=lambda s: abs(s - out))


def _spot_and_move(levels: list) -> tuple[float, float]:
    """Return the live price and the implied move that two served levels' distances fix.

    A level's σ is ln(price / spot) / move (calc.confluence_composite.distance): the two levels
    furthest apart give both unknowns, worked out here outside the map's producer.
    """
    far = sorted(levels, key=lambda lv: lv["sigma"])
    a, b = far[-1], far[0]
    move = math.log(a["key_level_price"] / b["key_level_price"]) / (a["sigma"] - b["sigma"])
    return a["key_level_price"] * math.exp(-a["sigma"] * move), move


def _along(low: float, high: float) -> Callable[[float], float]:
    """Return where a price lies on an axis from `low` to `high`, in percent along it."""

    def at(price: float) -> float:
        return 100.0 * (price - low) / (high - low)

    return at


def _panel_and_levels(name: str, panel: str) -> tuple[dict, list]:
    """Return a browser panel of the capture `name` and every key level it serves."""
    body = json.loads((_FX.parent / "e2e" / "fixtures" / name).read_text(encoding="utf-8"))[panel]
    every = [
        *(t for r in body["rows"] for t in r["tags"]),
        *body["levels_above"],
        *body["levels_below"],
    ]
    return body, every


@pytest.mark.parametrize("name", ["panels_spy_two_day.json", "panels_amzn_two_day.json"])
@pytest.mark.parametrize("panel", ["confluence", "confluence_second_expiry"])
def test_the_expected_moves_bar_is_served_at_its_place(name, panel):
    """SPY's and AMZN's two-day captures: the Expected move card's bar on the agreed page.

    The bar (docs/derived_register.md "The expected move's bar"): one axis two expected moves
    to today's close each side of the live price, worked out here from the served move left
    and the price read back from the levels' own distances; the expected range one move each
    side; the served drift in cents. The old ruler's axis names and key-level marks went with
    the page that drew them (operator 2026-12-26, the agreed picture).
    """
    body, every = _panel_and_levels(name, panel)
    owed, ruler = body["obligations"], body["ruler"]
    spot, _move = _spot_and_move(every)
    left = owed["move_left"] / spot
    low, high = spot * math.exp(-2.0 * left), spot * math.exp(2.0 * left)
    at = _along(low, high)
    near = pytest.approx
    assert ruler["price_at_pct"] == near(at(spot), rel=1e-6)
    edges = spot * math.exp(-left), spot * math.exp(left)
    assert ruler["expected_range"]["from_pct"] == near(at(edges[0]), rel=1e-6)
    assert ruler["expected_range"]["width_pct"] == near(at(edges[1]) - at(edges[0]), rel=1e-6)
    assert ruler["expected_range"]["span_said"] == (
        f"expected range {price_text(edges[0])} to {price_text(edges[1])}"
    )
    if owed["drift_dollars"] is not None:
        assert owed["drift_dollars_text"] == f"{100.0 * owed['drift_dollars']:+.0f}¢"
    else:
        # no drift is no model: the reason says which input stopped it (docs/DATA_FLOW.md The
        # matrix's required inputs)
        assert owed["drift_dollars_text"] is None
        assert owed["lean_up"] is None and owed["lean_reason"]


@pytest.mark.parametrize("name", ["panels_spy_two_day.json", "panels_amzn_two_day.json"])
@pytest.mark.parametrize("panel", ["confluence", "confluence_second_expiry"])
def test_the_funds_trade_alone_not_known_withholds_none_of_the_models_odds(name, panel):
    """SPY's and AMZN's two-day captures: the funds' trade alone not known withholds no odds.

    SPY's capture holds no leveraged funds' trade (Schwab had not sent its funds' fields): the
    net by the close says so beside it, and the model runs on the dealers' hedging alone and
    says the funds are not in the forecast, with why; they have no points, never 0.0 (operator
    2026-12-27: the forecasts the remaining evidence supports are kept, a trade not known is
    never a zero). AMZN's three funds are held (INDUCED: Schwab's answer of 2026-12-27 as this
    day's): its net is whole and the funds are a family with their own points. A strike's
    trade not priced withholds none of the odds either (below).
    """
    body, _every = _panel_and_levels(name, panel)
    owed, rows = body["obligations"], body["rows"]
    left_out = owed["by_close_shares_text"].partition(", left out: ")[2]
    assert (name == "panels_spy_two_day.json") is bool(left_out)
    assert all(row["touch_baseline"] is not None for row in rows), "the plain odds stand"
    assert all(row["touch_close"] is not None for row in rows)
    assert (owed["lean_up"] is None, owed["lean_reason"]) == (False, None)
    # the lean at 15 minutes is its own forecast of the same run: said, with no reason
    assert 0.0 < owed["lean_near_up"] < 100.0 and owed["lean_near_reason"] is None
    # a whole percent of 50 names no side (operator 2026-12-26: "~50% · balanced"); the
    # odds as computed stay on the card's hover, to two decimals
    heavier = f"{max(owed['lean_near_up'], 100.0 - owed['lean_near_up']):.0f}"
    assert (owed["lean_near_way"] == 0) is (heavier == "50")
    assert owed["lean_near_said"] == (
        obligations.LEAN_BALANCED
        if heavier == "50"
        else f"{'▲ Up' if owed['lean_near_way'] > 0 else '▼ Down'} {heavier}%"
    )
    # a half rounds away from zero (docs/STYLE.md): AMZN's 2,101 of 4,000 paths is 52.525, said
    # 52.53
    assert owed["lean_finer_said"] == (
        f"Odds of up, to two decimals: to close {fixed_text(owed['lean_up'], 2)}% · 15 minutes "
        f"{fixed_text(owed['lean_near_up'], 2)}%. The options' own odds of the same: to close "
        f"{fixed_text(owed['lean_priced_up'], 2)}% · 15 minutes "
        f"{fixed_text(owed['lean_near_priced_up'], 2)}%."
    )
    assert all(
        (row["hold_score"] is None) is (row["hold_score_reason"] is not None) for row in rows
    )
    funds = owed["lean_parts"]["funds_points"], owed["lean_parts"]["funds_points_error"]
    trust = owed["family_trust_said"]
    if not left_out:
        # every input held: the funds are a family, their points a difference worked out
        assert None not in funds and owed["into_funds_reason"] is None
        assert trust.endswith(
            "leveraged funds, counted at 100% of the trade worked out from Schwab's fields as "
            "sent for the funds listed here (the published rule counted as 20 mornings, with 0 "
            "of our own mornings checked against the funds' shares and close the next morning; "
            "money moving in and out of the funds is published to cut the trade by up to 74% "
            "on large-move days), or $0 while they are at rest (no regular trade yet today, "
            "or the session over); a fund not in the list is not counted."
        )
        assert "leveraged funds" in owed["lean_parts_said"]
        # each strike with dollars standing has its Hold score, against the whole push
        assert any(row["hold_score"] is not None for row in rows)
        return
    assert left_out == "the leveraged funds (not known)"
    why = owed["into_funds_reason"]
    assert why == funds_not_sent(FUNDS["SPY"])
    assert funds == (None, None)
    assert "leveraged funds" not in owed["lean_parts_said"]
    assert trust.endswith(f"leveraged funds, not in this forecast: {why}.")
    for row in rows:
        assert (row["touch_reason"], row["touch_near"] is None) == (None, False)
        parts = row["touch_close_parts"]
        assert (parts["funds_points"], parts["funds_points_error"]) == (None, None)
        assert parts["dealer_points"] is not None
    assert owed["drift_dollars"] is not None and owed["target_strike"] is not None
    # the Hold score is a share of the whole push and has no word of its own for a part
    # left out: it stays withheld, and says what is left out
    assert all(row["hold_score"] is None for row in rows)
    assert all(
        row["hold_score_reason"] == f"{push_confluence.HOLD_PARTIAL}, left out: {left_out}"
        for row in rows
    )
    assert all(row["to_get_through"] is not None for row in rows)


def test_a_strikes_trade_not_priced_withholds_the_hold_score_and_none_of_the_models_odds(
    tmp_path,
):
    """SPY's two-day capture, INDUCED: one contract expiring today never sent its delta.

    That strike's unwind by the close cannot be priced. The net keeps the subtotal that is
    known and says the strike trade left out; the model runs on the priced strikes' hedging
    and says what it is without, the leveraged funds too (Schwab had not sent them); a
    strike's Hold score, a share of the whole push, is withheld with why (operator 2026-12-29;
    guidelines v1.1: "A missing component limits only the results that require it").
    """
    whole = json.loads(SPY.panels.read_text(encoding="utf-8"))["confluence"]
    # the expiry as a capture's row names it: its day
    expiry, strike = whole["expirationDate"][:10], whole["rows"][5]["strikePrice"]
    newest = max(SPY.captures, key=lambda capture: capture["ts_utc"])

    def as_sent(contract: dict) -> dict:
        ours = (contract["strikePrice"], contract["putCall"]) == (strike, "CALL")
        return {k: v for k, v in contract.items() if not (ours and k == "delta")}

    # in neither day's capture: a field not sent keeps the last value Schwab sent of it
    induced = [
        {
            **capture,
            "rows": [
                row
                if row["expiry"] != expiry
                else {**row, "contracts": [as_sent(c) for c in row["contracts"]]}
                for row in capture["rows"]
            ],
        }
        for capture in SPY.captures
    ]
    body = build_e2e_panels(replace(SPY, captures=induced), tmp_path)["confluence"]
    owed, was = body["obligations"], whole["obligations"]
    # a strike trade: each strike of the expiry settling today (its unwind) and each strike of
    # the later expiries (their delta decay)
    listed = [(row["expiry"], c["strikePrice"]) for row in newest["rows"] for c in row["contracts"]]
    trades = len({k for e, k in listed if e == expiry}) + len({k for e, k in listed if e > expiry})
    left_out = ", left out: 1 strike trades (not priced) and the leveraged funds (not known)"
    assert owed["by_close_shares_text"].endswith(left_out)
    # the subtotal is the whole net less the one strike's unwind, never withheld for it
    assert owed["by_close"] is not None and owed["by_close"] != was["by_close"]
    assert (was["lean_without_said"], owed["lean_without_said"]) == (
        "without funds",
        f"without funds and 1 of {trades} strike trades",
    )
    assert owed["lean_up"] is not None and owed["lean_reason"] is None
    assert all(row["touch_close"] is not None for row in body["rows"])
    assert all(
        row["hold_score_reason"] == f"{push_confluence.HOLD_PARTIAL}{left_out}"
        for row in body["rows"]
    )


def test_a_book_points_a_way_only_when_whole_timed_live_and_counted_once():
    """INDUCED: each way the stock book's freshness or coverage is not known, in its order."""
    vote = push_confluence._book_vote
    assert vote(None, 4.0, [], False) is None, "whole, timed, live, counted once: it votes"
    assert vote(order_flow.BOOK_SIDE_EMPTY, 4.0, [], False) == order_flow.BOOK_SIDE_EMPTY
    assert vote(None, None, [], False) == push_confluence.BOOK_NO_TIME
    assert vote(None, 4.0, ["NYSE book: no session"], True) == (
        f"{push_confluence.BOOK_NOT_LIVE}: NYSE book: no session"
    )
    assert vote(None, 4.0, [], True) == push_confluence.BOOK_PARTIAL


@pytest.mark.parametrize("name", ["panels_spy_two_day.json", "panels_amzn_two_day.json"])
@pytest.mark.parametrize("panel", ["confluence", "confluence_second_expiry"])
def test_the_agreement_says_each_readings_side_and_dollars(name, panel):
    """SPY's and AMZN's two-day captures: which way each independent reading points.

    Four readings, in order, none weighted (operator 2026-12-26: drawn on the matrix): each
    says its side in words and the size of its dollars, or not known with no dollars; the
    positioning and the option flow are the served amounts of the same payload.
    """
    body, _every = _panel_and_levels(name, panel)
    owed = body["obligations"]
    agree = owed["agree"]
    assert [p["agree_part"] for p in agree] == ["positioning", "trades", "option flow", "book"]
    words = {"pos": {"to buy"}, "neg": {"to sell"}, "": {"even", "not known"}}
    for part in agree:
        assert part["agree_said"] in words[part["agree_tone"]]
        assert part["agree_hover"].endswith(": " + part["agree_said"])
    for part in agree[:3]:
        assert (part["agree_amount_text"] is None) == (part["agree_said"] == "not known")
    # the book's age is said beside its reading, and with no vote alone, the reason on its
    # hover (operator 2026-12-26, docs/DATA_FLOW.md The matrix's record)
    book, aged, no_vote = agree[3], f"{owed['book_age_text']} old", owed["book_vote_reason"]
    assert owed["book_age_text"] is not None
    # AMZN is Nasdaq-listed: Schwab sends its Nasdaq book and no NYSE book, so the reading is
    # of that book alone and says so beside its dollars (docs/decisions.md 2026-12-28)
    alone = owed["book_alone_text"]
    assert alone == (None if name == "panels_spy_two_day.json" else "Nasdaq book alone")
    if alone is not None:
        aged = f"{alone} · {aged}"
        assert f"({alone}: {BOOK_ALONE_WHY})" in book["agree_hover"]
    if no_vote is None:
        net = owed["book_bid_dollars"] - owed["book_ask_dollars"]
        assert book["agree_amount_text"] == f"{dollars_text(abs(net))} · {aged}"
    else:
        assert (book["agree_said"], book["agree_amount_text"]) == ("not known", aged)
        assert f"({no_vote})" in book["agree_hover"]
    assert no_vote is None
    for part, value in ((agree[0], owed["by_close"]), (agree[2], owed["option_flow"])):
        if value is None:
            assert (part["agree_said"], part["agree_amount_text"]) == ("not known", None)
        else:
            side = "to buy" if value > 0 else "to sell" if value < 0 else "even"
            # a net that leaves a part out says so beside its dollars
            short = part is agree[0] and "left out" in owed["by_close_shares_text"]
            assert (part["agree_said"], part["agree_amount_text"]) == (
                side,
                dollars_text(abs(value)) + (" · partial" if short else ""),
            )
    assert owed["by_close_short_text"].endswith(" · partial") is (
        "left out" in owed["by_close_shares_text"]
    )


@pytest.mark.parametrize("name", ["panels_spy_two_day.json", "panels_amzn_two_day.json"])
@pytest.mark.parametrize("panel", ["confluence", "confluence_second_expiry"])
def test_the_agreed_pages_gauge_and_position_bars_are_served_whole(name, panel):
    """SPY's and AMZN's two-day captures: Now and the rows of the agreed first view (282, 307).

    The gamma gauge's dot is the amplifier's at the strike nearest the price, read back from
    the levels' own distances. The net hedging flow in shares is its dollars over the price.
    Each row's position bar is its bought less sold against the largest shown; its estimate and
    its grade are not computed yet and say why.
    """
    body, every = _panel_and_levels(name, panel)
    owed = body["obligations"]
    spot, _move = _spot_and_move(every)
    near = pytest.approx
    # the net by the close in shares: its dollars over the price
    assert owed["by_close_shares"] == near(owed["by_close"] / spot, rel=1e-6)
    said, _, left_out = owed["by_close_shares_text"].partition(", left out: ")
    assert said.endswith(" shares to buy")
    # SPY's capture holds no answer for its listed funds, and the net says so; AMZN lists none
    funds_not_sent = name == "panels_spy_two_day.json"
    assert left_out == ("the leveraged funds (not known)" if funds_not_sent else "")
    # the gauge: the regime in the page's two words, its dot the nearest strike's amplifier
    regime = json.loads((_FX.parent / "e2e" / "fixtures" / name).read_text(encoding="utf-8"))[
        "terrain"
    ]["regime_text"]
    side = {"Negative gamma": "Short gamma", "Positive gamma": "Long gamma"}[regime]
    here = min(body["rows"], key=lambda r: (abs(r["strikePrice"] - spot), r["strikePrice"]))
    assert owed["gamma_regime_text"] == f"{side} {here['amplifier_text']}"
    assert owed["into_regime_text"] == side
    assert owed["gamma_regime_tone"] == {"Short gamma": "neg", "Long gamma": "pos"}[side]
    assert owed["amplifier"] == here["amplifier"]
    assert owed["gamma_regime_reason"] is None
    # no quote change of the ticker was captured with the chain: the imbalance says why
    assert (owed["quote_flow"], owed["price_response"]) == (None, None)
    assert owed["quote_flow_reason"] == owed["price_response_reason"] == NO_QUOTES
    assert owed["price_response_note"] is None
    # the header's words and the into-the-close line's time: 30 minutes before the 15:00 CT close
    assert body["into_from_text"] == "02:30 PM CT"
    assert re.fullmatch(r"\d+ h \d\d m to the close", body["to_close_text"])
    assert body["expiry_said"] in {"same-day expiry", f"expiry {body['expirationDate_text']}"}
    assert owed["REGULAR_MARKET_CHANGE_PERCENT_text"] == (
        f"{owed['REGULAR_MARKET_CHANGE_PERCENT']:+.2f}%"
    )
    # each row: against the move is the gamma there for a 0.1% move, signed; the position bar
    # and its outline, the same with the estimate added, both against the largest of either
    sizes = [
        abs(v)
        for r in body["rows"]
        for v in (r["bought_sold"], r["bought_sold_est"])
        if v is not None
    ]
    for row in body["rows"]:
        assert row["dealer_against"] == near(row["gamma_here"] * 0.1, rel=1e-12)
        assert abs(row["dealer_against"]) == near(abs(row["dealer_hedge"]), rel=1e-12)
        assert row["dealer_against_text"][0] == "+-"[row["dealer_against"] < 0]
        if row["bought_sold"] is None:
            assert (row["bought_sold_from_pct"], row["bought_sold_width_pct"]) == (None, None)
        else:
            width = 50.0 * abs(row["bought_sold"]) / max(sizes)
            assert row["bought_sold_width_pct"] == near(width, abs=1e-9)
            start = 50.0 - width if row["bought_sold"] < 0 else 50.0
            assert row["bought_sold_from_pct"] == near(start, abs=1e-9)
        est = row["bought_sold_est"]
        if est is None:
            assert row["bought_sold"] is None
            assert (row["bought_sold_est_text"], row["bought_sold_est_reason"]) == (
                None,
                LOOK_REASON,
            )
            assert row["bought_sold_est_width_pct"] is None
        else:
            assert row["bought_sold_est_text"] == signed_count_text(est)
            assert row["bought_sold_est_reason"] == push_confluence.SIDE_ESTIMATE
            # the warning light: the shares measured, estimated and still unknown, on the hover
            assert " of the contracts measured, " in row["bought_sold_hover"]
            assert row["bought_sold_hover"].endswith(push_confluence.SIDE_ESTIMATE)
            assert row["bought_sold_est_width_pct"] == near(50.0 * abs(est) / max(sizes), abs=1e-9)
        # no session of the capture's ticker is marked yet: Proving from day one
        # (docs/decisions.md, the matrix's grade)
        assert (row["record_grade_text"], row["record_grade_tone"]) == ("Proving", "")
        assert row["record_grade_reason"].startswith("0 sessions marked: ")


def test_with_no_move_left_no_ruler_is_served_and_the_lean_says_why():
    """The agreed page's ruler has no axis without a move left to the close (message 307).

    SPY's 2026-10-22 expiry read at 18:00 that evening, settled: the close ahead is the next
    session's (operator 2026-12-13), which that expiry's volatility prices no move to; MRVL's
    with no live price: each serves no ruler, and the lean's reason, which the page writes in
    the ruler's place, says which. INDUCED on SPY's same-day capture (12:32 ET, Schwab's
    /markets sessions as sent): an at-the-money volatility not known while the session has time
    left, which no capture holds; then the volatility is why, never the close.
    """
    stopped = fixture_json("real_spy_confluence_at_a_stopped_price_2026_10_22.json")
    assert stopped["ruler"] is None
    assert stopped["obligations"]["lean_reason"] == obligations.NO_IMPLIED_MOVE
    assert stopped["to_close_text"] == "21 h 59 m to the close, Fri 10/23 03:00 PM CT"
    for answer in mrvl_answers()["by_expiry"].values():
        assert (answer["ruler"], answer["obligations"]["lean_reason"]) == (
            None,
            obligations.NO_PRICE,
        )
    nothing = (None, obligations.NOTHING_BY_CLOSE)
    open_at, spot = SPY_0DTE.now, SPY_0DTE.spot
    in_session = obligations.horizon(sessions(), open_at, open_at)
    # no contract and no minute of a session: the smile and its Bayes level are not this test's
    bare = ([], [])
    known = push_confluence._moves(20.0, spot, nothing, None, in_session, bare, 0.0, None)
    assert known.sigma_to_close is not None and known.sigma_reason is None
    unknown = push_confluence._moves(None, spot, nothing, None, in_session, bare, 0.0, None)
    assert (unknown.sigma_to_close, unknown.sigma_reason) == (None, obligations.NO_IMPLIED_MOVE)
    seen = obligations.read({}, spot, unknown)
    assert obligations.ahead(spot, unknown, seen)["lean_reason"] == obligations.NO_IMPLIED_MOVE
    # INDUCED: the words of options priced on another price ($VIX's on its future,
    # tests/test_expected_move_v1.py), said of this capture: their smile is none of this
    # price's, that is why and not the missing smile, the move the volatility implies stands,
    # and the model and the options' own odds say it and are not run
    away = "the options are priced on another price"
    there = push_confluence._moves(20.0, spot, nothing, None, in_session, bare, 0.0, away)
    assert (known.smile, known.smile_reason) == (([], []), obligations.NO_SMILE)
    assert (there.smile, there.smile_reason) == (([], []), away)
    assert there.sigma_to_close == known.sigma_to_close
    assert obligations.read({}, spot, there) == obligations.Read(None, away, None, away)
    # read that evening the session's levels stand from its close: the same volatility over the
    # whole day to the next session's close, and no next 15 minutes
    evening = open_at + timedelta(hours=6)
    stood = push_confluence._moves(
        20.0,
        spot,
        nothing,
        None,
        obligations.horizon(sessions(), open_at, evening),
        bare,
        0.0,
        None,
    )
    assert (stood.sigma_reason, stood.near_share) == (None, None)
    assert stood.sigma_to_close == pytest.approx(0.20 * math.sqrt(1.0 / 365.0), rel=1e-12)
    # INDUCED: no /markets answer held: no close is ahead, which is why, whatever the volatility
    for iv in (20.0, None):
        shut = push_confluence._moves(
            iv, spot, nothing, None, obligations.horizon({}, open_at, evening), bare, 0.0, None
        )
        assert (shut.sigma_to_close, shut.sigma_reason) == (None, obligations.NO_CLOSE_AHEAD)


def test_each_option_quote_trade_and_book_sends_the_matrix_again():
    """The matrix is live on its options, not only on the stock's price.

    A contract's quote, trade or book (server.flow_changed, OPTION_PANELS) marks it, as each of
    the ticker's price rows (PRICED_PANELS) and each publication of its levels (LEVELS_PANELS)
    do: its strikes' resting size, their trades and the dealers' position moved by them are read
    at each (operator 2026-12-24: "these numbers and data need to be calculated in real time").
    """
    assert "confluence" in server.OPTION_PANELS
    assert "confluence" in server.PRICED_PANELS
    assert "confluence" in server.LEVELS_PANELS


def test_every_dollar_that_must_trade_moves_the_price_as_much_and_the_funds_part_is_apart():
    """The model's drift from the dealers' hedging and the leveraged funds' trade, and its parts.

    Every dollar moves the price as much, at the rate the square-root law gives all that must
    trade as one order (calc.obligations.drift_parts; docs/SOURCES.md zarinelli-2015), so a
    part moves the price in its share of the dollars, when it trades. By hand in SPY's
    captured session (INDUCED: its volatility 20%, a usual day of 80 million shares): the
    day's move is 0.20 x √(6.5 h / 8,760 h) and an order's drift 0.15 x √(8 / π) x that move
    x √(its shares / 80 million). The dealers buying $3 billion and the funds $1 billion: the
    drift is the law of their $4 billion, as before the parts were timed apart, and the
    funds' part a quarter of it. The funds selling $1 billion instead: the law of the $4
    billion that trade, taken over the $2 billion net, half of it, and less than the law of
    that net alone; the funds' part is minus a quarter. Each part alone, which a run without
    a family reads, is the law of its own dollars. A hedging of $9 million left of $2,400
    million that trade against each other at times of their own (hedging_offset) is priced
    at the rate of the $2,409 million that trade, not of the $9 million. Nothing to trade
    moves nothing, and with no push the model has no drift and no part of one. Fifteen
    minutes before the close half the funds' trade is made in the model, which makes it
    evenly over the session's last 30 minutes (calc.obligations.funds_ahead;
    docs/decisions.md 2026-12-30): beside the dealers' $3 billion the drift still to come
    is the law of the $4 billion over $3.5 billion of them, the funds' part an eighth of
    that law, and the funds' alone half the law of their own $1 billion; the dealers'
    alone is what it was.
    """
    open_at, spot = SPY_0DTE.now, SPY_0DTE.spot
    in_session = obligations.horizon(sessions(), open_at, open_at)
    day_move = 0.20 * math.sqrt(6.5 / 8760.0)

    def law(dollars: float) -> float:
        size = 0.15 * math.sqrt(8.0 / math.pi) * day_move * math.sqrt(abs(dollars) / spot / 80e6)
        return math.copysign(size, dollars)

    def moves(
        parts: tuple[float, float] | None,
        offset: float = 0.0,
        span: obligations.Horizon = in_session,
    ) -> obligations.Moves:
        why = None if parts is not None else obligations.NOTHING_BY_CLOSE
        shape = ([], [])
        return push_confluence._moves(20.0, spot, (parts, why), 80e6, span, shape, offset, None)

    same = moves((3.0e9, 1.0e9))
    assert same.drift == pytest.approx(law(4.0e9), rel=1e-12)
    assert same.drift_late == pytest.approx(law(4.0e9) / 4.0, rel=1e-12)
    against = moves((3.0e9, -1.0e9))
    assert against.drift == pytest.approx(law(4.0e9) / 2.0, rel=1e-12)
    assert against.drift_late == pytest.approx(-law(4.0e9) / 4.0, rel=1e-12)
    assert against.drift is not None and against.drift < law(2.0e9)
    assert against.drift_hedging == pytest.approx(law(3.0e9), rel=1e-12)
    assert against.drift_funds == pytest.approx(law(-1.0e9), rel=1e-12)
    assert against.drift_reason is None
    opposed = moves((9.0e6, 0.0), 2.4e9)
    assert opposed.drift == pytest.approx(law(2.409e9) * 9.0 / 2409.0, rel=1e-12)
    assert opposed.drift_hedging == pytest.approx(law(2.409e9) * 9.0 / 2409.0, rel=1e-12)
    assert opposed.drift is not None and opposed.drift < law(9.0e6) / 10.0
    still = moves((0.0, 0.0))
    assert (still.drift, still.drift_late, still.drift_reason) == (0.0, 0.0, None)
    none = moves(None)
    assert (none.drift, none.drift_late, none.drift_hedging, none.drift_funds) == (None,) * 4
    assert none.drift_reason == obligations.NOTHING_BY_CLOSE
    shut = in_session.horizon_close
    assert shut is not None
    near_close = shut - timedelta(minutes=15)
    last = moves((3.0e9, 1.0e9), span=obligations.horizon(sessions(), near_close, near_close))
    assert last.horizon_minutes == pytest.approx(15.0, rel=1e-12)
    assert last.drift == pytest.approx(law(4.0e9) * 3.5 / 4.0, rel=1e-12)
    assert last.drift_late == pytest.approx(law(4.0e9) * 0.5 / 4.0, rel=1e-12)
    assert last.drift_funds == pytest.approx(law(1.0e9) / 2.0, rel=1e-12)
    assert last.drift_hedging == pytest.approx(law(3.0e9), rel=1e-12)
