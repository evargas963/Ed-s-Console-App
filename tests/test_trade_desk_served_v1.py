"""The Trade Desk computes nothing (P1-3, PR B): every value it shows is served.

Real data only: Schwab's SPY 1-minute bars (2026-09-24/25), SPY level crosses (2026-09-09..25), a
TSLA NASDAQ book and the SPY 0DTE and CRWD chains (tests/fixtures). Expected values are worked
out here from the fixtures themselves.
"""

import json
from dataclasses import fields
from datetime import datetime
from pathlib import Path

import pytest

import app.options.order_flow.state as ofls
import live_market_plane as lmp
import live_price_rows
import server
import time_et
from app.options.order_flow import streaming as ofs
from calc.liquidity_value_engine import LEVEL_NAMES, PHASE2A_LEVEL_IDS
from calc.order_flow import (
    FlowInput,
    book_readout,
    compute_book_microstructure,
    tilt_of,
)
from calc.terrain_engine import (
    SAME_DAY_LEVELS,
    WALL_BREACHED,
    WALL_CONTAINS,
    RelationFields,
    TerrainFields,
    compute_terrain,
    price_relations,
)
from calc.terrain_read import level_side
from db import LevelCrossEvent
from option_contract import read_chain
from push import confluence as push_confluence
from push import desk as push_desk
from push import levels as push_levels
from push import liquidity as push_liquidity
from state import bar_store, cross_store, level_store, price_level_store
from tests.feed_live_helper import (
    daemon_bars,
    daemon_status,
    hold_schwab_daily,
    keep_candles,
    levels_of,
    newest_bars,
    price_history,
    publish_capture,
    recorder,
    stored_crosses,
)
from tests.real_chains import (
    SPY_0DTE,
    SPY_AFTER_HOURS_PRINT,
    SPY_CLOSE,
    SPY_PRINT_A_STRIKE_AWAY,
    SPY_PRINT_ON_A_STRIKE,
    book_ranks,
)
from tests.shared_helpers import decimals, signed
from time_et import ET

_FX = Path(__file__).resolve().parent / "fixtures"


def _load(name):
    return json.loads((_FX / name).read_text(encoding="utf-8"))


def test_the_book_side_is_served_from_the_real_book():
    fx = _load("real_equity_book.json")
    nat = fx["book"]["content"]
    bid5 = sum(r["TOTAL_VOLUME"] for r in nat["BIDS"][:5])
    ask5 = sum(r["TOTAL_VOLUME"] for r in nat["ASKS"][:5])
    book = ofls.read_book(nat, "NYSE_BOOK")  # the one reader, as the console's intake reads it
    m = compute_book_microstructure(FlowInput(newest_book=book), now_ts=fx["book"]["ts_recv"])
    assert (m["depth"]["5"]["bid_total"], m["depth"]["5"]["ask_total"]) == (bid5, ask5)
    # the book's lean, a word, is the Liquidity readout's (the one producer): this book's top five
    # (440 bid, 1,840 ask: -61.4%) is OFFER_HEAVY
    readout = book_readout({"NYSE_BOOK": book, "NASDAQ_BOOK": None})["NYSE_BOOK"]
    assert readout.views["5"].pct == pytest.approx((bid5 - ask5) / (bid5 + ask5) * 100)
    assert tilt_of(readout.views["5"].pct) == "OFFER_HEAVY"


def _desk_events(tk, crosses, now, tf, limit=12000):
    """Build the desk's queue at `now` on real crosses, its chart asking `limit` minutes of bars.

    Written by the console's own writer under `tk` (a stand-in ticker no other test holds, so it
    has no live price either), loaded as the console's start loads them. Returns the queue and
    the rows as stored (their cross ids).
    """
    stored = stored_crosses(
        recorder(server.get_db().db_path),
        [
            LevelCrossEvent(
                **{**{f.name: r[f.name] for f in fields(LevelCrossEvent)}, "ticker": tk}
            )
            for r in crosses
        ],
    )
    ofs.bind_daemon(None)
    cross_store._crosses.pop(tk, None)
    cross_store.load([tk])
    try:
        return push_desk.desk_events_payload(tk, tf, now, limit), stored
    finally:
        cross_store._crosses.pop(tk, None)


def _crosses(body: push_desk.DeskQueue) -> list[push_desk.CrossItem]:
    """Return the queue's level crosses (its LEVELS items), each said to be a cross item."""
    crosses: list[push_desk.CrossItem] = []
    for it in body["items"]:
        if it["dom"] == "LEVELS":
            assert "level_value" in it, it  # a cross carries its level's price
            crosses.append(it)
    return crosses


@pytest.mark.parametrize(
    "tk,crosses,now",
    [
        (
            "ZZDESKSPY",
            "real_spy_level_crosses.json",
            datetime(2026, 9, 25, 18, 0, tzinfo=time_et.ET),
        ),
        (
            "ZZDESKSPX",
            "real_spx_level_crosses_2026_09_25_28.json",
            datetime(2026, 9, 28, 12, 0, tzinfo=time_et.ET),
        ),
    ],
)
def test_each_cross_is_served_as_recorded_and_the_chart_draws_the_newest_at_each_level(
    tk, crosses, now
):
    """Each level cross is the queue's entry as recorded; the chart draws the newest per level.

    Its level's price, direction and time -- and the chart's few are the newest cross at each
    level, for the newest DESK_MARKERS levels; a marker and its queue entry are one served item
    (real SPY and $SPX crosses, each under a stand-in ticker).
    """
    body, rows = _desk_events(tk, _load(crosses)["rows"], now, "D")
    items = _crosses(body)
    assert items
    by_key = {f"x{r.cross_id}": r for r in rows}
    for it in items:
        r = by_key[it["item_key"]]
        assert (it["level_value"], it["dir"], it["ts"]) == (r.level_value, r.direction, r.ts_utc)
    newest_at = {}
    for it in sorted(items, key=lambda it: it["ts"]):
        newest_at[it["level_value"]] = it
    want = {
        it["item_key"]
        for it in sorted(newest_at.values(), key=lambda it: it["ts"])[-push_desk.DESK_MARKERS :]
    }
    assert {it["item_key"] for it in items if it["marker"]} == want


def test_a_marker_before_the_charts_first_bar_is_counted_and_worded():
    """Register P-14: the chart left out a marker with no bar to stand on, uncounted.

    Real SPY level crosses (2026-09-09..25) in the 60-minute desk's two-day window; Schwab's SPY
    1-minute bars of 2026-09-24/25 held as the bar writer holds them, the chart's span the newest
    of them, Friday's: a marker of Thursday's has no bar, and the desk panel counts and words
    those. Stand-in: ticker ZZDESKOFF carries them.
    """
    tk = "ZZDESKOFF"
    minutes = _load("real_spy_1m_bars_2026_09_24_25.json")["bars"]
    friday = [
        b for b in minutes if time_et.et_date(b["timestamp"] / 1000).isoformat() == "2026-09-25"
    ]
    keep_candles(tk, minutes)
    try:
        body, _rows = _desk_events(
            tk,
            _load("real_spy_level_crosses.json")["rows"],
            datetime(2026, 9, 25, 18, 0, tzinfo=time_et.ET),
            "60",
            len(friday),
        )
    finally:
        bar_store._bars.pop(tk, None)
    # the 60-minute chart's first bar: the hour of the clock Friday's first minute (09:30 ET) is in
    first = friday[0]["timestamp"] / 1000 // 3600 * 3600
    marked = [it for it in _crosses(body) if it["marker"]]
    off = [it for it in marked if it["ts"] < first]
    assert 0 < len(off) < len(marked)
    assert body["markers_off_chart"] == len(off)
    assert body["markers_off_chart_text"] == (
        f"{len(off)} of {len(marked)} chart markers not drawn: their crosses are before the "
        "chart's first bar, Fri 09/25 08:00 AM CT"
    )


#: Wednesday 2026-10-07 after the close: the desk's "this session" window opens at 09:30 ET, the
#: regular open Schwab's /markets sent for that day (tests/conftest.py)
_WED_EVENING = datetime(2026, 10, 7, 18, 0, tzinfo=time_et.ET)


def test_a_session_window_with_no_session_schwab_sent_fails_in_words():
    """The 30-minute chart's window is this session, from Schwab's /markets answers.

    The answers held begin 2026-09-30 (tests/conftest.py): asked on 2026-09-25, no regular
    session held began by then, so the window has no start and the panel fails in words, never
    with a start of ours.
    """
    now = datetime(2026, 9, 25, 18, 0, tzinfo=time_et.ET)
    with pytest.raises(ValueError, match="no regular session that began by") as refused:
        push_desk.desk_events_payload("ZZDESKX", "30", now, None)
    assert str(refused.value) == (
        "Schwab's /markets has sent no regular session that began by 2026-09-25T18:00:00-04:00"
    )


def test_the_desk_event_feed_numbers_orders_and_counts_the_real_crosses():
    """SPY's level crosses of 2026-10-06 and 10-07 as the console recorded them.

    From tests/fixtures/real_spy_level_crosses_2026_10_06_07.json, written by the console's own
    writer and loaded as its start loads them. Stand-in: ticker ZZDESKX carries them.
    """
    tk = "ZZDESKX"
    fx = _load("real_spy_level_crosses_2026_10_06_07.json")["rows"]
    stored_crosses(
        recorder(server.get_db().db_path),
        [
            LevelCrossEvent(
                **{**{f.name: r[f.name] for f in fields(LevelCrossEvent)}, "ticker": tk}
            )
            for r in fx
        ],
    )
    ofs.bind_daemon(None)
    cross_store._crosses.pop(tk, None)
    cross_store.load([tk])
    try:
        body = push_desk.desk_events_payload(tk, "30", _WED_EVENING, 12000)
    finally:
        cross_store._crosses.pop(tk, None)
    start = datetime(2026, 10, 7, 9, 30, tzinfo=time_et.ET).timestamp()
    assert body["window_start_ts_utc"] == start
    # the events: the window's crosses, one per (time, value, direction)
    events = {}
    for r in fx:
        if r["ts_utc"] >= start:
            events.setdefault((r["ts_utc"], r["level_value"], r["direction"]), r)
    crosses = _crosses(body)
    assert len(crosses) == len(events) > 0
    # each cross's mark is its number, oldest first, as a count is written (thousands separators)
    badges = [it["badge"] for it in crosses if it["badge"] is not None]
    assert len(badges) == len(crosses), "every cross carries its number"
    assert sorted(badges) == sorted(f"{k:,}" for k in range(1, len(events) + 1))
    # every other event's mark is the one bullet
    assert {it["badge"] for it in body["items"] if it["dom"] != "LEVELS"} <= {"•"}
    oldest = min(events)[0]
    assert next(it for it in crosses if it["badge"] == "1")["ts"] == oldest
    ts = [it["ts"] for it in body["items"] if it["ts"] is not None]
    assert ts == sorted(ts, reverse=True)  # newest first
    up = sum(1 for k in events if k[2] == "up")
    assert body["cross_counts"] == {"up": up, "down": len(events) - up}
    # each chart marker's words, the program's (AGENTS.md rule 4): the way it crossed
    said = {"up": "Crossed above", "down": "Crossed below"}
    assert {it["dir"] for it in crosses} == {"up", "down"}
    assert all(it["marker_said"] == said[it["dir"]] for it in crosses)
    assert body["none_said"] is None  # the queue has items: no sentence for an empty one
    assert body["items_text"] == f"{len(body['items']):,}"  # the heading's count, as served


@pytest.mark.usefixtures("spy_levels")
def test_a_window_with_nothing_in_it_says_so_in_one_sentence():
    """SPY's levels served at Friday's close, no level crossed in the last 15 minutes.

    The real 0DTE chain priced and the price at the close (the spy_levels fixture): no wall
    breached, the levels not stale, and no cross recorded for ZZDESK, so the queue is empty. Its
    sentence names the window by the panel's own label and what lands in the queue, whole
    (AGENTS.md rule 4); the page draws it as sent.
    """
    cross_store._crosses.pop(DESK, None)
    body = push_desk.desk_events_payload(DESK, "1", FRIDAY_CLOSE, 12000)
    assert body["items"] == []
    assert body["items_text"] == "0"  # none is a count: 0, never left blank
    assert body["none_said"] == (
        f"Nothing in the {body['window_label']}. Level crosses and wall breaches land here."
    )


class _SpyClose(TerrainFields, RelationFields):
    """SPY's close levels, a print's relations to them, and that print (`spot`)."""

    spot: float


def _spy_close_at(msg) -> _SpyClose:
    """SPY's 2026-10-22 close capture published at Schwab's price in it (764.04).

    And every relation of a real SPY print after it (`msg`, as the daemon received it) to those
    levels.
    """
    published = compute_terrain(
        "SPY",
        read_chain(SPY_CLOSE.chain),
        SPY_CLOSE.spot,
        now=SPY_CLOSE.now,
        sessions=time_et.sessions(),
    ).to_dict()
    ranks = book_ranks(SPY_CLOSE.chain, SPY_CLOSE.spot)  # worked out from the raw chain
    assert (published["put_wall"], published["call_wall"]) == (
        ranks["put_wall"],
        ranks["call_wall"],
    )
    assert (published["put_wall"], published["call_wall"]) == (764.0, 765.0)
    price = msg["content"]["LAST_PRICE"]
    out: _SpyClose = {**published, **price_relations(published, price).to_dict(), "spot": price}
    return out


def test_the_flip_side_is_the_live_prices():
    for msg in (SPY_AFTER_HOURS_PRINT, SPY_PRINT_A_STRIKE_AWAY):
        out = _spy_close_at(msg)
        side = level_side(out["gamma_flip"], out["spot"])
        assert (
            out["flip_relation"]
            == {None: None, "ABOVE": "BELOW", "BELOW": "ABOVE", "AT": "AT"}[side]
        )


def test_a_breached_wall_says_where_the_live_price_is():
    """The 16:39 print (773.1269) is past the call wall 765.

    The 16:33 print (764.00) is on the put wall 764, which contains nothing there.
    """
    out = _spy_close_at(SPY_PRINT_A_STRIKE_AWAY)
    assert (
        out["call_wall_state"] == WALL_BREACHED and out["call_wall_lean"] == "BREACHED — spot above"
    )
    out = _spy_close_at(SPY_PRINT_ON_A_STRIKE)
    assert out["spot"] == out["put_wall"]
    assert out["put_wall_state"] == WALL_BREACHED and out["put_wall_lean"] == "BREACHED — spot at"
    assert out["call_wall_state"] == WALL_CONTAINS


def test_a_breached_wall_on_the_desk_carries_no_copy_of_the_price_and_follows_each_row():
    """SPY's 2026-10-22 close capture published, then its 16:39 print (773.1269) taken in.

    The print is past the call wall 765. The Desk says Gamma Call is breached as of the levels'
    own time, with no copy of the live price or its time (AGENTS.md rule 3: those are the price
    row's), and the Desk is sent again with each price row (server.PRICED_PANELS), so the breach
    never stands past the price's move.
    """
    at = SPY_CLOSE.now.timestamp()
    msg = SPY_PRINT_A_STRIKE_AWAY
    try:
        server._publish_levels(
            "SPY",
            read_chain(SPY_CLOSE.chain),
            at,
            chain_spot=(SPY_CLOSE.spot, at),
            now=SPY_CLOSE.now,
        )
        lmp.record_from_level_one_equity("SPY", msg["content"], received_ts=msg["ts_recv"])
        levels_ts = levels_of("SPY").levels_ts_utc
        when = datetime.fromtimestamp(msg["ts_recv"], ET)
        items = {it["item_key"]: it for it in push_desk._terrain_items("SPY", when)}
    finally:
        with level_store._lock:
            level_store._levels.pop("SPY", None)
    breached = items["cw"]
    assert (breached["title"], breached["detail"]) == (
        "Spot through Gamma Call",
        "Gamma Call 765.00",
    )
    assert breached["ts"] == levels_ts and breached["ts"] != msg["ts_recv"]
    assert breached["badge"] == "•"  # no numbered cross: its mark is served, not the page's own
    assert "desk" in server.PRICED_PANELS


def test_a_containing_wall_carries_no_word():
    """The 18:00 print (764.27) is between the put wall 764 and the call wall 765.

    Both walls hold the price, which their states say; neither carries a word (operator
    2026-11-19: the dealer words are gone).
    """
    out = _spy_close_at(SPY_AFTER_HOURS_PRINT)
    assert out["call_wall_state"] == out["put_wall_state"] == WALL_CONTAINS
    assert out["regime"] != "UNAVAILABLE"
    assert out["call_wall_lean"] is None and out["put_wall_lean"] is None


#: Stand-in: ticker ZZDESK carries Schwab's SPY bars and SPY 0DTE chain, ZZDESKEM the CRWD chain
DESK, DESK_EM = "ZZDESK", "ZZDESKEM"
#: the levels are served after Friday 2026-10-02's close
FRIDAY_CLOSE = datetime(2026, 10, 2, 16, 5, tzinfo=time_et.ET)


def _spy_bars() -> list:
    """Schwab's SPY 1-minute bars of Thursday 2026-10-01 and Friday 10-02.

    From its /pricehistory answer of 2026-10-07
    (tests/fixtures/real_pricehistory_spy_tsla_2026_10_07.json), every candle of those two ET
    days.
    """
    days = {"2026-10-01", "2026-10-02"}
    return [
        {
            "timestamp": c["datetime"],
            "open": c["open"],
            "high": c["high"],
            "low": c["low"],
            "close": c["close"],
            "volume": c["volume"],
        }
        for c in price_history("SPY", "1m")["body"]["candles"]
        if time_et.et_date(c["datetime"] / 1000).isoformat() in days
    ]


def _forget(tk):
    bar_store._bars.pop(tk, None)
    lmp._by_ticker.pop(tk, None)
    with level_store._lock:
        level_store._levels.pop(tk, None)
    for key in [k for k in price_level_store._MATERIALIZED_SNAPSHOTS if k[0] == tk]:
        del price_level_store._MATERIALIZED_SNAPSHOTS[key]


def _priced(tk, chain, spot, ts_utc):
    """Price the chain as the console prices a stored capture (at its own time and spot)."""
    at = datetime.fromtimestamp(ts_utc, time_et.ET)
    publish_capture(tk, chain, ts_utc, spot, at.date().isoformat(), at)
    return levels_of(tk).served()


def _live_price(tk, last):
    """Schwab's LAST_PRICE in the daemon's plane, its feed live at FRIDAY_CLOSE.

    FRIDAY_CLOSE is the time the levels are served at.
    """
    at = FRIDAY_CLOSE.timestamp()
    lmp.record_feed_heartbeat(
        daemon_status(at, schwab_socket_open=True, held_symbols={"LEVELONE_EQUITIES": [tk]})
    )
    lmp.record_from_level_one_equity(tk, {"LAST_PRICE": last}, received_ts=at)


@pytest.fixture
def spy_levels():
    """ZZDESK's levels served after Friday's close.

    The SPY 0DTE chain priced at its capture time (tests/real_chains.py), the SPY bars published
    by the bar writer, and the last bar's close as Schwab's LAST_PRICE (stand-in). Returns
    (spot, terrain, serve(tf)).
    """
    bars = _spy_bars()
    _forget(DESK)
    terrain = _priced(DESK, SPY_0DTE.chain, SPY_0DTE.spot, SPY_0DTE.now.timestamp())
    spot = bars[-1]["close"]
    keep_candles(DESK, bars)
    server._publish_price_levels(DESK, FRIDAY_CLOSE)  # as the bar writer does

    def serve(tf="1"):
        _live_price(DESK, spot)
        return push_levels.levels_payload(DESK, tf, FRIDAY_CLOSE)

    yield spot, terrain, serve
    _forget(DESK)


def test_levels_carry_the_gamma_family_into_the_one_distance_order(spy_levels):
    spot, terrain, serve = spy_levels
    body = serve()
    by_id = {r["id"]: r for r in body["levels"]}
    assert (
        sum(terrain.get(gid) is not None for gid, _ in server.OPTION_LEVELS) >= 8
    )  # the real chain prices most
    for gid, _label in server.OPTION_LEVELS:
        if terrain.get(gid) is not None:
            assert by_id[gid]["family"] == "gamma" and by_id[gid]["key_level_price"] == terrain[gid]
            assert gid in body["by_distance"]
    priced = [r for r in body["levels"] if r["key_level_price"] is not None]
    assert body["by_distance"] == [
        r["id"] for r in sorted(priced, key=lambda r: abs(r["key_level_price"] - spot))
    ]
    assert all(
        r["side"] == level_side(r["key_level_price"], spot)
        and r["distance"] == r["key_level_price"] - spot
        for r in priced
    )


def _from_spot(level: float, spot: float) -> str:
    """Return a level's distance from the price in words, worked out here (never at it here)."""
    assert level != spot
    return f"{decimals(abs(level - spot), 2)} {'above' if level > spot else 'below'} spot"


def test_the_largest_gamma_strikes_are_said_from_the_price_in_one_sentence(spy_levels):
    """Right Now's context summary line: the put's then the call's, each its distance.

    With no live price neither is placed, and the sentence is left out.
    """
    spot, terrain, serve = spy_levels
    body = serve()
    put, call = terrain["put_wall"], terrain["call_wall"]
    assert body["walls_said"] == (
        f"Gamma Put {_from_spot(put, spot)}, Gamma Call {_from_spot(call, spot)}"
    )
    lmp._by_ticker.pop(DESK, None)  # INDUCED: no price message taken in
    body = push_levels.levels_payload(DESK, "1", FRIDAY_CLOSE)
    assert {r["id"] for r in body["levels"]} >= {"put_wall", "call_wall"}
    assert body["walls_said"] is None


#: every key and word the implied one-day move and its ±1σ band were served under (operator
#: 2026-11-20: the bands are removed from everywhere). The family "expected_move" is the
#: at-the-money straddle's two levels the operator ordered on 2026-12-15 ("include the expected
#: move ... insert it there"), never the band: its rows are calc.expected_move's alone
ONE_DAY_MOVE = {
    "implied_1d_move",
    "atm_iv_text",
    "move_points_text",
    "move_dte_text",
    "move_text",
    "em_up",
    "em_dn",
    "+1σ move",
    "−1σ move",
    "EM+",
    "EM−",
}


def _keys_and_words(value, out):
    """Collect every key and every string of a served payload, at any depth."""
    if isinstance(value, dict):
        for k, v in value.items():
            out.add(k)
            _keys_and_words(v, out)
    elif isinstance(value, list):
        for v in value:
            _keys_and_words(v, out)
    elif isinstance(value, str):
        out.add(value)
    return out


def test_no_payload_serves_a_one_day_move_or_its_band():
    """Real CRWD chain (expiries a day and more out), priced at 2026-09-02 12:00 ET.

    The chain that priced a one-day move and its ±1σ band: the terrain, the levels, the
    confluence matrix and the liquidity zones served from it carry neither, by any key or word,
    and no confluence row is marked inside a band. Stand-in: its capture spot as Schwab's
    LAST_PRICE.
    """
    fx = _load("real_crwd_complete_chain_quarter.json")
    spot = float(fx["spot"])
    priced_at = datetime(2026, 9, 2, 12, 0, tzinfo=time_et.ET)
    _forget(DESK_EM)
    try:
        terrain = _priced(DESK_EM, fx["chain"], spot, priced_at.timestamp())
        _live_price(DESK_EM, spot)
        levels = push_levels.levels_payload(DESK_EM, "1", FRIDAY_CLOSE)
        # the matrix of the chain's one expiry (2026-09-18), asked while it is open
        confluence = push_confluence.confluence_payload(DESK_EM, None, priced_at)
        liquidity = push_liquidity.liquidity_snapshot(DESK_EM, FRIDAY_CLOSE)
    finally:
        _forget(DESK_EM)
    assert "rows" in confluence, confluence  # the matrix answered, the chain's expiry open
    assert terrain["call_wall"] is not None and levels["levels"] and confluence["rows"]
    for name, body in (
        ("terrain", terrain),
        ("levels", levels),
        ("confluence", confluence),
        ("liquidity", liquidity),
    ):
        assert not ONE_DAY_MOVE & _keys_and_words(body, set()), name
    assert not any("inside" in row for row in confluence["rows"])
    # the straddle's levels only, never a band: no prior close is held here, so none is shown
    assert {
        r["provenance"]["producer"] for r in levels["levels"] if r["family"] == "expected_move"
    } <= {"calc.expected_move.expected_move"}
    assert [a["family"] for a in levels["families_absent"]].count("expected_move") == 1


#: every id and word the VWAP's standard deviation bands were served under (operator 2026-11-20)
VWAP_BANDS = {
    "VWAP_P1",
    "VWAP_M1",
    "VWAP_P2",
    "VWAP_M2",
    "VWAP +1σ",
    "VWAP −1σ",
    "VWAP +2σ",
    "VWAP −2σ",
    "VWAP+1σ",
    "VWAP−1σ",
    "VWAP+2σ",
    "VWAP−2σ",
}


def test_no_payload_serves_a_vwap_band(spy_levels):
    """SPY's real 1-minute bars (2026-10-01 and 02), whose session priced VWAP bands.

    The levels at every chart timeframe and the liquidity zones carry the session VWAP, its line
    and its level, and no band of standard deviations: no band level, no band word, and each
    point of the VWAP curve is [time, vwap].
    """
    _spot, _terrain, serve = spy_levels
    liquidity = push_liquidity.liquidity_snapshot(DESK, FRIDAY_CLOSE)
    for tf in ("1", "5", "15"):
        body = serve(tf)
        assert "VWAP" in {r["id"] for r in body["levels"]}, tf
        assert body["vwap_series"] and all(len(p) == 2 for p in body["vwap_series"]), tf
        assert not VWAP_BANDS & _keys_and_words(body, set()), tf
    assert not VWAP_BANDS & _keys_and_words(liquidity, set())


def test_every_level_is_served_with_its_name_and_short_tag(spy_levels):
    """Both level names are served now, from one table (LEVEL_NAMES).

    The proximity strip printed raw ids (OVERNIGHT_HIGH, PD_VAH) and the chart kept its own
    short-name table.
    """
    _spot, _terrain, serve = spy_levels
    body = serve()
    snap = [r for r in body["levels"] if r["id"] in LEVEL_NAMES]
    assert len(snap) >= 8  # the real SPY bars price most of them
    # every level the engine can produce has its name: none is ever served by its id
    assert set(PHASE2A_LEVEL_IDS) <= set(LEVEL_NAMES)
    assert "VWAP" in {r["label"] for r in snap} and not any("σ" in r["label"] for r in snap)
    for r in body["levels"]:
        assert r["label"] and r["short"], r["id"]
        if r["id"] in LEVEL_NAMES:
            assert (r["label"], r["short"]) == LEVEL_NAMES[r["id"]]
    # the 0DTE rows too: a page draws `label`, never an id in its place
    assert [r["label"] for r in body["zero_dte"]] == [label for _id, label in SAME_DAY_LEVELS]
    # the Levels view lists the 0DTE rows, then every other level once: none twice, none left out
    zero = {r["id"] for r in body["zero_dte"]}
    beside = [r["id"] for r in body["beside_zero_dte"]]
    assert not zero & set(beside) and len(beside) == len(set(beside))
    assert set(beside) | zero >= {r["id"] for r in body["levels"]}


def test_vwap_is_served_per_chart_bar(spy_levels):
    _spot, _terrain, serve = spy_levels
    one = serve("1")["vwap_series"]
    fifteen = serve("15")["vwap_series"]
    # the Levels view's foot: how many points the curve carries, the program's words
    assert serve("15")["vwap_said"] == f"{len(fifteen)} pts carried"
    buckets = {}
    for r in one:  # stamped with the bar's start, the last minute's value
        k = int(r[0] // 900)
        buckets[k] = [k * 900] + list(r[1:])
    assert len(one) > 100 and fifteen == [buckets[k] for k in sorted(buckets)]


def test_levels_are_served_in_ladder_order_with_distance(spy_levels):
    """The levels panel and the Trade Desk used to sort and measure levels in the page.

    They sorted levels, measured distance to spot and applied the 0.15% near-spot rule in the
    page. Real SPY 1-minute bars (2026-10-01 and 02).
    """
    spot, _terrain, serve = spy_levels
    body = serve()
    priced = [r for r in body["levels"] if r["key_level_price"] is not None]
    assert len(priced) > 5
    assert [r["key_level_price"] for r in priced] == sorted(
        (r["key_level_price"] for r in priced), reverse=True
    )
    for r in priced:
        assert r["distance"] == pytest.approx(r["key_level_price"] - spot)
        assert "near_spot" not in r  # no proximity flag (operator 2026-09-29)
    assert body["by_distance"] == [
        r["id"] for r in sorted(priced, key=lambda r: abs(r["key_level_price"] - spot))
    ]
    # Right Now's Frame: the nearest six, and the farther ones counted, never dropped in silence
    left = len(priced) - 6
    assert left > 1 and body["frame"] == body["by_distance"][:6]
    assert body["frame_left_out_said"] == (
        f"{left} farther levels left out here: the Levels view lists every level"
    )


def test_the_volume_profile_the_value_area_is_read_from_is_served(spy_levels):
    """The Trade Desk reference draws the session's volume profile at the chart's left edge.

    That is as of 2026-09-28. The profile was built for the value area and dropped; /api/levels
    serves that same profile: its POC/VAH/VAL are the served TODAY_ levels, its bins hold every
    RTH bar's volume, and each bin says whether it is inside the value area. Real SPY 1-minute
    bars.
    """
    _spot, _terrain, serve = spy_levels
    body = serve()
    vp = body["volume_profile"]
    by_id = {r["id"]: r["key_level_price"] for r in body["levels"]}
    assert (vp["poc"], vp["vah"], vp["val"]) == (
        by_id["TODAY_POC"],
        by_id["TODAY_VAH"],
        by_id["TODAY_VAL"],
    )
    prices = [b[0] for b in vp["bins"]]
    assert prices == sorted(prices) and len(prices) > 100
    assert all(b[2] == (vp["val"] <= b[0] <= vp["vah"]) for b in vp["bins"])
    # the profile's scale is served: the POC bin's volume, the largest
    assert (
        vp["max_volume"]
        == max(b[1] for b in vp["bins"])
        == next(b[1] for b in vp["bins"] if b[0] == vp["poc"])
    )
    at = [(datetime.fromtimestamp(b["timestamp"] / 1000, time_et.ET), b) for b in _spy_bars()]
    rth = [
        b
        for d, b in at
        if d.date().isoformat() == "2026-10-02" and time_et.session_label(d) == "RTH"
    ]
    # every RTH bar's volume is in the profile; a bar that sent no volume cannot be placed and is
    # counted and served (operator 2026-09-29: accounted for, not silently dropped) -- Schwab sent
    # volume on every one of Friday's 390
    assert sum(b[1] for b in vp["bins"]) == pytest.approx(
        sum(b["volume"] for b in rth if b["volume"] is not None), rel=1e-9
    )
    assert (
        (vp["bars_read"], vp["bars_without_volume"])
        == (len(rth), sum(1 for b in rth if b["volume"] is None))
        == (390, 0)
    )
    assert vp["basis"].startswith("Estimated volume by price")
    # the chart foot's sentence for it, whole: its basis, every bar in it
    assert body["profile_note"] == vp["basis"]


def test_the_profile_note_counts_the_rth_bars_that_sent_no_volume():
    """INDUCED: one of Friday's RTH bars (real SPY 1-minute bars) arrives with no volume.

    The bar cannot be placed: the profile counts it, and the levels panel's note says the basis
    and the bars left out of the profile and of the session VWAP, which reads the same bars, a
    whole sentence (AGENTS.md rule 4), as the chart's foot draws it.
    """
    bars = _spy_bars()
    at = [datetime.fromtimestamp(b["timestamp"] / 1000, time_et.ET) for b in bars]
    first_rth = next(
        i
        for i, d in enumerate(at)
        if d.date().isoformat() == "2026-10-02" and time_et.session_label(d) == "RTH"
    )
    bars[first_rth] = {**bars[first_rth], "volume": None}
    _forget(DESK)
    keep_candles(DESK, bars)
    server._publish_price_levels(DESK, FRIDAY_CLOSE)
    try:
        _live_price(DESK, bars[-1]["close"])
        body = push_levels.levels_payload(DESK, "1", FRIDAY_CLOSE)
    finally:
        _forget(DESK)
    vp = body["volume_profile"]
    assert vp is not None, "the session's bars make a volume profile"
    assert (vp["bars_read"], vp["bars_without_volume"]) == (390, 1)
    assert body["profile_note"] == (
        vp["basis"] + " · 1 of 390 RTH bars sent no volume and are not in it or in VWAP"
    )


def _price(value):
    """Return a price as the operator's format shows it, two decimals, worked apart from code."""
    return decimals(value, 2)


def test_the_chart_reads_the_prior_value_area_and_the_poc_label_as_served(spy_levels):
    """Register P-16: the desk map picked PD_VAL, PD_VAH, VWAP and TODAY_POC out by id.

    It composed "VA <val> – <vah>" and "POC est <poc>" itself. The levels panel serves the prior
    session's value area (the band's low and high, and its words), the VWAP's words and the POC's
    label. Real SPY 1-minute bars of 2026-10-01 and 02 and Schwab's daily candles of 2026-10-07.
    """
    _spot, _terrain, serve = spy_levels
    hold_schwab_daily("SPY", under=DESK)  # the prior session: Thursday 10-01
    try:
        server._publish_price_levels(DESK, FRIDAY_CLOSE)
        body = serve()
    finally:
        bar_store._series.pop((DESK, "1d"), None)
    by_id = {r["id"]: r["key_level_price"] for r in body["levels"]}
    low, high = by_id["PD_VAL"], by_id["PD_VAH"]
    assert low < high
    assert body["prior_value_area"] == {
        "pd_val": low,
        "pd_vah": high,
        "text": f"VA {_price(low)} – {_price(high)}",
    }
    assert body["vwap_text"] == _price(by_id["VWAP"])
    vp = body["volume_profile"]
    assert vp["poc"] == by_id["TODAY_POC"] and vp["poc_text"] == f"POC est {_price(vp['poc'])}"
    assert "prior_value_area" not in {f["family"] for f in body["families_absent"]}


#: the browser tests' levels panel of a ticker whose bars carry no volume (written by
#: write_spx_levels, held to the producer by
#: test_no_prior_value_area_band_when_the_prior_session_has_none)
SPX_LEVELS = Path(__file__).parent / "e2e" / "fixtures" / "levels_spx_no_volume.json"


def _spx_bars() -> list:
    """Return the daemon's $SPX 1-minute bars of 2026-10-01 and 02 begun by Friday's close.

    As the daemon held them at FRIDAY_CLOSE: its record runs on to 16:59 ET, after that instant.
    """
    rows = newest_bars(daemon_bars("real_daemon_bars_spx_2026_10_01_02.json", "$SPX"), "$SPX")
    return [r for r in rows if r["bar_start_ms"] < FRIDAY_CLOSE.timestamp() * 1000]


def _spx_levels(tk: str) -> dict:
    """$SPX's levels panel after Friday 2026-10-02's close, as push.levels serves it.

    From the bars kept under `tk` (the daemon's record of 2026-10-01 and 02, which carry no
    volume) and Schwab's $SPX daily candles (real_schwab_daily_spx_2026_10.json), through the
    one producer of the price levels.
    """
    hold_schwab_daily("$SPX", under=tk)
    try:
        server._publish_price_levels(tk, FRIDAY_CLOSE)
        return dict(push_levels.levels_payload(tk, "1", FRIDAY_CLOSE))
    finally:
        bar_store._series.pop((tk, "1d"), None)
        _forget(tk)


def write_spx_levels() -> None:
    """Regeneration utility (never called by a test), then Prettier, which sets a JSON's layout.

    python -c "import tests.conftest, tests.test_trade_desk_served_v1 as t; t.write_spx_levels()"
    npx prettier --write tests/e2e/fixtures/levels_spx_no_volume.json
    """
    # the /markets answers every test holds (conftest._markets_answers_held)
    markets = Path(__file__).parent / "fixtures" / "real_schwab_markets_2026_10_07.json"
    for a in json.loads(markets.read_text(encoding="utf-8"))["answers"].values():
        if a["status"] == 200:
            time_et.record_markets(json.loads(a["body"]))
    tk = "ZZDESKSPX"
    for r in _spx_bars():
        bar = server._schwab_bar(
            r["bar_start_ms"], r["open"], r["high"], r["low"], r["close"], r["volume"]
        )
        assert bar is not None
        bar_store.keep_bar(tk, bar)
    SPX_LEVELS.write_text(json.dumps(_spx_levels(tk), indent=2) + "\n", encoding="utf-8")


def test_no_prior_value_area_band_when_the_prior_session_has_none():
    """Schwab's $SPX 1-minute bars carry no volume: no profile, so no value area for either day.

    The daemon's record of 2026-10-01 and 02 (real_daemon_bars_spx_2026_10_01_02.json) and
    Schwab's $SPX daily candles (real_schwab_daily_spx_2026_10.json): the prior session's value
    area is declared absent with why, and the panel serves no band, no POC label and no VWAP; the
    browser tests draw this panel as the socket carries it.
    """
    tk = "ZZDESKSPX"
    _forget(tk)
    for r in _spx_bars():
        bar = server._schwab_bar(
            r["bar_start_ms"], r["open"], r["high"], r["low"], r["close"], r["volume"]
        )
        assert bar is not None
        bar_store.keep_bar(tk, bar)
    body = _spx_levels(tk)
    assert json.loads(SPX_LEVELS.read_text(encoding="utf-8")) == json.loads(json.dumps(body)), (
        "the browser tests' file drifted from the producer; regenerate with write_spx_levels()"
    )
    # the newest bar held at the close is the snapshot's time: never after the instant read
    assert body["snapshot_said"] == "Fri 10/02 03:01 PM CT · 4m"
    absent = {f["family"]: f["reason"] for f in body["families_absent"]}
    assert absent["prior_value_area"] == (
        "no RTH volume in the prior session 2026-10-01's bars for its volume profile"
    )
    # what the Levels foot shows of each: the family's name and why, never its id
    assert [f["said"] for f in body["families_absent"]] == [
        "Prior day POC and value area not shown: no RTH volume in the prior session "
        "2026-10-01's bars for its volume profile",
        "VWAP not shown: no RTH volume for session VWAP in available bars",
        "Point of control and value area not shown: no RTH volume for the volume profile in "
        "available bars",
        # the expected move (operator 2026-12-15) is read off an option chain: none here
        "Expected move not shown: no option chain is published for this ticker yet",
    ]
    assert {r["id"] for r in body["levels"]} >= {"PDH", "PDL", "PDC"}
    assert body["prior_value_area"] is None
    assert body["volume_profile"] is None and body["vwap_text"] is None
    # the chart foot says why no profile is drawn, the value area's reason in one sentence
    assert body["profile_note"] == "Volume profile (RTH) not drawn: " + absent["value_area"]


@pytest.mark.usefixtures("spy_levels")
def test_after_the_close_the_levels_are_measured_from_schwabs_last_trade():
    """Monday 2026-09-28 21:40 ET: the Trade Desk chart drew no key level at all after the close.

    /api/levels served 30 SPY levels and an empty by_distance, because it was measured only from a
    live price. The spot is Schwab's last trade at any hour (operator 2026-10-01: "we use what
    schwab gives us and we display it"): the levels are ordered, and their distance measured, from
    it. The price and its trade time are the price row's (one producer), which the page draws
    beside them. Real SPY 1-minute bars (2026-10-01 and 02); the last trade is the one the daemon
    captured on Friday 10-02 (its newest SPY message that evening).
    """
    at = FRIDAY_CLOSE.timestamp()
    lmp.record_feed_heartbeat(
        daemon_status(at, schwab_socket_open=True, held_symbols={"LEVELONE_EQUITIES": [DESK]})
    )
    lmp.record_from_level_one_equity(
        DESK, {"LAST_PRICE": 769.5, "TRADE_TIME_MILLIS": 1790983830151}, received_ts=at
    )
    body = push_levels.levels_payload(DESK, "1", FRIDAY_CLOSE)
    row = live_price_rows.price_row(DESK, at)
    priced = [r for r in body["levels"] if r["key_level_price"] is not None]
    assert len(priced) > 5 and row["LAST_PRICE"] == 769.5
    assert row["TRADE_TIME_MILLIS_text"] == "Fri 10/02 06:30 PM CT"  # Schwab's TRADE_TIME_MILLIS
    assert body["by_distance"] == [
        r["id"] for r in sorted(priced, key=lambda r: abs(r["key_level_price"] - 769.5))
    ]
    assert all(r["distance"] == r["key_level_price"] - 769.5 for r in priced)


def test_the_desk_window_is_schwabs_last_session_open_and_its_words_are_served():
    """Register P-15: the page kept its own copy of the lookback words.

    The window's session start was a hard-coded 9:30 with a 24-hour stand-in when no session was
    found. The open is the one Schwab's /markets sent (tests/conftest.py).
    """
    sat = datetime(2026, 10, 3, 11, 0, tzinfo=ET)  # Saturday: Friday's open
    assert (
        push_desk.desk_window_start("30", sat)
        == datetime(2026, 10, 2, 9, 30, tzinfo=ET).timestamp()
    )
    mon = datetime(2026, 10, 5, 10, 0, tzinfo=ET)
    assert (
        push_desk.desk_window_start("30", mon)
        == datetime(2026, 10, 5, 9, 30, tzinfo=ET).timestamp()
    )
    assert push_desk.desk_window_start("1", mon) == mon.timestamp() - 900
    # the reference's 5-minute Market Map lists the session's events (its queue: "since open")
    assert (
        push_desk.desk_window_start("5", mon) == datetime(2026, 10, 5, 9, 30, tzinfo=ET).timestamp()
    )
    words = {tf: words for tf, (_lb, words) in push_desk.DESK_LOOKBACK.items()}
    assert words["30"] == words["5"] == "this session"


def test_every_bar_carries_its_change():
    for b in _load("real_spy_1m_bars_2026_09_24_25.json")["bars"][:50]:
        bar = live_price_rows.bar_change(b["open"], b["close"])
        assert bar["chg"] == pytest.approx(b["close"] - b["open"])
        assert bar["chg_pct"] == pytest.approx((b["close"] - b["open"]) / b["open"] * 100)
        # as the pinned readout shows it: signed, two decimals, the percent beside it
        chg, pct = b["close"] - b["open"], (b["close"] - b["open"]) / b["open"] * 100
        assert bar["chg_text"] == f"{signed(chg, 2)} ({signed(pct, 2)}%)", b


def test_a_bar_with_an_open_of_zero_shows_its_change_alone():
    """A percent of an open of 0 is not a number: the text is the change alone."""
    bar = live_price_rows.bar_change(0.0, 1.5)
    assert (bar["chg_pct"], bar["chg_text"]) == (None, "+1.50")
