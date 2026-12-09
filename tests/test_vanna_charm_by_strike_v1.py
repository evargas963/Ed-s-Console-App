"""The Vanna and Charm panels the page's socket sends (push.strike_bars).

Operator field-inventory audit, 2026-09-13: both wrap ALREADY-canonical, already-tested faucets --
math_exposure_core.compute_exposures_by_strike's own call_vanna/put_vanna (RC-211's exact
BS-vanna faucet) and calc.math_levels.compute_charm_by_strike -- read off the snapshot
_publish_levels last
published (the vanna and charm rows of its per-strike view, each expiry's and the whole book's),
zero extra vendor calls or pricing. These tests
prove the wiring, not the math (bs_vanna_array/bs_charm_array/compute_charm_by_strike are proven
elsewhere: test_charm_by_strike_v1.py, test_charm_sign_finite_difference.py).

Real data: CRWD's 2026-10-16 chain captured 2026-10-07 10:38:40 ET (tests/real_chains.py), priced
at its capture instant, and CRWD's LEVELONE_EQUITIES message the daemon received at 10:38:00 ET
(tests/fixtures/real_crwd_quote_2026_10_07.json), the live price the panels serve beside it.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

import live_market_plane as lmp
import server
import time_et
from calc.math_exposure_core import bucket_metric, compute_exposures_by_strike
from calc.math_levels import compute_charm_by_strike
from calc.terrain_engine import front_expiry
from numeric_contract import fixed_text
from option_contract import read_chain
from push import chain as push_chain
from push import confluence as push_confluence
from push import strike_bars as push_strike_bars
from push import strikes as push_strikes
from push import surface as push_surface
from push import tape as push_tape
from push import terrain as push_terrain
from push.asked import PanelAsk
from push.strike_bars import BarKey, StrikeBarPanel
from state import level_store
from tests.conftest import MARKETS_ANSWERS
from tests.feed_live_helper import ROUND_SEC, daemon_status, mark_feed_down, mark_feed_live
from tests.real_chains import CRWD, NFLX, quoted
from tests.shared_helpers import expiration_of

_SPOT = CRWD.spot
#: the instant the panels are read: the chain's capture, when its levels are published
_AT = CRWD.now.timestamp()
_CONTRACTS = read_chain(CRWD.chain)
_QUOTE = json.loads(
    (Path(__file__).resolve().parent / "fixtures" / "real_crwd_quote_2026_10_07.json").read_text(
        encoding="utf-8"
    )
)
TK = server.ticker_storage_key("CRWD")
#: the windows a page asks: Auto and All, following the price, at All Expirations
AUTO: PanelAsk = {"scope": "auto", "centre": None, "shift": 0, "expirationDate": None}
ALL: PanelAsk = {**AUTO, "scope": "all"}
#: how long after the chain's capture the panels are read again with nothing renewed (INDUCED):
#: ten minutes, past two of the daemon's chain rounds, so the levels read STALE
LATER = 600.0
#: the levels' verdict a panel of the levels' values is served with (push.verdict.LevelsVerdict)
VERDICT = ("levels_state", "levels_stale_reason", "levels_age_text", "levels_time_ct")


def _clear():
    with level_store._lock:
        level_store._levels.pop(TK, None)
    server._gamma_surface_seq.pop(TK, None)
    lmp._by_ticker.pop(TK, None)


def _panel(key: BarKey, tk: str, at: float, window: PanelAsk) -> StrikeBarPanel:
    """Return the bar panel `key` of `tk` at `at`, with its rows (its levels are published)."""
    answer = push_strike_bars.strike_bars(key, tk, at, window)
    assert "rows" in answer, answer
    return answer


def _put_live_chain():
    """CRWD's chain published by the one producer at its capture."""
    at = CRWD.now.timestamp()
    server._publish_levels(TK, _CONTRACTS, at, chain_spot=(_SPOT, at), now=CRWD.now)


def setup_function(_fn):
    _clear()


def teardown_function(_fn):
    _clear()


def test_vanna_by_strike_unavailable_with_no_cached_chain():
    body = push_strike_bars.strike_bars("vanna", TK, _AT, AUTO)
    assert body["available"] is False
    assert body["reason"] == "no levels published for this ticker yet"


def test_charm_by_strike_unavailable_with_no_cached_chain():
    body = push_strike_bars.strike_bars("charm", TK, _AT, AUTO)
    assert body["available"] is False
    assert body["reason"] == "no levels published for this ticker yet"


@pytest.mark.parametrize(
    ("params", "words"),
    [
        ({**AUTO, "scope": "most"}, "scope 'most' is not one of auto, wider, all"),
        ({**AUTO, "centre": "high"}, "centre 'high' is not a strike"),
        ({**AUTO, "centre": True}, "centre True is not a strike"),
        ({**AUTO, "shift": 1.5}, "shift 1.5 is not a whole number of rows"),
        ({"centre": None, "shift": 0}, "scope None is not one of auto, wider, all"),
        ({"scope": "auto", "centre": None}, "shift None is not a whole number of rows"),
        ({"scope": "auto", "shift": 0, "expirationDate": None}, "the window names no centre"),
        ({"scope": "auto", "centre": None, "shift": 0}, "the request names no expirationDate"),
        (
            {**AUTO, "expirationDate": 20261016},
            "expirationDate 20261016 is not an expirationDate or null",
        ),
        # INDUCED: an expirationDate CRWD's chain does not list, in the form Schwab sends one
        (
            {**AUTO, "expirationDate": "2026-10-17T20:00:00.000+00:00"},
            "the chain lists no contracts for 10/17/2026",
        ),
    ],
)
def test_a_window_the_panel_cannot_draw_is_unavailable_with_its_words(params, words):
    """A page's parameters the route refused (422) are the panel's reason, never a default.

    An expiry CRWD's chain does not list is said, never answered with another expiry's rows.
    """
    _put_live_chain()
    for rows in ("vanna", "charm"):
        body = push_strike_bars.strike_bars(rows, TK, _AT, params)
        assert body == {"ticker": TK, "available": False, "reason": words}


def test_a_window_that_names_no_centre_is_said_never_read_as_following_the_price():
    """A request with no `centre` is not one whose centre is null: each panel says which.

    The page sends `centre` with every window, null to follow the price (ed-core.js
    windowParams). The strikes panel, both bar panels and the heatmap read the window through
    the one reader (strike_rows.window_asked): a request without it is answered with why, and
    the same request with `centre` null with its rows, as before.
    """
    _put_live_chain()
    at = CRWD.now.timestamp()
    no_centre: PanelAsk = {"scope": "auto", "shift": 0, "expirationDate": None}
    said = {"ticker": TK, "available": False, "reason": "the window names no centre"}
    assert push_strikes.strikes(TK, at, no_centre) == said
    strikes = push_strikes.strikes(TK, at, AUTO)
    assert "today" in strikes and len(strikes["today"]) == 11, strikes
    for key in ("vanna", "charm"):
        assert push_strike_bars.strike_bars(key, TK, at, no_centre) == said
        assert len(_panel(key, TK, at, AUTO)["rows"]) == 11
    heat = push_surface.gamma_surface(TK, at, {**AUTO, "cols": None}, requested=False)
    assert heat["available"] is True and len(heat["cells"]) == 11
    assert push_surface.gamma_surface(TK, at, {**no_centre, "cols": None}, requested=False) == said


def test_a_request_that_names_no_expiry_is_said_by_every_panel_in_the_same_words():
    """One rule reads the expiry a request asks for (strike_rows.expiry_chosen).

    The page sends `expirationDate` with every such request, null for the panel's own choice of
    no one expiry (ed-core.js windowAtExpiry). The strikes panel, both bar panels, the heatmap and
    the chain's reader each answer a request without it with the rule's words, and an expiry that
    is no date with its other words; a null expiry is read as before. The heatmap's `cols` is its
    own key: without it the heatmap says so.
    """
    _put_live_chain()
    at = CRWD.now.timestamp()
    no_expiry: PanelAsk = {"scope": "auto", "centre": None, "shift": 0}
    missing = "the request names no expirationDate"
    wrong = "expirationDate 20261016 is not an expirationDate or null"
    refused = push_strikes.strikes(TK, at, no_expiry)
    assert "reason" in refused and refused["reason"] == missing, refused
    for key in ("vanna", "charm"):
        assert push_strike_bars.strike_bars(key, TK, at, no_expiry)["reason"] == missing
    heat: PanelAsk = {**no_expiry, "cols": None}
    assert push_surface.gamma_surface(TK, at, heat, requested=False)["reason"] == missing
    not_a_date = push_surface.gamma_surface(
        TK, at, {**heat, "expirationDate": 20261016}, requested=False
    )
    assert not_a_date["reason"] == wrong
    no_cols = push_surface.gamma_surface(TK, at, AUTO, requested=False)
    assert no_cols["reason"] == "the heatmap's window names no cols"
    assert push_chain.expiry_asked(TK, at, {}).reason == missing
    assert push_chain.expiry_asked(TK, at, {"expirationDate": 20261016}).reason == wrong
    front = push_chain.expiry_asked(TK, at, {"expirationDate": None})
    assert front.reason is None and front.asked_contracts


def test_vanna_by_strike_matches_the_same_canonical_faucet_call_vanna_minus_put_vanna():
    _put_live_chain()
    # Schwab's CRWD quote in the daemon's plane, as the daemon takes it in: its price row
    lmp.record_from_level_one_equity(TK, _QUOTE["content"], received_ts=_QUOTE["ts_recv"])
    mark_feed_live(TK, now=_AT)

    body = _panel("vanna", TK, _AT, ALL)
    assert body["available"] is True
    # the row marked is the live price's (the header's own); the panel serves no price beside it
    live = _QUOTE["content"]["LAST_PRICE"]
    marked = [r["strikePrice"] for r in body["rows"] if r["marks"]]
    assert marked == [min((r["strikePrice"] for r in body["rows"]), key=lambda k: abs(k - live))]
    assert not {"spot", "priced_at_spot"} & set(body)
    rows = {r["strikePrice"]: r["value"] for r in body["rows"]}
    assert rows, "a real chain must yield at least one vanna row"

    # the same chain at the same instant: the published rows are the faucet's own values
    exposures, _ = compute_exposures_by_strike(
        _CONTRACTS, spot=_SPOT, now=CRWD.now, sessions=time_et.sessions()
    )
    checked = 0
    for k, b in exposures.items():
        expected = bucket_metric(b, "net_vanna")
        if expected is None:  # a leg's vanna input Schwab did not send: no row
            assert float(k) not in rows
            continue
        assert rows[float(k)] == expected
        checked += 1
    assert checked > 5


def test_charm_by_strike_matches_the_same_canonical_faucet_compute_charm_by_strike():
    _put_live_chain()
    body = _panel("charm", TK, _AT, ALL)
    assert body["available"] is True
    rows = {r["strikePrice"]: r["value"] for r in body["rows"]}
    assert rows, "a real chain must yield at least one charm row"

    # the same chain at the same instant: the published rows are the faucet's own values
    per_ch = compute_charm_by_strike(_CONTRACTS, _SPOT, now=CRWD.now, sessions=time_et.sessions())
    checked = 0
    for k, b in per_ch.items():
        net = b.get("net_charm")
        if net is None:
            continue
        assert rows[float(k)] == float(net)
        checked += 1
    assert checked > 5


#: the panels the Vanna / Charm browser test draws (tests/e2e/console-options-vanna-charm.spec.js)
E2E_PANELS = Path(__file__).resolve().parent / "e2e" / "fixtures" / "vanna_charm_panels_crwd.json"


def build_e2e_panels() -> dict:
    """Return the panels of CRWD's real chain as the page's socket sends them.

    Vanna, Charm and the per-strike rows every Gamma view reads (strikes), each in the page's
    default window (Auto, following the price), with Schwab's CRWD price as the live price, at
    the chain's instant (the levels' verdict served with each is of that instant). At that
    instant too: the strikes in the Wider and All windows, the levels (terrain) and the heatmap
    (surface, Auto, every column and expiry). INDUCED: Vanna and Charm read LATER seconds on with
    no chain or heartbeat since (`vanna_stale`, `charm_stale`). Regenerate the browser tests'
    file with write_e2e_panels.
    """
    _clear()
    try:
        _put_live_chain()
        at = _QUOTE["ts_recv"]  # when the daemon received it
        chain_at = CRWD.now.timestamp()
        # the daemon's last status stands, its round of the watchlist reported (ROUND_SEC), its
        # feed not live: none left by another test decides the verdict
        lmp.record_feed_heartbeat(daemon_status(at, chain_round_sec=ROUND_SEC))
        mark_feed_down()
        lmp.record_from_level_one_equity(TK, _QUOTE["content"], received_ts=at)
        return json.loads(
            json.dumps(
                {
                    "vanna": push_strike_bars.strike_bars("vanna", TK, chain_at, AUTO),
                    "charm": push_strike_bars.strike_bars("charm", TK, chain_at, AUTO),
                    "vanna_stale": push_strike_bars.strike_bars(
                        "vanna", TK, chain_at + LATER, AUTO
                    ),
                    "charm_stale": push_strike_bars.strike_bars(
                        "charm", TK, chain_at + LATER, AUTO
                    ),
                    "strikes": push_strikes.strikes(TK, chain_at, AUTO),
                    "strikes_wider": push_strikes.strikes(TK, chain_at, {**AUTO, "scope": "wider"}),
                    "strikes_all": push_strikes.strikes(TK, chain_at, ALL),
                    "terrain": push_terrain.terrain(TK, chain_at),
                    "surface": push_surface.gamma_surface(
                        TK,
                        chain_at,
                        {**AUTO, "cols": None, "expirationDate": None},
                        requested=False,
                    ),
                    "tape": push_tape.tape(TK, chain_at),
                }
            )
        )
    finally:
        _clear()


def write_e2e_panels() -> None:
    """Regeneration utility (never called by a test).

    Schwab's /markets answers held as the tests hold them (tests/conftest.py), then the panels
    written to the browser tests' file:
    python -c "import tests.conftest, tests.test_vanna_charm_by_strike_v1 as t;
    t.write_e2e_panels()"
    """
    for a in json.loads(MARKETS_ANSWERS.read_text(encoding="utf-8"))["answers"].values():
        if a["status"] == 200:
            time_et.record_markets(json.loads(a["body"]))
    E2E_PANELS.write_text(json.dumps(build_e2e_panels(), indent=2) + "\n", encoding="utf-8")


def test_the_browser_tests_panels_are_the_producers_own():
    assert json.loads(E2E_PANELS.read_text(encoding="utf-8")) == build_e2e_panels()


@pytest.mark.parametrize("key", ["vanna", "charm"])
def test_the_bars_are_served_with_the_levels_verdict_and_stand_marked_stale(key):
    """The rows are the published levels', so the levels' verdict is served with them.

    At the chain's instant it is the one the strikes panel serves (one verdict, every screen):
    LIVE, the time of the newest value Schwab sent in the chain and its age (10 s before the
    capture). INDUCED: read LATER seconds on with no chain or heartbeat since, the same rows stand,
    and the verdict says STALE with that time, the age and why. The tabs draw it
    (tests/e2e/console-options-vanna-charm.spec.js).
    """
    panels = build_e2e_panels()
    live, stale = panels[key], panels[f"{key}_stale"]
    at = CRWD.now.timestamp()
    sent = max(c.sent_at for c in _CONTRACTS if c.sent_at is not None)
    assert {k: live[k] for k in VERDICT} == {k: panels["strikes"][k] for k in VERDICT}
    assert (live["levels_state"], live["levels_age_text"]) == (
        lmp.LIVE,
        time_et.age_text(at - sent),
    )
    assert live["levels_time_ct"] == stale["levels_time_ct"] == time_et.ct_label(sent)
    # the age the reason says is the one beside it: the levels' Schwab time to the read
    old = at + LATER - sent
    assert (stale["levels_state"], stale["levels_age_text"]) == ("STALE", time_et.age_text(old))
    assert stale["levels_stale_reason"].startswith(f"levels are {fixed_text(old, 0)}s old")
    assert stale["rows"] == live["rows"] and len(live["rows"]) == 11


def test_vanna_and_charm_rows_are_sorted_by_strike_ascending():
    _put_live_chain()
    v_rows = _panel("vanna", TK, _AT, AUTO)["rows"]
    c_rows = _panel("charm", TK, _AT, AUTO)["rows"]
    assert [r["strikePrice"] for r in v_rows] == sorted(r["strikePrice"] for r in v_rows)
    assert [r["strikePrice"] for r in c_rows] == sorted(r["strikePrice"] for r in c_rows)


#: SPY's whole chain of 2026-11-12 10:30 ET, valued at 18:00 ET that day: its 2026-11-12 expiry
#: has settled and Schwab still lists it
SPY_BOOK = quoted("spy")
SETTLED_DAY = expiration_of(SPY_BOOK.chain, "2026-11-12")
#: the next day's expiry, as Schwab's expirationDate sent it
NEXT_DAY = expiration_of(SPY_BOOK.chain, "2026-11-13")
#: $SPX's 2026-10-16 contracts of both roots at three strikes, captured 2026-09-28
_SPX = "real_spx_chain_contracts_2026_09_28.json"
AFTER_CLOSE = datetime(2026, 11, 12, 18, 0, tzinfo=time_et.ET)


def test_a_settled_contract_leaves_the_vanna_of_every_live_one_known():
    """A settled contract holds no vanna: every expiry's vanna is its live contracts' alone.

    Charm's rule (compute_charm_by_strike leaves a settled contract out): a strike with a live
    contract has the live contracts' vanna, as the book without the settled ones gives it; a
    strike whose every contract has settled, as every strike of the settled expiry's own book,
    is "-" (the operator's rule: a settled value is a dash). Each strike counts its contracts and
    those settled.
    """
    chain = read_chain(SPY_BOOK.chain)
    settled = [c for c in chain if c.expirationDate == SETTLED_DAY]
    live = [c for c in chain if c.expirationDate != SETTLED_DAY]
    assert settled and live
    on_file = time_et.sessions()
    whole, _ = compute_exposures_by_strike(
        chain, spot=SPY_BOOK.spot, now=AFTER_CLOSE, sessions=on_file
    )
    alone, _ = compute_exposures_by_strike(
        live, spot=SPY_BOOK.spot, now=AFTER_CLOSE, sessions=on_file
    )
    day, _ = compute_exposures_by_strike(
        settled, spot=SPY_BOOK.spot, now=AFTER_CLOSE, sessions=on_file
    )
    near = [k for k in whole if abs(k / SPY_BOOK.spot - 1) < 0.05]
    assert near and all(bucket_metric(whole[k], "net_vanna") is not None for k in near)
    for k, b in whole.items():
        want = bucket_metric(alone[k], "net_vanna") if k in alone else None
        assert bucket_metric(b, "net_vanna") == want, k
    assert all(bucket_metric(b, "net_vanna") is None for b in day.values())
    assert sum(b["settled"] for b in whole.values()) == len(settled)
    assert sum(b["contract_count"] for b in whole.values()) == len(chain)


def test_the_charm_panel_keeps_every_strike_of_a_settled_expiry_as_vanna_does():
    """A list by strike keeps every strike (AGENTS.md rule 5): one not known is "-".

    SPY's 2026-11-12 expiry valued after it settled: no contract has time left, so no strike has a
    charm or a vanna. Both panels list every strike Schwab listed for it, each with no value,
    never "no usable strikes".
    """
    tk = server.ticker_storage_key("SPY")
    chain = read_chain(SPY_BOOK.chain)
    listed = sorted(
        {
            c.strikePrice
            for c in chain
            if c.expirationDate == SETTLED_DAY and c.strikePrice is not None
        }
    )
    at = AFTER_CLOSE.timestamp()
    asked: PanelAsk = {**ALL, "expirationDate": SETTLED_DAY}
    try:
        server._publish_levels(tk, chain, at, chain_spot=(SPY_BOOK.spot, at), now=AFTER_CLOSE)
        panels = {key: _panel(key, tk, at, asked) for key in ("vanna", "charm")}
    finally:
        with level_store._lock:
            level_store._levels.pop(tk, None)
        server._gamma_surface_seq.pop(tk, None)
    assert listed
    for key, panel in panels.items():
        assert panel["available"] is True and panel["reason"] is None, key
        assert [r["strikePrice"] for r in panel["rows"]] == listed, key
        assert all(r["value"] is None for r in panel["rows"]), key


def test_the_panels_say_how_many_settled_contracts_they_leave_out():
    """The Vanna and Charm panels say the settled contracts their sums leave out, in one sentence.

    Nothing left out is silent (AGENTS.md rule 7): every expiry's panel counts the 2026-11-12
    contracts, settled at 18:00 ET; a live expiry's leaves none out and says nothing.
    """
    tk = server.ticker_storage_key("SPY")
    chain = read_chain(SPY_BOOK.chain)
    settled = sum(c.expirationDate == SETTLED_DAY for c in chain)
    at = AFTER_CLOSE.timestamp()
    try:
        server._publish_levels(tk, chain, at, chain_spot=(SPY_BOOK.spot, at), now=AFTER_CLOSE)
        for key in ("vanna", "charm"):
            every = _panel(key, tk, at, ALL)
            next_day = _panel(key, tk, at, {**ALL, "expirationDate": NEXT_DAY})
            assert every["left_out_said"] == (
                f"Leaves out {settled} settled contracts: no time left, so no {key}."
            )
            assert next_day["left_out_said"] is None
    finally:
        with level_store._lock:
            level_store._levels.pop(tk, None)
        server._gamma_surface_seq.pop(tk, None)


def test_after_its_close_a_settled_expiry_is_no_panels_front():
    """The front expiry is the nearest with a contract not settled (front_expiry), on every panel.

    SPY's chain of 2026-11-12 read at 18:00 ET: the 11-12 expiry settled at its close (16:15 ET,
    Schwab's /markets), so the heatmap's front column is 11-13 and the 11-12 column EXPIRED, and
    the chain and the matrix open on 11-13, the matrix's gamma at each strike and its pressure
    read from it; the 11-12 expiry picked is read as picked. At 15:00 ET the same day the 11-12
    expiry is the front. Before, the heatmap's EXPIRED waited for midnight and each panel chose
    its front its own way: the matrix opened on the settled 11-12 expiry, every row "-".
    """
    tk = server.ticker_storage_key("SPY")
    chain = read_chain(SPY_BOOK.chain)
    at = AFTER_CLOSE.timestamp()
    heatmap: PanelAsk = {**ALL, "cols": None}
    try:
        server._publish_levels(tk, chain, at, chain_spot=(SPY_BOOK.spot, at), now=AFTER_CLOSE)
        surface = push_surface.gamma_surface(tk, at, heatmap, requested=True)
        opened = push_chain.chain(tk, at, {"expirationDate": None})
        matrix = push_confluence.confluence_payload(tk, None, AFTER_CLOSE)
        picked = push_confluence.confluence_payload(tk, SETTLED_DAY, AFTER_CLOSE)
    finally:
        with level_store._lock:
            level_store._levels.pop(tk, None)
        server._gamma_surface_seq.pop(tk, None)
    assert "expirations" in surface, surface
    columns = {c["expirationDate"]: c for c in surface["expirations"]}
    assert (columns[SETTLED_DAY]["expired"], columns[SETTLED_DAY]["daysToExpiration_text"]) == (
        True,
        "EXPIRED",
    )
    assert [e for e, c in columns.items() if c["front"]] == [NEXT_DAY]
    assert not columns[NEXT_DAY]["expired"]
    assert opened["expirationDate"] == NEXT_DAY
    assert "rows" in matrix, matrix
    assert matrix["expirationDate"] == NEXT_DAY
    assert any(r["gamma_here_text"] is not None for r in matrix["rows"])
    assert any(r["standing_pressure_text"] is not None for r in matrix["rows"])
    assert picked.get("expirationDate") == SETTLED_DAY, "the operator's pick is read as picked"
    held, product = time_et.sessions(), time_et.option_close_product(tk)
    before = AFTER_CLOSE.replace(hour=15)
    assert front_expiry(chain, before, sessions=held, product=product) == SETTLED_DAY


def test_an_expiry_is_the_front_until_its_last_contract_settles():
    """$SPX's 2026-10-16 expiry lists SPX's AM-settled monthly and SPXW's PM contracts.

    Real contracts (tests/fixtures/real_spx_chain_contracts_2026_09_28.json). The monthly
    settles at the index options' open that day and SPXW at their close (time_et.settles_at,
    Schwab's /markets for 2026-10-16): at 10:00 ET the expiry is still the front, by SPXW's
    contracts; the monthly's alone have settled and leave no front.
    """
    fx = json.loads((Path(__file__).parent / "fixtures" / _SPX).read_text(encoding="utf-8"))
    contracts = read_chain(fx["contracts"])
    held, product = time_et.sessions(), time_et.option_close_product(fx["ticker"])
    at = datetime(2026, 10, 16, 10, 0, tzinfo=time_et.ET)
    monthly = [c for c in contracts if c.settlementType == time_et.SETTLEMENT_AM]
    assert monthly and len(monthly) < len(contracts)
    assert front_expiry(contracts, at, sessions=held, product=product) == expiration_of(
        contracts, "2026-10-16"
    )
    assert front_expiry(monthly, at, sessions=held, product=product) is None


def test_the_panels_say_the_contracts_with_open_interest_they_cannot_price():
    """NFLX's chain captured 2026-10-07: Schwab sent no volatility for eight with open interest.

    Schwab sent -999 for their volatility, so neither their vanna nor their charm can be priced:
    each panel's sums leave them out, and its sentence counts them with their open interest
    (AGENTS.md rule 7), every expiry's and the 2027-12-17 expiry's own, counted on the raw chain.
    No contract of it is settled at its capture, and none was sent without its open interest.
    """
    tk = server.ticker_storage_key("NFLX")
    at = NFLX.now.timestamp()

    def unpriced(expiry: str | None) -> tuple[int, int]:
        rows = [
            c
            for c in NFLX.chain
            if c["openInterest"]
            and c["volatility"] == -999
            and expiry in (None, c["expirationDate"])
        ]
        return len(rows), sum(c["openInterest"] for c in rows)

    dec27 = expiration_of(NFLX.chain, "2027-12-17")
    assert unpriced(None) == (8, 1921) and unpriced(dec27) == (3, 173)
    try:
        server._publish_levels(
            tk, read_chain(NFLX.chain), at, chain_spot=(NFLX.spot, at), now=NFLX.now
        )
        for key in ("vanna", "charm"):
            for expiry in (None, dec27):
                n, oi = unpriced(expiry)
                panel = _panel(key, tk, at, {**ALL, "expirationDate": expiry})
                assert panel["left_out_said"] == (
                    f"Leaves out {n} contracts with open interest whose {key} cannot be priced"
                    f" from what Schwab sent (open interest {oi:,})."
                ), (key, expiry)
    finally:
        with level_store._lock:
            level_store._levels.pop(tk, None)
        server._gamma_surface_seq.pop(tk, None)


def test_every_screen_of_the_books_says_the_contracts_their_gex_and_dex_cannot_price():
    """INDUCED: CRWD's real chain with one contract's gamma and another's delta sent as -999.

    Schwab sends -999 where it has no value (AGENTS.md rule 2), so the GEX sums leave the first
    out and the DEX sums the second: each is counted with its open interest and said beside the
    strikes panel's rows, every expiry's and its own expiry's, in the heatmap's sentence and in
    the matrix's note for that expiry (AGENTS.md rule 7). Open interest leaves none out: a strike
    missing one shows "-". With every Greek sent nothing is said (the browser fixtures).
    """
    chain = [dict(c) for c in CRWD.chain]
    no_gamma = next(c for c in chain if c["openInterest"])
    expiry = no_gamma["expirationDate"]
    no_delta = next(
        c
        for c in chain
        if c["openInterest"] and c is not no_gamma and c["expirationDate"] == expiry
    )
    no_gamma["gamma"], no_delta["delta"] = -999, -999
    gex_said = (
        "Leaves out 1 contract with open interest whose GEX cannot be priced from what Schwab"
        f" sent (open interest {no_gamma['openInterest']:,})."
    )
    dex_said = (
        "Leaves out 1 contract with open interest whose DEX cannot be priced from what Schwab"
        f" sent (open interest {no_delta['openInterest']:,})."
    )
    at = CRWD.now.timestamp()
    server._publish_levels(TK, read_chain(chain), at, chain_spot=(_SPOT, at), now=CRWD.now)
    for asked in (None, expiry):
        panel = push_strikes.strikes(TK, at, {**ALL, "expirationDate": asked})
        assert "today" in panel, panel
        assert panel["left_out_said"] == gex_said, asked
        assert panel["measures"]["dex"]["left_out_said"] == dex_said, asked
        assert panel["measures"]["oi"]["left_out_said"] is None, asked
    heatmap = push_surface.gamma_surface_payload(
        TK, "all", None, 0, None, None, CRWD.now, requested=False
    )
    assert heatmap["available"] is True, heatmap
    assert heatmap["left_out_said"] == f"{gex_said} {dex_said}"
    matrix = push_confluence.confluence_payload(TK, expiry, CRWD.now)
    assert "rows" in matrix, matrix  # the matrix, untouched but for its note
    assert gex_said in matrix["notes"] and dex_said in matrix["notes"]
