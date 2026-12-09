"""The strike views follow the one expiry the page chooses.

GEX by Strike, the Gamma chart's profiles, Right Now's migration and the Desk map read the
`strikes` panel at the page's expiry choice (`expiry`): a listed expiry's rows are that expiry's
contracts alone, as Schwab sent them; All Expirations (None) every expiry's; an expiry the chain
does not list is said, never answered with another expiry's rows. The migration compares the same
expiry on the prior day, and shows no change where that day did not list it.

Real data: two days of Schwab's PCG chain (tests/fixtures, captured 2026-09-24 and 2026-09-25,
six expiries each), each priced by the one producer at its capture. Expected values are worked
out here from the raw chain: net GEX per 1% at a strike = the calls' gamma x open interest x
multiplier x spot^2 x 1% less the puts', with Schwab's gamma as sent.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

import server
import time_et
from calc.math_exposure_core import bucket_metric, merge_exposure_books
from calc.terrain_engine import compute_terrain
from option_contract import read_chain
from push import strike_bars as push_strike_bars
from push import strikes as push_strikes
from push.answers import NotAvailable
from push.asked import PanelAsk
from push.strike_bars import BarKey
from push.strike_rows import ServedRow
from push.strikes import NotListed, StrikesPanel
from state import level_store
from tests.feed_live_helper import levels_of
from tests.real_chains import number, quoted
from tests.shared_helpers import expiration_of

TK = "PCG"
_FX = json.loads(
    (Path(__file__).resolve().parent / "fixtures" / "real_pcg_two_day_chain.json").read_text(
        encoding="utf-8"
    )
)
THURSDAY, FRIDAY = _FX["days"]
#: every strike, so every row of the book is served whatever the price
EVERY: PanelAsk = {"scope": "all", "centre": None, "shift": 0}
#: an expiry both days list, as Schwab's expirationDate sent it, and (INDUCED) one neither lists
#: (a Saturday) in that form
CHOSEN = expiration_of(FRIDAY["contracts"], "2026-10-16")
NOT_LISTED = "2026-10-17T20:00:00.000+00:00"
#: the expiry the migration tests leave out or blank, as Schwab sent it
OCT30 = expiration_of(FRIDAY["contracts"], "2026-10-30")


def _at(day: dict) -> datetime:
    return datetime.fromtimestamp(day["ts_utc"], time_et.ET)


def _snap(contracts: list[dict], day: dict):
    return compute_terrain(
        TK, read_chain(contracts), day["spot"], now=_at(day), sessions=time_et.sessions()
    )


def _verdict(panel: Mapping[str, object]) -> dict[str, object]:
    """Return the levels' verdict a panel is served with (its `levels_` keys)."""
    return {k: v for k, v in panel.items() if k.startswith("levels_")}


@pytest.fixture
def published():
    """Friday's chain published by the one producer, Thursday's levels as its prior day."""
    at = FRIDAY["ts_utc"]
    server._publish_levels(
        TK, read_chain(FRIDAY["contracts"]), at, chain_spot=(FRIDAY["spot"], at), now=_at(FRIDAY)
    )
    levels = level_store.published_levels(TK)
    assert levels is not None, TK
    level_store.publish(TK, replace(levels, prior_day=_snap(THURSDAY["contracts"], THURSDAY)))
    try:
        yield levels_of(TK)
    finally:
        with level_store._lock:
            level_store._levels.pop(TK, None)


def _rows_of(body: StrikesPanel | NotListed | NotAvailable) -> StrikesPanel:
    """Return the strikes panel answered with its rows, said so."""
    assert "today" in body, body
    return body


def _strikes(expiry: str | None) -> StrikesPanel:
    """Return the strikes panel of Friday's chain at `expiry`, one the chain lists."""
    asked: PanelAsk = {**EVERY, "expirationDate": expiry}
    return _rows_of(push_strikes.strikes(TK, FRIDAY["ts_utc"], asked))


def _net_gex(contracts: list[dict], spot: float) -> dict[float, float | None]:
    """Each strike's net GEX per 1% over `contracts`, worked out from the raw chain.

    None at a strike where a contract's open interest, or the gamma of one with open interest,
    is no number: a sum missing a part is not known.
    """
    totals: dict[float, float] = {}
    unknown: set[float] = set()
    for c in contracts:
        k = float(c["strikePrice"])
        oi, gamma = number(c.get("openInterest")), number(c.get("gamma"))
        if oi is None or (oi > 0 and gamma is None):
            unknown.add(k)
            continue
        sign = 1.0 if c["putCall"] == "CALL" else -1.0
        if oi == 0:
            part = 0.0
        else:
            assert gamma is not None, c["symbol"]  # one with open interest sends it (above)
            part = sign * gamma * oi * c["multiplier"] * spot * spot * 0.01
        totals[k] = totals.get(k, 0) + part  # a running total: the sum of nothing is 0
    return {**totals, **dict.fromkeys(unknown)}


def _of(contracts: list[dict], expiry: str) -> list[dict]:
    return [c for c in contracts if c["expirationDate"] == expiry]


def _served(rows: Sequence[ServedRow]) -> dict[float, float | None]:
    return {r["strikePrice"]: r["value"] for r in rows}


def test_a_chosen_expirys_gex_by_strike_is_its_own_contracts_alone(published):
    spot = published.snap.computed_spot
    listed = sorted({c["expirationDate"] for c in FRIDAY["contracts"]})
    assert len(listed) == 6
    for expiry in listed:
        body = _strikes(expiry)
        # the day of Schwab's instant in ET, MM/DD/YYYY (its 20:00 or 21:00 UTC is that ET day)
        assert (body["expirationDate"], body["expirationDate_text"]) == (
            expiry,
            f"{expiry[5:7]}/{expiry[8:10]}/{expiry[:4]}",
        )
        want = _net_gex(_of(FRIDAY["contracts"], expiry), spot)
        got = _served(body["today"])
        assert set(got) == set(want), expiry
        for k, v in want.items():
            assert got[k] == (None if v is None else pytest.approx(v, rel=1e-9)), (expiry, k)
    # one expiry is not every expiry: the front one's 0.0 at a strike is not the book's sum there
    front, every = _served(_strikes(listed[0])["today"]), _served(_strikes(None)["today"])
    assert any(front[k] != every[k] for k in front)


def test_all_expirations_is_every_expirys_contracts(published):
    body = _strikes(None)
    assert (body["expirationDate"], body["expirationDate_text"]) == (None, "All Expirations")
    want = _net_gex(FRIDAY["contracts"], published.snap.computed_spot)
    got = _served(body["today"])
    assert set(got) == set(want)
    for k, v in want.items():
        assert got[k] == (None if v is None else pytest.approx(v, rel=1e-9)), k
    # the largest row is of the same rows
    _size, top = max(
        ((abs(v), r) for r in body["today"] if (v := r["value"]) is not None),
        key=lambda pair: pair[0],
    )
    largest = body["max_abs_row"]
    assert largest is not None and largest["strikePrice"] == top["strikePrice"]


def test_an_expiry_with_no_open_interest_has_no_largest_row():
    """AMZN's chain of 2026-11-12: Schwab sent open interest 0 for every 2026-12-31 contract.

    Every strike's net GEX, DEX and open interest there is 0, a known value; the largest of
    them is none, by the one ranking of a largest at a strike (strike_of_largest: above 0), so
    no row is labelled the largest, never a 0 named so.
    """
    real, tk = quoted("amzn"), "AMZN"
    expiry = expiration_of(real.chain, "2026-12-31")
    sent = [c["openInterest"] for c in real.chain if c["expirationDate"] == expiry]
    assert sent and set(sent) == {0}
    at = real.now.timestamp()
    server._publish_levels(tk, read_chain(real.chain), at, chain_spot=(real.spot, at), now=real.now)
    try:
        body = _rows_of(push_strikes.strikes(tk, at, {**EVERY, "expirationDate": expiry}))
    finally:
        with level_store._lock:
            level_store._levels.pop(tk, None)
    assert body["today"] and {r["value"] for r in body["today"]} == {0.0}
    assert body["max_abs_row"] is None
    for m, measure in body["measures"].items():
        assert {r["value"] for r in measure["rows"]} == {0.0}, m
        assert measure["max_abs_row"] is None, m


@pytest.mark.usefixtures("published")
def test_an_expiry_the_chain_does_not_list_is_said_never_another():
    body = push_strikes.strikes(TK, FRIDAY["ts_utc"], {**EVERY, "expirationDate": NOT_LISTED})
    assert "today" not in body and "migration" not in body
    assert body["available"] is False
    assert body["reason"] == "the chain lists no contracts for 10/17/2026"
    assert "levels_state" in body and body["levels_state"]  # the verdict stands beside the reason


def test_an_expiry_that_is_not_a_date_or_none_is_said():
    body = push_strikes.strikes(TK, FRIDAY["ts_utc"], {**EVERY, "expirationDate": 20261016})
    assert body == {
        "ticker": TK,
        "available": False,
        "reason": "expirationDate 20261016 is not an expirationDate or null",
    }
    no_expiry = push_strikes.strikes(TK, FRIDAY["ts_utc"], EVERY)
    assert "today" not in no_expiry and no_expiry["available"] is False, no_expiry


def test_the_migration_compares_the_same_expiry_on_the_prior_day(published):
    spot_then = published.prior_day.computed_spot
    body = _strikes(CHOSEN)
    m = body["migration"]
    prior_want = _net_gex(_of(THURSDAY["contracts"], CHOSEN), spot_then)
    compared = 0
    # each GEX row of the whole window ("all") carries its own prior and change
    for r in body["today"]:
        was = prior_want.get(r["strikePrice"])
        assert r["prior"] == (None if was is None else pytest.approx(was, rel=1e-9)), r[
            "strikePrice"
        ]
        if r["value"] is not None and was is not None:
            assert r["net_gex_change"] == pytest.approx(r["value"] - was, rel=1e-9, abs=1e-6)
            compared += 1
        else:
            assert r["net_gex_change"] is None and r["net_gex_change_text"] is None
    assert m["compared"] and compared > 10 and m["migration_note"] is None
    # like with like: the prior day's whole book is not what this expiry is compared with
    whole = _net_gex(THURSDAY["contracts"], spot_then)
    assert any(
        r["prior"] != whole.get(r["strikePrice"]) for r in body["today"] if r["prior"] is not None
    )


def test_an_expiry_the_prior_day_did_not_list_shows_no_change(published):
    """INDUCED: Thursday's chain without its 2026-10-30 expiry, as a day before it was listed."""
    thursday = [c for c in THURSDAY["contracts"] if c["expirationDate"] != OCT30]
    level_store.publish(TK, replace(published, prior_day=_snap(thursday, THURSDAY)))
    body = _strikes(OCT30)
    m = body["migration"]
    assert body["today"]
    assert all(r["prior"] is None and r["net_gex_change"] is None for r in body["today"])
    assert all(r["net_gex_change_text"] is None for r in body["today"])
    assert not m["compared"] and m["grew"] == [] and m["shrank"] == []
    assert m["migration_note"] == "The prior day's chain lists no contracts for 10/30/2026."
    # the expiry the prior day did list is still compared
    assert _strikes(CHOSEN)["migration"]["compared"]


def test_with_no_prior_day_the_migration_says_so(published):
    level_store.publish(TK, replace(published, prior_day=None))
    m = _strikes(CHOSEN)["migration"]
    assert not m["compared"] and m["migration_note"] == push_strikes.NO_PRIOR_DAY


def test_a_prior_day_with_no_value_known_at_any_strike_says_so(published):
    """INDUCED: Thursday's chain with no open interest sent.

    The prior day lists the expiry and no strike's net GEX is known that day, so nothing is
    compared, and the migration says that reason: not that no prior day is held, nor that the
    prior day's chain does not list the expiry.
    """
    thursday = [{k: v for k, v in c.items() if k != "openInterest"} for c in THURSDAY["contracts"]]
    level_store.publish(TK, replace(published, prior_day=_snap(thursday, THURSDAY)))
    body = _strikes(CHOSEN)
    m = body["migration"]
    assert len(body["today"]) > 10
    assert all(r["prior"] is None and r["net_gex_change"] is None for r in body["today"])
    assert not m["compared"] and (m["grew"], m["shrank"]) == ([], [])
    assert m["migration_note"] == "No strike has a net GEX on both days."


def test_each_level_is_served_against_the_prior_days_own_with_its_texts(published):
    """PCG's largest call gamma strike moved from 13 to 12 between the captures; its put stood.

    Neither day has a gamma flip. The levels' moves are served as one sentence, each level with
    both days' strikes and the move as the screen shows them: a move down signed, none as
    "unchanged", and a level not known on a day left out, never shown with "-" in it.
    """
    today, prior = published.snap, published.prior_day
    assert (prior.call_wall, today.call_wall) == (13.0, 12.0)
    assert (prior.put_wall, today.put_wall) == (13.0, 13.0)
    assert prior.gamma_flip is None and today.gamma_flip is None
    for expiry in (None, CHOSEN):  # the levels are the book's, whichever expiry is shown
        assert _strikes(expiry)["level_moves_said"] == (
            "Levels since the prior close: Gamma Call 13 → 12 (-1) · Gamma Put 13 → 13 (unchanged)"
        )


def _bars(key: BarKey, expiry: str | None) -> dict[float, float | None]:
    asked: PanelAsk = {**EVERY, "expirationDate": expiry}
    body = push_strike_bars.strike_bars(key, TK, FRIDAY["ts_utc"], asked)
    assert "rows" in body, body
    assert body["expirationDate"] == expiry
    return {r["strikePrice"]: r["value"] for r in body["rows"]}


def test_vanna_and_charm_by_strike_are_the_chosen_expirys_alone(published):
    """Each expiry's vanna is the net vanna of its own priced contracts, its charm its own map's.

    The producer priced each expiry once (snap.exposure_books by (expiry, DTE),
    snap.charm_by_expiry):
    the chosen expiry's rows are those of its contracts alone; All Expirations the whole book's.
    """
    snap = published.snap
    for expiry in sorted({c["expirationDate"] for c in FRIDAY["contracts"]}):
        own, _ = merge_exposure_books(
            b for (e, _d), b in snap.exposure_books.items() if e == expiry
        )
        # every strike of the expiry, one whose value is not known with None (drawn '-')
        want = {k: bucket_metric(b, "net_vanna") for k, b in own.items()}
        assert _bars("vanna", expiry) == want, expiry
        charm = snap.charm_by_expiry[expiry]
        want = {k: b["net_charm"] for k, b in charm.items()}
        assert _bars("charm", expiry) == want, expiry
    whole = {k: b["net_charm"] for k, b in snap.charm_by_strike.items()}
    assert _bars("charm", None) == whole
    assert _bars("charm", CHOSEN) != whole  # one expiry is not every one
    assert (
        push_strike_bars.strike_bars(
            "vanna", TK, FRIDAY["ts_utc"], {**EVERY, "expirationDate": NOT_LISTED}
        )["reason"]
        == "the chain lists no contracts for 10/17/2026"
    )


def test_an_expiry_with_no_value_known_has_no_bar_and_says_so():
    """INDUCED: Friday's chain with the 2026-10-30 expiry's open interest not sent.

    No vanna, charm, DEX or open interest of that expiry is known: every strike stands with no
    value, never 0 and never left out, so it has no bar and its text says so ('-'), as the GEX
    rows of that expiry stand, and the vanna and charm panels count the contracts sent without
    their open interest; the expiry beside it is answered as before.
    """
    blank = OCT30
    chain = [
        {k: v for k, v in c.items() if k != "openInterest" or c["expirationDate"] != blank}
        for c in FRIDAY["contracts"]
    ]
    unsent = sum(c["expirationDate"] == blank for c in FRIDAY["contracts"])
    at = FRIDAY["ts_utc"]
    server._publish_levels(
        TK, read_chain(chain), at, chain_spot=(FRIDAY["spot"], at), now=_at(FRIDAY)
    )
    try:
        # the levels' verdict at that instant, as the strikes panel serves it: one for every screen
        verdict = _verdict(push_strikes.strikes(TK, at, {**EVERY, "expirationDate": blank}))
        assert set(verdict) == {
            "levels_state",
            "levels_stale_reason",
            "levels_age_text",
            "levels_time_ct",
            "levels_state_text",
        }
        for key, method in push_strike_bars.STRIKE_BAR_METHODS.items():
            body = push_strike_bars.strike_bars(key, TK, at, {**EVERY, "expirationDate": blank})
            assert "rows" in body, body
            assert _verdict(body) == verdict, key
            rows = body["rows"]
            assert len(rows) > 10 and all(r["value"] is None and r["text"] is None for r in rows)
            assert {k: v for k, v in body.items() if k not in verdict and k != "rows"} == {
                "ticker": TK,
                "available": True,
                "expirationDate": blank,
                "view": {**body["view"], "max_abs": None},
                "scope": "all",
                "reason": None,
                "method": method,
                "left_out_said": (
                    f"Leaves out {unsent} contracts whose open interest Schwab did not send."
                ),
            }, key
            beside = push_strike_bars.strike_bars(key, TK, at, {**EVERY, "expirationDate": CHOSEN})
            assert "rows" in beside, beside
            assert beside["available"] and beside["reason"] is None, key
            assert beside["rows"] and all(
                set(r) == {"strikePrice", "value", "strikePrice_text", "text", "marks"}
                for r in beside["rows"]
            ), key
        gex = _rows_of(push_strikes.strikes(TK, at, {**EVERY, "expirationDate": blank}))
        assert len(gex["today"]) > 10
        assert all(r["value"] is None and r["text"] is None for r in gex["today"])
        assert gex["max_abs_row"] is None and gex["view"]["max_abs"] is None
        for w in gex["measures"].values():
            assert len(w["rows"]) > 10 and all(r["value"] is None for r in w["rows"])
            assert w["max_abs_row"] is None
    finally:
        with level_store._lock:
            level_store._levels.pop(TK, None)
