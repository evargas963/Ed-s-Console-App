"""Schwab -> the liquidity zones.

A level at 0 is a level: a LAST_PRICE or bar price Schwab sends
as 0 is a price (AGENTS.md rule 2: a reported 0 is 0), never dropped. Real data and stand-ins of
tests/liquidity_friday.py: Schwab's SPY 1-minute bars of 2026-10-01 and
10-02 under the stand-in ticker ZZLIQ, valued on Friday at 15:00 ET. The prices of 0 are stand-ins
(no captured message carries one): those bars keep their real times and volumes.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

import live_market_plane as lmp
import server as srv
from calc import liquidity_value_engine
from calc.liquidity_models import ZoneType
from calc.liquidity_value_engine import LEVEL_NAMES
from calc.micro_structure import Candle
from calc.terrain_engine import OPTION_LEVELS
from push import liquidity as push_liquidity
from state import bar_store, level_store
from tests.feed_live_helper import daemon_status, levels_of, price_history, publish_capture
from tests.liquidity_friday import FRIDAY, TK, friday_bars
from tests.page_on_socket import pages
from tests.real_chains import SPY_CLOSE
from time_et import ET, et_date

BEFORE_OPEN = FRIDAY.replace(hour=8)
DRAWN = Path(__file__).parent / "e2e/fixtures/standin_liquidity_with_a_session_at_zero.json"
THURSDAY_ON = {1}
FRIDAY_ON = {2}
BOTH = {1, 2}


def _snapshot(
    zero_days: set[int], at: datetime, keep: float | None = None
) -> push_liquidity.LiquidityPanel:
    """Return the route's answer at `at` on the bars before it.

    Those of the October days in `zero_days` with every price 0 but the bar at `keep`.
    """
    bar_store._bars.pop(TK, None)
    for b in friday_bars():
        ts = b["timestamp"] / 1000
        if ts >= at.timestamp():
            continue
        zero = datetime.fromtimestamp(ts, ET).day in zero_days and ts != keep
        o, h, lo, c = (0, 0, 0, 0) if zero else (b["open"], b["high"], b["low"], b["close"])
        bar_store.keep_bar(TK, Candle(ts, o, h, lo, c, b["volume"]))
    # Schwab's SPY daily candles of the same days (the prior session's high, low and close), a
    # zeroed day's at 0 like its bars
    sent = [
        {**c, "open": 0, "high": 0, "low": 0, "close": 0}
        if datetime.fromtimestamp(c["datetime"] / 1000, ET).day in zero_days
        else c
        for c in price_history("SPY", "1d")["body"]["candles"]
        if et_date(c["datetime"] / 1000) < at.date()
    ]
    srv._write_price_history(
        {"ticker": TK, "history_series": "1d", "pricehistory": {"candles": sent}}
    )
    srv._publish_price_levels(TK, at)
    srv._count_holds([TK], at)  # the levels loop's count, which the panel reads
    body = push_liquidity.liquidity_snapshot(TK, at)
    assert "hold_rates" in body, body  # the price levels just published: the panel answers
    return body


def _tags(zone: push_liquidity.ZoneRow) -> list[str]:
    """Return the ids of a served zone's levels, as each source level carries its id."""
    return [s["id"] for s in zone["source_levels"]]


def _tags_at_zero(body: push_liquidity.LiquidityPanel) -> set[str]:
    return {t for z in body["zones"] if z["zone_low"] == 0 for t in _tags(z)}


@pytest.mark.usefixtures("published")
def test_a_last_price_of_zero_is_a_price_every_zone_is_above():
    """A reported 0 is 0 (rule 2): every zone of Friday's levels is above it, so each is resistance.

    The price types each zone by its side; it is not a level of its own.
    """
    at = FRIDAY.timestamp()
    lmp.record_feed_heartbeat(
        daemon_status(at, schwab_socket_open=True, held_symbols={"LEVELONE_EQUITIES": [TK]})
    )
    lmp.record_from_level_one_equity(TK, {"LAST_PRICE": 0}, received_ts=at)
    body = push_liquidity.liquidity_snapshot(TK, FRIDAY)
    assert body["zones"] and all(z["zone_low"] > 0 for z in body["zones"])
    assert {z["zone_label"] for z in body["zones"]} == {"Resistance"}
    assert all("SPOT_LIVE" not in _tags(z) for z in body["zones"]), "the price is not a level"


@pytest.mark.usefixtures("published")
def test_every_option_level_the_program_sends_makes_its_zone_an_option_zone():
    """SPY's real close chain of 2026-10-22 published for the stand-in ticker, on Friday's bars.

    Each option level the terrain holds reaches the zones under its id (the total gamma strike once
    did not), each with the name every screen gives it.
    No live price is held here, so no zone's side of it is known: each reads "-". A zone is typed
    by its side of the price alone (above: resistance, below: support, around it: pivot), never by
    the names of the levels in it.
    """
    publish_capture(
        TK,
        SPY_CLOSE.chain,
        SPY_CLOSE.now.timestamp(),
        SPY_CLOSE.spot,
        SPY_CLOSE.now.date().isoformat(),
        SPY_CLOSE.now,
    )
    try:
        snap = levels_of(TK).snap
        body = push_liquidity.liquidity_snapshot(TK, FRIDAY)
    finally:
        with level_store._lock:
            level_store._levels.pop(TK, None)
    held = {
        key for key in liquidity_value_engine.ZONE_OPTION_LEVELS if getattr(snap, key) is not None
    }
    assert held >= {"call_wall", "put_wall", "absolute_gamma_strike", "lvp", "max_pain"}
    sent = {t for z in body["zones"] for t in _tags(z)}
    assert held <= sent, held - sent
    # each by the name every screen gives it, never its id
    names = dict(OPTION_LEVELS) | {lid: name for lid, (name, _tag) in LEVEL_NAMES.items()}
    for z in body["zones"]:
        assert [s["label"] for s in z["source_levels"]] == [names[t] for t in _tags(z)]
    assert {z["zone_label"] for z in body["zones"]} == {"-"}, "no price: no side"
    z = body["zones"][0]
    lo, hi = z["zone_low"], z["zone_high"]
    classify = liquidity_value_engine._classify_live_cluster
    assert classify(lo, hi, lo - 0.01)[0] == ZoneType.RESISTANCE_LIQUIDITY
    assert classify(lo, hi, hi + 0.01)[0] == ZoneType.SUPPORT_LIQUIDITY
    assert classify(lo, hi, lo)[0] == ZoneType.PIVOT_VALUE  # an edge is inside


@pytest.mark.usefixtures("published")
def test_every_level_at_zero_stands_in_the_live_zones():
    assert _tags_at_zero(_snapshot(BOTH, FRIDAY)) >= {
        "PDH",
        "PD_VAH",
        "PD_POC",
        "PD_VAL",
        "PDL",
        "ORB_HIGH",
        "ORB_MID",
        "ORB_LOW",
        "TODAY_VAH",
        "TODAY_POC",
        "TODAY_VAL",
        "VWAP",
        "OVERNIGHT_HIGH",
        "OVERNIGHT_LOW",
    }


@pytest.mark.usefixtures("published")
def test_every_level_at_zero_stands_in_the_zones_before_the_open():
    assert _tags_at_zero(_snapshot(BOTH, BEFORE_OPEN)) >= {
        "PDH",
        "PD_VAH",
        "PD_POC",
        "PD_VAL",
        "PDL",
        "PDC",
        "OVERNIGHT_HIGH",
        "OVERNIGHT_LOW",
    }


@pytest.mark.usefixtures("published")
@pytest.mark.parametrize(
    ("zero_days", "value_state", "vwap_relation"),
    [
        # Thursday's area at 0, Friday's at its prices: wholly above it
        (THURSDAY_ON, "higher", "inside_value"),
        # Friday's area at 0 under Thursday's: wholly below it; VWAP 0 at the area's edges
        (FRIDAY_ON, "lower", "inside_value"),
        (BOTH, "unchanged", "inside_value"),
        # both days as Schwab sent them: Friday's area (768.3 to 772.0) above Thursday's (to 765.7)
        (set(), "higher", "inside_value"),
    ],
)
def test_a_value_area_at_zero_is_compared_as_a_price(zero_days, value_state, vwap_relation):
    summary = _snapshot(zero_days, FRIDAY)["summary"]
    assert summary is not None, "the session's bars make a value summary"
    assert (summary["value_state"], summary["vwap_relation"]) == (value_state, vwap_relation)


def test_a_value_state_missing_an_input_is_unknown_never_unchanged_or_at_value():
    """An edge of either day's value area or the VWAP missing: the comparison is unknown.

    The price is Friday's last close as Schwab sent it; the rule is which inputs are present.
    """
    price = friday_bars()[-1]["close"]
    relation, vwap = (
        liquidity_value_engine.value_area_relation,
        liquidity_value_engine.vwap_against_value,
    )
    assert (
        relation(price, price, price, None) is None and relation(None, price, price, price) is None
    )
    assert (
        relation(price, price, None, price) is None and relation(price, None, price, price) is None
    )
    assert vwap(None, price, price) is None and vwap(price, price, None) is None
    assert (relation(price, price, price, price), vwap(price, price, price)) == (
        "unchanged",
        "inside_value",
    )


def test_each_value_area_relation_is_the_two_areas_own_edges_with_no_tolerance():
    """Friday's real value area against areas placed around it: one relation each, no percent.

    The edges are Friday's own low and high of its last bar as Schwab sent it (lo < hi); the
    other areas are built from those two prices alone.
    """
    last = friday_bars()[-1]
    lo, hi = last["low"], last["high"]
    assert lo < hi
    relation = liquidity_value_engine.value_area_relation
    width = hi - lo
    assert relation(lo, hi, lo - 3 * width, lo - 2 * width) == "higher"
    assert relation(lo, hi, hi + 2 * width, hi + 3 * width) == "lower"
    assert relation(lo, hi, lo - width, hi + width) == "inside"
    assert relation(lo - width, hi + width, lo, hi) == "outside"
    assert relation(lo, hi, lo - width, hi - width / 2) == "overlapping_higher"
    assert relation(lo, hi, lo + width / 2, hi + width) == "overlapping_lower"
    assert relation(lo, hi, lo, hi + width) == "inside" and relation(lo, hi, lo, hi) == "unchanged"
    # an edge shared is overlap, never apart: touching areas overlap, and a shared high or low
    # with the other edge inside is inside, with it outside is outside
    assert relation(lo, hi, lo - width, lo) == "overlapping_higher"
    assert relation(lo, hi, hi, hi + width) == "overlapping_lower"
    assert relation(lo, hi, lo - width, hi) == "inside"
    assert relation(lo, hi + width, lo, hi) == "outside"
    assert relation(lo - width, hi, lo, hi) == "outside"
    vwap = liquidity_value_engine.vwap_against_value
    assert (vwap(lo - width, lo, hi), vwap(hi + width, lo, hi)) == ("below_value", "above_value")
    assert (vwap(lo, lo, hi), vwap(hi, lo, hi)) == ("inside_value", "inside_value")


def test_every_relation_the_calculators_name_has_the_strips_words():
    """Every relation the two calculators can return, with the words the panel serves for it.

    Friday's real edges placed as the test above places them. The Desk's agreement strip draws
    the served words and replaces no underscore itself; an unknown relation has no words.
    """
    last = friday_bars()[-1]
    lo, hi = last["low"], last["high"]
    width = hi - lo
    relation = liquidity_value_engine.value_area_relation
    areas = {
        relation(lo, hi, lo, hi): "unchanged",
        relation(lo, hi, lo - 3 * width, lo - 2 * width): "higher",
        relation(lo, hi, hi + 2 * width, hi + 3 * width): "lower",
        relation(lo, hi, lo - width, hi + width): "inside",
        relation(lo - width, hi + width, lo, hi): "outside",
        relation(lo, hi, lo - width, hi - width / 2): "overlapping higher",
        relation(lo, hi, lo + width / 2, hi + width): "overlapping lower",
        relation(lo, hi, None, None): None,
    }
    assert len(areas) == 8, "every relation, each once"
    assert {state: push_liquidity.VALUE_STATE_TEXT[state] for state in areas} == areas
    vwap = liquidity_value_engine.vwap_against_value
    sides = {
        vwap(hi + width, lo, hi): "above value",
        vwap(lo - width, lo, hi): "below value",
        vwap(lo, lo, hi): "inside value",
        vwap(None, lo, hi): None,
    }
    assert len(sides) == 4
    assert {state: push_liquidity.VWAP_RELATION_TEXT[state] for state in sides} == sides


@pytest.mark.usefixtures("published")
def test_a_poc_at_zero_under_a_vwap_above_it_reads_above_value():
    """Friday's bars at 0 but its last, which keeps its prices: its value area is at 0, VWAP above.

    The browser tests draw this answer (tests/e2e/console-trade-desk.spec.js).
    """
    last = max(b["timestamp"] for b in friday_bars()) / 1000
    body = _snapshot(FRIDAY_ON, FRIDAY, keep=last)
    summary = body["summary"]
    assert summary is not None, "the session's bars make a value summary"
    assert (summary["value_state"], summary["vwap_relation"]) == ("lower", "above_value")
    # each with the words the Desk's agreement strip draws, served beside it
    assert (summary["value_state_text"], summary["vwap_relation_text"]) == ("lower", "above value")
    assert body == json.loads(DRAWN.read_text(encoding="utf-8"))


def test_a_page_showing_the_zones_is_told_again_with_each_price_row_of_its_ticker():
    """Each zone's side of the price, and the zones nearest it, move with the live price.

    Not only with a new bar: a page showing them is sent them again with each of its ticker's
    price rows (live_ui.on_row), as the levels are, and a page on another ticker is not.
    """
    with pages() as on_socket:
        page = on_socket.open("SPY", "liquidity")
        other = on_socket.open("QQQ", "liquidity")
        on_socket.server.on_row("SPY")
        assert on_socket.told(page) == {"liquidity"}
        assert on_socket.told(other) == set()
