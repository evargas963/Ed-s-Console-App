"""One producer for a ticker's levels, per-strike rows and gamma-surface grid.

_publish_levels prices the chain once (overlaid with the streamed values Schwab sent after it, at
the current spot) and publishes all three together, so no second producer can show a different
number (question 2: the screen shows it correctly and promptly; question 3: each value is the one
computation's).

Through the real code: the daemon's status (live_market_plane.record_feed_heartbeat), its pushed
option messages applied by the console (streaming._ingest_pushed), its price row built from the
quote in its plane (live_market_plane), the console's pages (live_ui), the pricing thread, the
chain captures in the console's database. Real data: CRWD's 2026-10-16 chain captured 2026-10-07
10:38:40 ET (tests/real_chains.py), valued at its capture.
STAND-INS (named): each streamed value of a CRWD contract (no CRWD contract was streamed in a
capture), and the daemon's status holding them.
"""

from __future__ import annotations

import json
import threading
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

import app.options.order_flow.state as ofls
import app.options.order_flow.streaming as ofs
import live_market_plane as lmp
import server
import time_et
from calc.math_exposure_core import bucket_metric, merge_exposure_books
from calc.terrain_engine import TerrainSnapshot, compute_terrain
from calc.terrain_read import build_terrain_read
from calibration.complete_chain_capture import CAPTURE_BASIS, StoredCapture
from option_contract import OptionContract, read_chain
from push import strike_bars as push_strike_bars
from push import terrain as push_terrain
from push.asked import PanelAsk
from state import level_store
from stream_spine import verbatim_msg
from tests.capture_store import store_capture
from tests.feed_live_helper import (
    daemon_status,
    legs_listing,
    levels_of,
    pushed,
    repriced,
    surface_of,
)
from tests.page_on_socket import Pages
from tests.real_chains import CRWD
from tests.shared_helpers import decimals
from time_et import ET

_FX = Path(__file__).resolve().parent / "fixtures"
_SPOT = CRWD.spot
_CONTRACTS = [dict(ct) for ct in CRWD.chain]
#: the chain as the console reads it, once (option_contract.read_chain)
_RECORDS = read_chain(_CONTRACTS)
_A = _CONTRACTS[0]["symbol"]
_B = _CONTRACTS[1]["symbol"]
TK = server.ticker_storage_key("CRWD")
#: CRWD's chain was captured 2026-10-07 at 10:38:40 ET: everything is valued there
_AT = CRWD.now
_T = _AT.timestamp()
#: a push at _T as Schwab times it: whole milliseconds
_SENT = round(_T * 1000) / 1000
_MIX = json.loads((_FX / "real_stream_mix_2026_10_05_1400ct.json").read_text(encoding="utf-8"))[
    "messages"
]


@pytest.fixture(autouse=True)
def _clean():
    """Reset to this test's state only.

    No page of its own open, no daemon status, no streamed value, no price row, no levels of TK;
    the test's own socket server, which it opens its pages on.
    """
    served = Pages()
    ofls.clear_all_live_state()
    with level_store._lock:
        level_store._levels.pop(TK, None)
    with server._chains_waiting_lock:
        server._chains_delivered.discard(TK)
    yield served
    served.stop()
    ofls.clear_all_live_state()
    lmp._by_ticker.pop(TK, None)
    with level_store._lock:
        level_store._levels.pop(TK, None)


def _daemon(held=(), *, socket_open=True, price: float | None = _SPOT, at: float = _T) -> None:
    """Set the daemon's status at `at` (the chain's publication time unless given).

    Schwab's socket open, TK held on LEVELONE_EQUITIES and `held` on LEVELONE_OPTIONS; and TK's
    LAST_PRICE in the daemon's plane, traded at the capture's time (None: no price).
    """
    lmp.record_feed_heartbeat(
        daemon_status(
            at,
            schwab_socket_open=socket_open,
            held_symbols={"LEVELONE_EQUITIES": [TK], "LEVELONE_OPTIONS": list(held)},
        )
    )
    if price is None:
        lmp._by_ticker.pop(TK, None)
    else:
        lmp.record_from_level_one_equity(
            TK, {"LAST_PRICE": price, "TRADE_TIME_MILLIS": int(_T * 1000)}, received_ts=_T
        )


def _streamed(sym: str, content: dict, ts: float) -> None:
    """One LEVELONE_OPTIONS message for `sym`, as the daemon pushes it, Schwab's frame time `ts`.

    Every frame Schwab streams carries its time (0 of 881,890 lacked one on 2026-12-03).
    """
    pushed(
        f"optquote.{sym}",
        verbatim_msg(
            key=sym,
            content={"key": sym, **content},
            src="schwab_options_l1",
            ts_recv=ts,
            timestamp=round(ts * 1000),
        ),
    )


def _publish(chain=None, fetched_ts=None, chain_spot=(_SPOT, _T), **kw):
    """TK's chain published at its one spot (CRWD's captured price, at the capture's time)."""
    return server._publish_levels(TK, chain, fetched_ts, chain_spot=chain_spot, now=_AT, **kw)


def _put_chain(fetched_ts=_T) -> TerrainSnapshot:
    """TK's chain as the console holds it after the daemon delivered it, priced."""
    snap = _publish(_RECORDS, fetched_ts)
    assert snap is not None, "the chain priced"
    return snap


def _cached() -> level_store.PublishedLevels:
    """Return TK's levels as published (levels_of): the tests that import this module publish TK."""
    return levels_of(TK)


def _drain():
    """Wait until the pricing thread has priced everything waiting."""
    while True:
        server.chain_pricing.submit(lambda: None).result(timeout=60)
        with server._chains_waiting_lock:
            if not server._chains_waiting:
                return


def _busy():
    """Hold the pricing thread until the returned event is set."""
    gate = threading.Event()
    server.chain_pricing.submit(gate.wait, 10)
    return gate


# ── one computation behind every view ────────────────────────────────────────────────────────


def test_heatmap_per_strike_rows_and_levels_are_one_computation():
    _daemon()
    snap = _put_chain()
    c = levels_of(TK)
    assert c.snap.per_strike is snap.per_strike  # vanna and charm rows are its rows too
    assert c.snap.gamma_flip == snap.gamma_flip and c.snap.call_wall == snap.call_wall
    full, _ = merge_exposure_books(snap.exposure_books.values())
    checked = 0
    for row in surface_of(c)["cells"]:  # every strike's cells sum to the levels' book
        total = bucket_metric(full[row["strikePrice"]], "net_gex_1pct")
        if total is not None:
            valued = [g for g in row["gex"] if g is not None]
            assert sum(valued) == pytest.approx(total, rel=1e-9, abs=1e-6)
            checked += 1
    assert checked


def test_published_levels_equal_compute_terrain_on_the_same_inputs():
    _daemon()
    _put_chain()
    expected = compute_terrain(TK, _RECORDS, _SPOT, now=_AT, sessions=time_et.sessions()).to_dict()
    got = levels_of(TK).served()
    assert expected["gamma_flip"] is not None, "the chain must price (valued at its capture)"
    for k in (
        "gamma_flip",
        "call_wall",
        "put_wall",
        "absolute_gamma_strike",
        "max_pain",
        "hvp",
        "lvp",
        "contracts_used",
    ):
        assert got[k] == expected[k], k


def test_the_terrain_endpoint_serves_a_published_ticker_as_json_without_internal_fields():
    """2026-09-26: the payload carried the snapshot object and the route served the whole entry.

    HTTP 500 for every published ticker, and the kept chain on every poll. The terrain panel's
    body is plain JSON as it is (the socket's frame), with no internal field.
    """
    _daemon()
    snap = _put_chain()
    body = push_terrain.terrain(TK, _T)
    assert json.loads(json.dumps(body)) == body
    assert snap.gamma_flip is not None
    assert body["call_wall"] == snap.call_wall and body["gamma_flip"] == snap.gamma_flip
    assert not [k for k in body if k.startswith("_")]


def test_the_terrain_panel_serves_the_put_call_ratios_of_the_expiry_asked_and_only_it():
    """CRWD's real chain: the ratios of the expiry a reader asks, every expiry's with none.

    An expiry the chain lists no ratio for has none, never another expiry's; an ask that names no
    expiry, or names one in no form, is answered with why (push.strike_rows.expiry_chosen).
    """
    _daemon()
    snap = _put_chain()
    assert snap is not None, "CRWD's chain prices"
    first = sorted(snap.pcr_by_expiry)[0]
    every = push_terrain.terrain(TK, _T)
    one = push_terrain.terrain(TK, _T, first)
    every_pcr, one_pcr = snap.pcr_all, snap.pcr_by_expiry[first]
    one_volume_pcr = snap.pcr_volume_by_expiry[first]
    assert every_pcr is not None and one_pcr is not None and one_volume_pcr is not None
    assert (every["expirationDate"], every["pcr_text"]) == (None, decimals(every_pcr, 2))
    assert (one["expirationDate"], one["pcr_text"]) == (first, decimals(one_pcr, 2))
    assert one["pcr_volume_text"] == decimals(one_volume_pcr, 2)
    # INDUCED: an expirationDate the chain does not list, in the form Schwab sends one
    unlisted = push_terrain.terrain(TK, _T, "2099-01-16T21:00:00.000+00:00")
    assert (unlisted["pcr_text"], unlisted["pcr_volume_text"]) == (None, None)
    # the panel as the page asks it: that answer, or why the ask names no expiry
    assert push_terrain.terrain_asked(TK, _T, {"expirationDate": first}) == one
    assert push_terrain.terrain_asked(TK, _T, {}) == {
        "ticker": TK,
        "available": False,
        "reason": "the request names no expirationDate",
    }
    assert push_terrain.terrain_asked(TK, _T, {"expirationDate": 20261113}) == {
        "ticker": TK,
        "available": False,
        "reason": "expirationDate 20261113 is not an expirationDate or null",
    }


# ── a streamed contract's Greeks are the stream's as one set; its volume is the stream's ────────

#: one LEVELONE_OPTIONS message carrying all six of a contract's Greeks and its volume
#: (STAND-IN values: no CRWD contract was streamed in a capture)
_PUSHED_SET = {
    "GAMMA": 0.9,
    "DELTA": 0.5,
    "THETA": -0.1,
    "VEGA": 0.2,
    "RHO": 0.01,
    "VOLATILITY": 55.0,
    "TOTAL_VOLUME": 0,
}


def _as_pushed(record):
    """`record` with _PUSHED_SET's values, as the levels take them."""
    return replace(
        record,
        GAMMA=0.9,
        DELTA=0.5,
        THETA=-0.1,
        VEGA=0.2,
        RHO=0.01,
        VOLATILITY=55.0,
        TOTAL_VOLUME=0,
    )


def _price_job(
    job: tuple[str, list[OptionContract] | None, float | None, tuple[float | None, float | None]],
) -> tuple[level_store.PublishedLevels, TerrainSnapshot]:
    """Price `job` (a ticker's entry in server._chains_waiting) at its own instant.

    As _price_waiting_chain passes it. Return the levels published and the terrain of the chain
    with _PUSHED_SET's values.
    """
    what, contracts, fetched_ts, spot = job
    server._price_chain(TK, what, contracts, fetched_ts, spot, _AT)
    return levels_of(TK), compute_terrain(
        TK, [_as_pushed(_RECORDS[0]), *_RECORDS[1:]], _SPOT, now=_AT, sessions=time_et.sessions()
    )


def test_a_pushed_greek_set_prices_the_levels_and_their_time_is_the_push():
    """Schwab pushed every Greek of a streamed contract after the chain.

    The levels are priced with the pushed values (the pushed field is its one producer), not the
    chain's, and the levels' time is the push's; the chain's time stays the chain's.
    """
    _daemon(held=[_A])
    _put_chain(fetched_ts=_T - 30.0)
    _streamed(_A, _PUSHED_SET, _T)
    _publish()
    c = levels_of(TK)
    pushed = compute_terrain(
        TK, [_as_pushed(_RECORDS[0]), *_RECORDS[1:]], _SPOT, now=_AT, sessions=time_et.sessions()
    )
    assert c.snap.per_strike == pushed.per_strike
    assert (
        c.snap.per_strike
        != compute_terrain(TK, _RECORDS, _SPOT, now=_AT, sessions=time_et.sessions()).per_strike
    )
    assert (c.levels_ts_utc, c.computed_ts_utc) == (_SENT, _T - 30.0)


def test_a_push_reprices_the_ticker_a_page_shows_through_the_feed(_clean):
    """Schwab -> the levels of the ticker a page shows.

    A LEVELONE_OPTIONS message the
    daemon pushed reaches the console's feed (streaming._ingest_pushed), whose tick queues the
    ticker's reprice, and the levels the pricing thread publishes carry the pushed Greeks, with
    the push's time as theirs.
    """
    _daemon(held=[_A])
    _put_chain(fetched_ts=_T - 30.0)
    _clean.open(TK)
    gate = _busy()
    ofs.FEED.on_tick = server._on_stream_tick  # as start_order_flow_stream sets it
    try:
        _streamed(_A, _PUSHED_SET, _T)
        with server._chains_waiting_lock:
            job = server._chains_waiting.pop(TK)
    finally:
        ofs.FEED.on_tick = None
        gate.set()
    c, pushed = _price_job(job)
    assert job[0] == server.REPRICE
    assert c.snap.per_strike == pushed.per_strike
    assert c.levels_ts_utc == _SENT


def _per_strike_streamed(gammas: dict[str, float]):
    """Return the per-strike levels with each contract of `gammas` taking that streamed gamma.

    Worked apart from the overlay: each named contract's record with the stream's gamma and the
    stream's volume of 0, every other contract the chain's.
    """
    records = [
        replace(r, GAMMA=gammas[r.symbol], TOTAL_VOLUME=0) if r.symbol in gammas else r
        for r in _RECORDS
    ]
    return compute_terrain(TK, records, _SPOT, now=_AT, sessions=time_et.sessions()).per_strike


def test_a_streamed_gamma_alone_replaces_the_chains():
    """A streamed contract takes each Greek the stream sends a value for, on its own.

    A gamma alone (the stream has not sent the other five) is the stream's, and the others stay
    the chain's, which the sweep asked /quotes for (operator 2026-11-29: "we don't limit because
    of another issue"); the contract's volume is the stream's.
    """
    _daemon(held=[_A])
    _streamed(_A, {"GAMMA": 0.9, "TOTAL_VOLUME": 0}, _T)
    _put_chain(fetched_ts=_T - 5.0)
    c = levels_of(TK)
    assert repriced(c) == [_A]
    assert c.snap.per_strike == _per_strike_streamed({_A: 0.9})
    assert (
        c.snap.per_strike
        != compute_terrain(TK, _RECORDS, _SPOT, now=_AT, sessions=time_et.sessions()).per_strike
    )


def test_a_new_chain_does_not_turn_a_live_contracts_leg_stale():
    """ONE-05 (measured live 2026-09-28, MU 15:46 ET): chain downloads flipped heatmap legs.

    Each chain download made all 200 heatmap legs flip between live and stale while the feed
    stayed live. A leg's state is the feed's
    (live while the daemon holds the contract); its volume is the stream's, whichever arrived
    last.
    """
    # a fresh chain
    chain = read_chain([dict(_CONTRACTS[0], quoteTimeInLong=int(_T * 1000))] + _CONTRACTS[1:])
    _daemon(held=[_A])
    _streamed(_A, {"GAMMA": 0.9, "TOTAL_VOLUME": 0}, _T - 60.0)  # a minute ago
    _publish(chain, _T)
    surface = surface_of(levels_of(TK))
    assert repriced(levels_of(TK)) == [_A]  # the stream's volume, the chain newer
    legs = legs_listing(surface, _A)
    assert legs and all(leg["state"] == "live" for leg in legs)


def test_a_streamed_gamma_alone_applies_before_and_after_the_chain():
    """A streamed gamma alone, newer or older than the chain, is the contract's gamma."""
    _daemon(held=[_A])
    _streamed(_A, {"GAMMA": 0.9, "TOTAL_VOLUME": 0}, _T - 60.0)
    priced = _per_strike_streamed({_A: 0.9})
    _put_chain(fetched_ts=_T - 120.0)
    assert levels_of(TK).snap.per_strike == priced
    _put_chain(fetched_ts=_T - 30.0)
    assert levels_of(TK).snap.per_strike == priced


def test_a_streamed_gamma_alone_on_two_contracts_replaces_each():
    _daemon(held=[_A, _B])
    _streamed(_A, {"GAMMA": 0.9, "TOTAL_VOLUME": 0}, _T)
    _streamed(_B, {"GAMMA": 0.8, "TOTAL_VOLUME": 0}, _T)
    _put_chain(fetched_ts=_T - 5.0)
    assert levels_of(TK).snap.per_strike == _per_strike_streamed({_A: 0.9, _B: 0.8})


def test_repeated_reprices_start_from_the_raw_chain_never_a_prior_overlay():
    _daemon(held=[_A])
    _streamed(_A, {"GAMMA": 0.9}, _T)
    _put_chain(fetched_ts=_T - 5.0)
    _daemon(held=[])  # the daemon no longer streams A
    _publish()
    c = levels_of(TK)
    assert c.sent_chain is _RECORDS and _RECORDS[0].GAMMA != 0.9
    assert repriced(c) == []
    assert (
        c.snap.per_strike
        == compute_terrain(TK, _RECORDS, _SPOT, now=_AT, sessions=time_et.sessions()).per_strike
    )


def test_a_volume_only_tick_reaches_the_per_strike_volume_column():
    _daemon(held=[_A])
    _streamed(_A, {"TOTAL_VOLUME": 999999}, _T)
    _put_chain(fetched_ts=_T - 5.0)
    strike = round(_CONTRACTS[0]["strikePrice"], 2)
    row = next(r for r in levels_of(TK).snap.per_strike["gex"] if r[0] == strike)
    volume = row[2]
    assert volume is not None and volume >= 999999


def test_a_streamed_contracts_volume_is_the_streams_and_its_open_interest_the_chains():
    """One producer per field, whichever arrived last.

    A streamed contract's volume is the
    stream's even when the chain came after it, and its open interest is the chain's even when
    the stream sent one after the chain (the stream does not send it for every contract).
    """
    _daemon(held=[_A])
    _streamed(_A, {"TOTAL_VOLUME": 777}, _T - 60.0)
    _put_chain(fetched_ts=_T - 30.0)
    _streamed(_A, {"OPEN_INTEREST": 99999}, _T)
    _publish()
    a = replace(_RECORDS[0], TOTAL_VOLUME=777)
    assert levels_of(TK).snap.per_strike == (
        compute_terrain(
            TK, [a, *_RECORDS[1:]], _SPOT, now=_AT, sessions=time_et.sessions()
        ).per_strike
    )


def test_a_foreign_tickers_contract_never_overlays_this_chain():
    foreign = "SPY   260911C00583000"
    _daemon(held=[foreign])
    _streamed(foreign, {"GAMMA": 0.99}, _T)
    _put_chain(fetched_ts=_T - 5.0)
    assert lmp.held_option_symbols(levels_of(TK).contracts_by_symbol, _T) == []
    assert repriced(levels_of(TK)) == []


# ── spot ─────────────────────────────────────────────────────────────────────────────────────


def test_a_reprice_is_at_the_live_price_and_a_new_chain_at_its_own_spot():
    """The live price is the key.

    Operator 2026-11-06, replacing 2026-10-23's one spot per chain: a reprice of the kept chain
    on a tick is at the live price Schwab sent (resolve_spot), with its trade time; the next
    chain is priced at its own spot, Schwab's LAST_PRICE when it was complete.
    """
    _daemon()
    _put_chain()
    before = surface_of(levels_of(TK))
    _daemon(price=_SPOT * 1.02)  # the live price moves
    _publish()
    moved = levels_of(TK)
    assert (moved.snap.computed_spot, moved.priced_at[1], moved.priced_at[2]) == (
        _SPOT * 1.02,
        server.SPOT_SOURCE_PLANE,
        int(_T * 1000) / 1000,  # Schwab's TRADE_TIME_MILLIS
    )
    assert "spot" not in surface_of(moved)  # the price it is computed at is the levels' own
    assert surface_of(moved)["cells"] != before["cells"]  # GEX scales with spot
    _publish(
        _RECORDS, _T + 60.0, chain_spot=(_SPOT * 1.01, _T + 55.0)
    )  # the next chain, at its spot
    after = levels_of(TK)
    assert after.snap.computed_spot == _SPOT * 1.01
    assert after.priced_at[2] == _T + 55.0
    assert (
        surface_of(after)["surface_seq"] == before["surface_seq"] + 2
    )  # the reprice, then the chain


# ── what is kept, and for whom ───────────────────────────────────────────────────────────────


def test_every_ticker_keeps_its_chain_and_heatmap_so_a_switch_shows_at_once():
    """2026-10-01, operator: "when i switch tickers the heatmap doesnt render right away".

    Every
    ticker's publication keeps its chain and its heatmap, viewed or not.
    """
    _daemon()
    _put_chain()  # published while not viewed
    c = levels_of(TK)
    assert c.sent_chain and surface_of(c)["cells"]
    assert _publish() is not None  # repriced from its kept chain


def test_a_stored_capture_and_a_live_chain_publish_the_same_fields():
    """2026-09-28 audit: a stored-capture publication and a live-chain one served different fields.

    A publication from a stored capture (startup, a closed market) and one from a live chain
    served different fields and two labels for the same full chain.
    """
    _daemon()
    _put_chain()
    live = levels_of(TK).served()
    _publish(
        captures=[
            StoredCapture(
                capture_contracts=_RECORDS,
                chain_began_ts=_T,
                chain_spot=_SPOT,
                chain_spot_ts=None,
                et_date="2026-10-07",
                completeness_basis=server.CAPTURE_BASIS,
            )
        ]
    )
    stored = levels_of(TK).served()
    assert {k for k in live if not k.startswith("_")} == {
        k for k in stored if not k.startswith("_")
    }
    assert live["chain_basis"] == stored["chain_basis"] == server.CAPTURE_BASIS


def test_vanna_and_charm_by_strike_read_the_published_snapshot():
    """Valued in the chain's own session (2026-10-07 12:00 ET).

    Its 2026-10-16 expiry still has time value, which charm needs.
    """
    valued = datetime(2026, 10, 7, 12, 0, tzinfo=ET)
    _daemon(at=valued.timestamp())  # live when the chain is published and the routes read it
    snap = server._publish_levels(TK, _RECORDS, _T, chain_spot=(_SPOT, _T), now=valued)
    assert snap is not None and snap.computed_spot is not None, "the chain priced at its spot"
    spot = snap.computed_spot
    every: PanelAsk = {"scope": "all", "centre": None, "shift": 0, "expirationDate": None}
    charm = push_strike_bars.strike_bars("charm", TK, valued.timestamp(), every)
    assert "rows" in charm, charm
    own = [r["strikePrice"] for r in charm["rows"]]
    at_price = [r["strikePrice"] for r in charm["rows"] if r["marks"]]
    assert charm["available"] and at_price == [min(own, key=lambda k: abs(k - spot))]
    assert len(charm["rows"]) == sum(
        1 for b in snap.charm_by_strike.values() if b.get("net_charm") is not None
    )
    vanna = push_strike_bars.strike_bars("vanna", TK, valued.timestamp(), every)
    assert "rows" in vanna and vanna["available"] and vanna["rows"], vanna


def test_a_reprice_on_a_kept_chain_keeps_the_chains_time():
    """Levels are as of the chain they come from.

    Repricing a kept chain on a tick must not make
    them newer, or a chain that stops arriving would never show as stale.
    """
    _daemon()
    _put_chain(fetched_ts=_T - 600.0)
    _publish()
    assert levels_of(TK).computed_ts_utc == _T - 600.0


def test_the_route_serves_the_publication_and_a_chain_without_a_spot_publishes_no_levels():
    """The terrain panel sends the levels exactly as the producer published them.

    None recomputed per request, and `spot` the live price. Every relation of the price to the
    levels is at the live price: with none, each is unknown, never the publication's. A chain
    the daemon delivered with no spot has no levels, with its reason.
    """
    _daemon()
    _put_chain()
    published = levels_of(TK).served()
    _daemon(price=None)  # the price is no longer live
    out = push_terrain.terrain(TK, _T)
    for k in ("regime", "net_gex_at_spot", "call_wall", "headline"):
        assert out[k] == published[k], k
    for k in ("call_wall_state", "call_wall_lean", "flip_relation", "pin_candidate"):
        assert out[k] is None, k
    # the price the levels were computed at stays with the publication; no panel carries it
    assert levels_of(TK).snap.computed_spot is not None and levels_of(TK).priced_at[2] == _T
    assert levels_of(TK).priced_at[1] == server.SPOT_SOURCE_PLANE
    assert not {"spot", "spot_source", "spot_as_of_ts_utc"} & (published.keys() | out.keys())
    assert "spot_state" not in out
    _publish(_RECORDS, _T, chain_spot=(None, None))  # the next chain: no spot
    out = push_terrain.terrain(TK, _T)
    assert (
        out["regime"] == "UNAVAILABLE"
        and out["call_wall"] is None
        and out["error"] == "no spot price"
    )
    # no regime is said in the screen's words too, served beside it: the page picks none
    assert out["regime_text"] == "unavailable"
    assert not [k for k in out if k.startswith("priced_at_spot")]


def test_an_unknown_gamma_at_spot_never_reads_as_short_gamma():
    """Measured 2026-09-26: with gamma at spot unknown, the regime read UNAVAILABLE.

    Meanwhile the headline said "Short gamma -- trend regime. Follow breaks" -- advice from nothing.
    """
    r = build_terrain_read(spot=100.0, gamma_at_spot=None)
    assert r.regime == "UNAVAILABLE" and "gamma" not in r.headline.lower().split("—")[0]
    assert "Short gamma" not in r.headline and "Long gamma" not in r.headline


# ── the ticks and chains that reach the one pricing thread ───────────────────────────────────


def test_a_ticker_on_screen_reprices_on_its_ticks_its_options_included_and_a_burst_is_one_reprice(
    _clean,
):
    """A streamed tick on a viewed ticker queues one reprice of its kept chain.

    The tick is an equity quote or one of its options. Every tick that arrives while it waits is
    in that one reprice, which the pricing job runs at its own instant.
    """
    _daemon()
    _put_chain()
    _clean.open(TK)
    gate = _busy()
    try:
        server._on_stream_tick(_A)  # an option of TK
        for _ in range(10):
            server._on_stream_tick(TK)
        with server._chains_waiting_lock:
            waiting = dict(server._chains_waiting)
    finally:
        gate.set()
        _drain()
    assert waiting == {TK: (server.REPRICE, None, None, (None, None))}


def test_a_push_on_a_ticker_no_page_shows_is_priced_with_its_next_chain():
    """No page shows the ticker: a pushed tick queues no reprice, and its next chain carries it.

    The LEVELONE_OPTIONS message reaches the console's feed and is held. The chain the daemon
    delivers next is priced with the pushed Greeks, and the push's time is the levels'.
    """
    _daemon(held=[_A])
    _put_chain(fetched_ts=_T - 30.0)
    gate = _busy()
    ofs.FEED.on_tick = server._on_stream_tick  # as start_order_flow_stream sets it
    try:
        _streamed(_A, _PUSHED_SET, _T)
        with server._chains_waiting_lock:
            after_push = dict(server._chains_waiting)
        server._on_chain(TK, _RECORDS, _T - 1.0, None, (_SPOT, _T), False)
        with server._chains_waiting_lock:
            job = server._chains_waiting.pop(TK)
    finally:
        ofs.FEED.on_tick = None
        gate.set()
    c, pushed = _price_job(job)
    assert TK not in after_push
    assert job[0] == server.DELIVERED
    assert c.snap.per_strike == pushed.per_strike
    assert (c.levels_ts_utc, c.computed_ts_utc) == (_SENT, _T - 1.0)


def test_chains_waiting_to_be_priced_keep_only_the_newest_of_each_ticker():
    """2026-10-01 audit: the pricing queue had no bound.

    A sweep faster than pricing grew it without end. One chain per ticker waits; a newer one
    replaces it.
    """
    gate = _busy()
    try:
        for i in range(3):
            server._on_chain(TK, _RECORDS, _T + i, None, (_SPOT, _T), False)
        with server._chains_waiting_lock:
            waiting = server._chains_waiting[TK]
    finally:
        gate.set()
        _drain()
    assert waiting[0] == server.DELIVERED and waiting[2] == _T + 2
    assert levels_of(TK).computed_ts_utc == _T + 2


# ── the stored captures: the last session's levels stand, saved and labeled ─────────────────────


def _store(tk: str, ts: float, spot: float = _SPOT) -> None:
    """TK's chain as a full capture of `tk` in the console's database, one row per expiry."""
    by_expiry: dict = {}
    for ct in _CONTRACTS:
        by_expiry.setdefault(ct["expirationDate"][:10], []).append(ct)
    for expiry, cts in by_expiry.items():
        store_capture(
            server.get_db().db_path,
            ticker=tk,
            expiry=expiry,
            contracts=cts,
            spot=spot,
            chain_spot=spot,
            completeness_basis=CAPTURE_BASIS,
            ts_utc=ts,
        )


def _forget(*tickers):
    with level_store._lock:
        for tk in tickers:
            level_store._levels.pop(tk, None)


def test_startup_prices_the_newest_capture_with_its_own_price_and_time():
    """DATA_FLOW decision 7: after a restart, a weekend or the close, stored captures are priced.

    Each watchlist ticker's newest full chain capture is priced once at that capture's chain
    spot (Schwab's LAST_PRICE stored with it), valued and dated at the capture's time. A row
    that is not a full chain is never loaded.
    """
    tk = "ZZCAPSTART"
    _store(tk, _T)
    store_capture(
        server.get_db().db_path,
        ticker=tk,
        expiry=_CONTRACTS[0]["expirationDate"][:10],
        contracts=_CONTRACTS[:2],
        spot=1.0,
        completeness_basis="strike_range=ALL",
        ts_utc=_T + 60,
    )
    try:
        assert server._load_stored_levels([tk]) == 1
        _drain()
        published = level_store.published_levels(tk)
        assert published is not None, tk
        loaded = published.served()
    finally:
        _forget(tk)
    assert loaded["computed_ts_utc"] == _T
    # priced at the capture's own price, which stays with the publication (no panel carries it)
    assert (
        published.snap.computed_spot == _SPOT and published.priced_at[1] == server.SPOT_SOURCE_PLANE
    )
    expected = compute_terrain(tk, _RECORDS, _SPOT, now=_AT, sessions=time_et.sessions())
    assert expected.gamma_flip is not None, "the capture must price (valued at its own time)"
    for k in ("gamma_flip", "call_wall", "put_wall", "max_pain"):
        assert loaded[k] == getattr(expected, k), k


@pytest.mark.parametrize("delivered_first", [True, False])
def test_a_stored_capture_never_replaces_a_delivered_chain(delivered_first):
    """The startup load queues a ticker's stored capture only when no chain was delivered for it.

    Only when the daemon has delivered no chain for it: delivered first, the capture is not
    queued; queued first and still waiting, the delivered chain replaces it. Either way the
    delivered chain is what is held.
    """
    tk = f"ZZCAPDELIV{int(delivered_first)}"
    _store(tk, _T - 86400)
    gate = _busy()
    try:
        if delivered_first:
            server._on_chain(tk, _RECORDS, _T, None, (_SPOT, _T), False)
            queued = server._load_stored_levels([tk])
        else:
            queued = server._load_stored_levels([tk])
            server._on_chain(
                tk, _RECORDS, _T, None, (_SPOT, _T), False
            )  # arrives while the capture waits
    finally:
        gate.set()
        _drain()
    try:
        held = level_store.published_levels(tk)
    finally:
        _forget(tk)
        with server._chains_waiting_lock:
            server._chains_delivered.discard(tk)
    assert queued == (0 if delivered_first else 1)
    assert held is not None and held.computed_ts_utc == _T


def test_a_delivered_chain_is_priced_before_the_stored_ones_waiting():
    """The startup load queues every watchlist ticker's stored captures at once.

    A chain the daemon delivers meanwhile is priced ahead of them, not behind the load.
    """
    stored = ("ZZCAPWAITA", "ZZCAPWAITB")
    for tk in stored:
        _store(tk, _T)
    _forget(TK, *stored)
    gate = _busy()
    try:
        assert server._load_stored_levels(list(stored)) == 2
        server._on_chain(TK, _RECORDS, _T, None, (_SPOT, _T), False)
    finally:
        gate.set()
        _drain()
    try:
        order = [tk for tk, _ in level_store.every_published() if tk in (TK, *stored)]
    finally:
        _forget(*stored)
    assert order == [TK, *stored]


# ── the feed calls the one callback for exactly the ticks that move the math ────────────────


def _real_option(with_greek: bool) -> dict:
    """Return a real LEVELONE_OPTIONS message (2026-10-05 14:00 CT).

    It carries a value the levels use (a streamed contract's volume or its Greeks; its open
    interest is the chain's), or none of them.
    """
    used = {"TOTAL_VOLUME", "GAMMA", "DELTA", "THETA", "VEGA", "RHO", "VOLATILITY"}
    return next(
        m
        for m in _MIX
        if m["service"] == "LEVELONE_OPTIONS"
        and bool(used & set(m["content"])) is with_greek
        and "BID_PRICE" in m["content"]
    )


@pytest.mark.parametrize("with_greek", [True, False])
def test_an_option_quote_reaches_the_callback_only_when_it_moves_the_math(with_greek):
    m = _real_option(with_greek)
    hits: list = []
    ofs.FEED.on_tick = hits.append  # the console's callback, as start_order_flow_stream sets
    try:
        pushed(
            f"optquote.{m['content']['key']}",
            verbatim_msg(
                key=m["content"]["key"],
                content=m["content"],
                src="schwab_options_l1",
                ts_recv=m["ts_recv"],
            ),
        )
    finally:
        ofs.FEED.on_tick = None
    assert hits == ([m["content"]["key"]] if with_greek else [])


def test_a_delivered_chain_is_priced_at_the_pricing_jobs_own_instant():
    """The pricing job's instant is the one the levels carry: the producer reads no clock.

    CRWD's real chain delivered with its spot and priced by the job (server._price_chain) at the
    capture's own time: the heatmap's revision counts on from that instant in milliseconds (the
    ticker's first, server._next_gamma_surface_seq), never from the wall clock read deep inside
    the producer.
    """
    server._gamma_surface_seq.pop(TK, None)
    server._price_chain(TK, server.DELIVERED, _RECORDS, _T, (_SPOT, _T), _AT)
    surface = surface_of(levels_of(TK))
    assert surface["surface_seq"] == int(_T * 1000) + 1
