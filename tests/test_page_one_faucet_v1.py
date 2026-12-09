"""Page-side one faucet: every value on the console page has one server producer.

Question 2: the screen shows it correctly; question 3: each value the one computation's.

One spot on every screen: each route that serves `spot` serves the live price at response time
(resolve_spot, the rule the header's price row uses), and no other price. Strike Detail's Net
GEX is the heatmap's own cell, and OI/volume cell totals are served, not summed in the browser.

Through the real code: the daemon's status and price row as the console holds them, the levels
producer (server._publish_levels), the routes. Real data: CRWD's 2026-10-16 expiry, every strike,
captured 2026-10-07 10:38:40 ET (tests/real_chains.py CRWD), published at the price Schwab sent in
that answer (PUBLISHED, 269.04), and CRWD's LEVELONE_EQUITIES message the daemon received at
10:38:00 ET (tests/fixtures/real_crwd_quote_2026_10_07.json, LIVE: its LAST_PRICE 269.395), made
the price row by the daemon's own function.
"""

import inspect
import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.routing import APIRoute

import live_market_plane as lmp
import live_price_rows
import server
from app.market_data.schwab.streaming.live_ui import Asked
from calc.order_flow import FlowInput, compute_book_microstructure
from instrument_identity import ticker_storage_key
from numeric_contract import count_text, dollars_text, strike_text
from option_contract import read_chain
from push import chain as push_chain
from push import expiries as push_expiries
from push import strike_bars as push_strike_bars
from push import strikes as push_strikes
from push import surface as push_surface
from push import verdict as push_verdict
from push.asked import PanelAsk
from state import level_store
from stream_spine import verbatim_msg
from tests.feed_live_helper import (
    daemon_status,
    levels_of,
    mark_feed_down,
    mark_feed_live,
    publish_capture,
    pushed,
    stream_leg,
    surface_of,
)
from tests.real_chains import CRWD, SPY_CLOSE, SPY_PRINT_A_STRIKE_AWAY
from tests.shared_helpers import et_ts, expiration_of
from time_et import ET, et_date

_QUOTE = json.loads(
    (Path(__file__).resolve().parent / "fixtures" / "real_crwd_quote_2026_10_07.json").read_text(
        encoding="utf-8"
    )
)

_CONTRACTS = [dict(ct) for ct in CRWD.chain]
TK = ticker_storage_key(CRWD.ticker)
EXPIRY = CRWD.chain[0]["expirationDate"]  # 2026-10-16, Schwab's expirationDate as sent
PUBLISHED = CRWD.spot  # Schwab's price in the chain answer
LIVE = _QUOTE["content"]["LAST_PRICE"]  # Schwab's last trade, as the daemon received it
_AT = CRWD.now
#: the instant CRWD's panels are read: its capture's, 40 s after the daemon received its quote
_NOW = _AT.timestamp()
#: the instant SPY's panels are read: when the daemon received its print a strike away
_SPY_NOW = SPY_PRINT_A_STRIKE_AWAY["ts_recv"]
#: a per-strike panel's window as the page asks it: Auto, following the price
AUTO: PanelAsk = {"scope": "auto", "centre": None, "shift": 0, "expirationDate": None}


def _methods(route: APIRoute) -> set[str]:
    """Return the HTTP methods a route answers: every route the app serves declares them."""
    assert route.methods is not None, route.path
    return route.methods


def _symbol(leg: push_chain.ChainLeg) -> str:
    """Return a chain leg's contract symbol, said sent (every captured contract has one)."""
    symbol = leg.get("symbol")
    assert symbol is not None, leg
    return symbol


def _daemon(at: float, held_options=()):
    """Record the daemon's heartbeat at `at`, holding TK and `held_options`, and its price row.

    The price row for TK is made from Schwab's captured quote.
    """
    lmp.record_from_level_one_equity(TK, _QUOTE["content"], received_ts=_QUOTE["ts_recv"])
    lmp.record_feed_heartbeat(
        daemon_status(
            at,
            schwab_socket_open=True,
            held_symbols={"LEVELONE_EQUITIES": [TK], "LEVELONE_OPTIONS": list(held_options)},
        )
    )


def _publish(fetched_ts: float):
    """Publish the chain as the stored capture it is, at the price Schwab sent with it."""
    publish_capture(TK, _CONTRACTS, fetched_ts, PUBLISHED, _AT.date().isoformat(), _AT)


def _forget():
    with level_store._lock:
        level_store._levels.pop(TK, None)
    lmp._by_ticker.pop(TK, None)
    lmp.record_feed_heartbeat(daemon_status(_NOW, schwab_socket_open=True))
    mark_feed_down()


@pytest.fixture
def held():
    """CRWD's chain published at the price Schwab sent with it.

    The live price is Schwab's last trade.
    """
    _publish(_AT.timestamp())
    _daemon(_NOW)  # live when the routes read it
    try:
        yield levels_of(TK)
    finally:
        _forget()


#: a reader's parameters for every page panel (server.PAGE_PANELS)
ASKED: PanelAsk = {
    **AUTO,
    "cols": None,
    "expirationDate": EXPIRY,
    "tf": "1",
    "limit": 1500,
    "minutes": 60,
}
ASKED["venue"] = "NYSE_BOOK"


def test_every_panel_that_serves_a_price_serves_the_live_spot_and_no_other(held):
    """Every page panel, found from the app (no GET route answers a ticker).

    One producer of the price on every screen, period: the header's price row
    (live_price_rows), which the page draws wherever the price is shown, with its trade time and
    whether it is live. No page panel carries the price in any form: not as a number (`spot`),
    as the text its page prints (`spot_text`), its time (`spot_time_ct`, `spot_as_of_ts_utc`),
    its source or its mark (`spot_not_live_text`, `levels_mark`), nor the price the payload was
    computed at (operator 2026-11-12: "Yes, remove it"). The strikes panel, the heatmap, the
    chain and the vanna and charm bars mark the price's row by the served mark.
    """
    now = _NOW
    served, printed, instant, drawn = {}, {}, set(), {}
    for kind, panel in server.PAGE_PANELS.items():
        contract = next(iter(held.contracts_by_symbol))
        body = drawn[kind] = panel(Asked(TK, now, {**ASKED, "contract": contract}))
        if {"spot", "priced_at_spot"} & set(body):
            served[kind] = {"spot", "priced_at_spot"} & set(body)
        marks = {"spot_text", "spot_time_ct", "spot_not_live_text", "levels_mark"}
        if marks & set(body):
            printed[kind] = marks & set(body)
        if {"spot_as_of_ts_utc", "spot_source"} & set(body):
            instant.add(kind)
    assert "terrain" in drawn and "levels" in drawn and "confluence" in drawn
    assert served == {}
    # no panel prints the price, its time or its mark: the page draws them from the price row
    assert printed == {}
    # the heatmap, the chain and the bars are drawn, the price's row marked on their rows: no
    # key beside it
    assert drawn["surface"]["available"] and drawn["chain"]["available"] is True
    assert drawn["vanna"]["available"] and drawn["charm"]["available"]
    for kind in ("surface", "chain", "vanna", "charm"):
        assert not {"spot_source", "spot_strike"} & set(drawn[kind]), kind
    assert instant == set()
    routes = [r for r in server.app.routes if isinstance(r, APIRoute) and "GET" in _methods(r)]
    assert [r.path for r in routes if "ticker" in inspect.signature(r.endpoint).parameters] == []
    # the price the terrain's relations are at is the live price: the side of the flip, worked
    # out here from the live price and the served flip
    flip = drawn["terrain"]["gamma_flip"]
    assert flip is not None
    side = "ABOVE" if flip < LIVE else "BELOW" if flip > LIVE else "AT"
    assert drawn["terrain"]["flip_relation"] == side


def test_the_page_reads_no_route_only_its_socket():
    """Every value reaches the page on its one socket (docs/DATA_FLOW.md §1, AGENTS.md rule 4).

    The routes left read nothing the page draws: the page and its icon, the launcher's health
    and build (launch.py), and the operator's commands (an add or removal of a watchlist
    ticker, the flow panel's contract), whose answers are their results.
    """
    routes = {
        (method, r.path)
        for r in server.app.routes
        if isinstance(r, APIRoute)
        for method in _methods(r)
    }
    assert routes == {
        ("GET", "/"),
        ("GET", "/favicon.ico"),
        ("GET", "/api/health"),
        ("GET", "/api/build"),
        ("POST", "/api/watchlist"),
        ("DELETE", "/api/watchlist/{ticker}"),
        ("POST", "/api/flow-contract"),
    }


def test_chain_serves_this_expirys_net_gex_from_the_heatmaps_own_column(held):
    """Strike Detail's Net row: this expiry's column of the published surface, verbatim.

    Each ladder row carries the surface's cell at its strike; a strike the surface has no value
    for carries None (unknown), never 0.
    """
    surf = surface_of(held)
    col = [e["expirationDate"] for e in surf["expirations"]].index(EXPIRY)
    cells = {c["strikePrice"]: c["gex"][col] for c in surf["cells"]}
    assert any(v is not None for v in cells.values()), "the real chain yields net GEX cells"
    body = push_chain.chain(TK, _NOW, {"expirationDate": EXPIRY})
    assert body["ladder"] and "net_gex_by_strike" not in body
    for row in body["ladder"]:
        assert row["net_gex"] == cells.get(row["strikePrice"])
    # every surface value of this expiry reaches the ladder row at its strike
    shown = {r["strikePrice"]: r["net_gex"] for r in body["ladder"]}
    assert {k: v for k, v in cells.items() if v is not None and k in shown} == {
        k: v for k, v in shown.items() if v is not None
    }


def test_oi_and_volume_cells_carry_the_served_total(held):
    """The OI/Volume heatmap colours by the cell's served total.

    Schwab's call OI + put OI at the strike, read straight from the chain; the browser adds
    nothing.
    """
    surf = surface_of(held)
    col = [e["expirationDate"] for e in surf["expirations"]].index(EXPIRY)
    checked = 0
    for c in surf["cells"]:
        legs = {ct["putCall"]: ct for ct in _CONTRACTS if ct["strikePrice"] == c["strikePrice"]}
        if set(legs) != {"CALL", "PUT"}:
            continue
        oi, volume = c["oi"][col], c["strike_volume"][col]
        assert oi is not None and volume is not None, c["strikePrice"]  # the expiry lists both legs
        # Schwab's values as sent: a reported 0 is a real zero
        assert oi["total"] == legs["CALL"]["openInterest"] + legs["PUT"]["openInterest"]
        assert volume["total"] == legs["CALL"]["totalVolume"] + legs["PUT"]["totalVolume"]
        checked += 1
    assert checked > 50


def test_a_book_with_no_age_is_not_reported_fresh():
    """LIVE badges read book_stale: an unknown book age is unknown (None), never False (fresh)."""
    out = compute_book_microstructure(FlowInput(newest_book=None), now_ts=1_800_000_000.0)
    assert out["ages"]["book_age_sec"] is None and out["ages"]["book_stale"] is None


@pytest.mark.usefixtures("held")
def test_days_to_expiry_are_schwabs_as_sent():
    """The expiry dropdown's DTE: Schwab's daysToExpiration from the chain.

    Not the browser's clock (it counted days in UTC, a day off after 7 PM Central).
    """
    body = push_expiries.expiries(TK, _NOW)
    assert body["expiries"] == [EXPIRY]
    assert body["daysToExpiration"] == {EXPIRY: _CONTRACTS[0]["daysToExpiration"]}
    # the dropdown's texts are served (the page reformatted the date itself)
    # the instant's day in New York, MM/DD/YYYY
    day = datetime.fromisoformat(EXPIRY).astimezone(ZoneInfo("America/New_York"))
    assert body["expiries_text"] == {EXPIRY: day.strftime("%m/%d/%Y")}
    assert body["daysToExpiration_text"] == {EXPIRY: f"{_CONTRACTS[0]['daysToExpiration']:g}DTE"}


def test_with_no_published_levels_the_expiries_carry_the_levels_reason():
    body = push_expiries.expiries("ZZNOLEVELS", _NOW)
    assert (
        body["expiries"] is None  # unknown, never an empty list standing for it
        and body["reason"]
        == push_verdict.terrain_staleness(None, "ZZNOLEVELS", now=_NOW, levels_ts_utc=None)[
            "levels_stale_reason"
        ]
    )


#: the marks of a strike row as the screen names them (push.strike_rows.MARK_LABELS)
SPOT_MARK = {"kind": "spot", "label": "SPOT"}
CALL_MARK = {"kind": "call", "label": "Gamma Call"}
PUT_MARK = {"kind": "put", "label": "Gamma Put"}


def _strike_lists(body):
    """Every row the strikes panel serves: its GEX rows, each measure's and the labelled rows."""
    return [
        *body["today"],
        *(r for m in body["measures"].values() for r in m["rows"]),
        *(m["max_abs_row"] for m in body["measures"].values()),
        body["max_abs_row"],
    ]


def _spot_marked(body):
    """Return the strike every list of the strikes panel marks as the price's."""
    (strike,) = {r["strikePrice"] for r in _strike_lists(body) if SPOT_MARK in r["marks"]}
    return strike


def _spot_cell(body):
    """Return the strike the heatmap marks as the price's, by its cells' mark."""
    (strike,) = [c["strikePrice"] for c in body["cells"] if c["at_spot"]]
    return strike


def _spot_rung(body):
    """Return the strike the chain ladder marks as the price's, by its row's mark."""
    (strike,) = [r["strikePrice"] for r in body["ladder"] if r["at_spot"]]
    return strike


@pytest.mark.parametrize(
    "route",
    [
        lambda: _spot_rung(
            push_chain.chain(
                "SPY",
                _SPY_NOW,
                {"expirationDate": expiration_of(SPY_CLOSE.chain, "2026-10-22")},
            )
        ),
        lambda: _spot_cell(
            push_surface.gamma_surface(
                "SPY", _SPY_NOW, {**AUTO, "cols": None, "expirationDate": None}, requested=False
            )
        ),
        lambda: _spot_marked(push_strikes.strikes("SPY", _SPY_NOW, AUTO)),
    ],
    ids=["chain", "gamma-surface", "terrain-strikes"],
)
def test_the_spot_row_is_served(route):
    """The row every panel marks as spot: the listed strike nearest the live price, served.

    The strikes panel serves it as the mark of its row, the same strike in every list, the
    heatmap as the mark of its cells, and the chain ladder as the mark of its row.

    It was worked out in six places in the page. SPY's 2026-10-22 close capture, published at the
    price Schwab sent in it (764.04), and SPY's first print after it a strike away (16:39:03 ET,
    LAST_PRICE 773.1269, as the daemon received it): the row is the live price's strike.
    """
    print_ = SPY_PRINT_A_STRIKE_AWAY
    strikes = sorted({float(c["strikePrice"]) for c in SPY_CLOSE.chain})
    live = min(strikes, key=lambda k: abs(k - print_["content"]["LAST_PRICE"]))
    assert live != min(strikes, key=lambda k: abs(k - SPY_CLOSE.spot))
    held = SPY_CLOSE
    publish_capture(
        "SPY", held.chain, held.now.timestamp(), held.spot, held.now.date().isoformat(), held.now
    )
    lmp.record_from_level_one_equity("SPY", print_["content"], received_ts=print_["ts_recv"])
    lmp.record_feed_heartbeat(
        daemon_status(
            _SPY_NOW, schwab_socket_open=True, held_symbols={"LEVELONE_EQUITIES": ["SPY"]}
        )
    )
    try:
        marked = route()
    finally:
        with level_store._lock:
            level_store._levels.pop("SPY", None)
        lmp._by_ticker.pop("SPY", None)
        lmp.record_feed_heartbeat(daemon_status(_SPY_NOW, schwab_socket_open=True))
        mark_feed_down()
    assert marked == live


def test_put_call_ratios_over_every_expiry_are_served(held):
    """With no expiry selected the Put/Call rows show the whole book, served.

    The page used to pick the first expiry in its list, an expired one on 2026-09-27.
    """
    assert held.snap.pcr_all is not None
    assert held.snap.pcr_all == held.snap.pcr_by_expiry[EXPIRY]  # one expiry: the same book


def test_heatmap_column_state_cell_age_and_front_expiry_are_served():
    """Column streaming status and a cell's time come from the server's own stream states.

    The front column is the nearest unexpired expiry. One call streaming (its update 2 s before the
    publication, carrying the gamma Schwab sent for it): the column is partly streaming and the
    cell's leg carries the time that update was received.
    """
    call = next(c for c in _CONTRACTS if c["putCall"] == "CALL" and c.get("gamma") is not None)
    sym = call["symbol"]
    _daemon(_AT.timestamp(), [sym])
    pushed(
        f"optquote.{sym}",
        verbatim_msg(
            key=sym,
            content={"key": sym, "GAMMA": call["gamma"]},
            src="schwab_options_l1",
            # Schwab sent it 2 s before `_AT`; it reached us 0.6 s later
            ts_recv=_AT.timestamp() - 1.4,
            timestamp=round((_AT.timestamp() - 2) * 1000),
        ),
    )
    try:
        _publish(_AT.timestamp() - 10)
        body = push_surface.gamma_surface_payload(
            TK, "all", None, 0, None, None, _AT, requested=False
        )
    finally:
        _forget()
    assert "cells" in body, body
    assert body["stream_by_expiry"][EXPIRY] == "partial"
    calls = [stream_leg(col, "call") for c in body["cells"] if (col := c["stream"][0])]
    sent = [leg["at"] for leg in calls if leg["at"] is not None]
    assert sent == [round((_AT.timestamp() - 2) * 1000) / 1000]  # Schwab's, to the millisecond
    assert [e["expirationDate"] for e in body["expirations"] if e["front"]] == [EXPIRY]


@pytest.mark.usefixtures("held")
def test_chain_flags_are_served():
    """ADJUSTED DELIVERABLE and duplicate contracts: served flags, not page rules."""
    body = push_chain.chain(TK, _NOW, {"expirationDate": EXPIRY})
    assert "duplicates_said" in body, body
    plain = [c["symbol"] for c in _CONTRACTS if len(c["optionDeliverablesList"]) == 1]
    on_plain = [
        r["series"]["nonStandard"]
        for r in body["ladder"]
        if {_symbol(leg) for leg in (r["call"], r["put"]) if leg} <= set(plain)
    ]
    assert plain and on_plain and True not in on_plain
    assert body["duplicates_said"] is None


def test_an_index_option_is_not_flagged_adjusted_only_schwabs_nonstandard_would_be():
    """An index option is not flagged adjusted; only Schwab's nonStandard would be.

    TICK-03 (2026-09-28 audit): the page's ADJUSTED DELIVERABLE flag was our own rule, which
    compared Schwab's deliverable symbol "$SPX" with the ticker stripped of its "$" -- so every
    $SPX and $VIX contract read adjusted, while Schwab's own nonStandard flag was false on all 43
    board tickers. The flag is Schwab's, as sent: real $SPX contracts
    (tests/fixtures/real_spx_chain_contracts_2026_09_28.json, nonStandard false) are not flagged.
    """
    contracts = _SPX["contracts"]
    body = _spx_chain(contracts)
    assert {c["nonStandard"] for c in contracts} == {False}
    served = [c for r in body["ladder"] for c in (r["call"], r["put"]) if c]
    assert len(served) == len(contracts)
    assert {r["series"]["nonStandard"] for r in body["ladder"]} == {False}


#: real $SPX contracts of 2026-10-16: at each of three strikes the AM-settled SPX listing and the
#: PM-settled SPXW one
_SPX = json.loads(
    (Path(__file__).parent / "fixtures" / "real_spx_chain_contracts_2026_09_28.json").read_text(
        encoding="utf-8"
    )
)


def _spx_chain(contracts):
    """Return the chain panel of 2026-10-16 after the levels are published from `contracts`."""
    at = datetime.fromtimestamp(_SPX["ts_utc"], ET)
    lmp.record_feed_heartbeat(
        daemon_status(
            _SPX["ts_utc"], schwab_socket_open=True, held_symbols={"LEVELONE_EQUITIES": ["$SPX"]}
        )
    )
    lmp.record_from_level_one_equity(
        "$SPX",
        {"LAST_PRICE": _SPX["spot"], "TRADE_TIME_MILLIS": int(_SPX["ts_utc"] * 1000)},
        received_ts=_SPX["ts_utc"],
    )
    try:
        server._publish_levels("$SPX", read_chain(contracts), _SPX["ts_utc"], now=at)
        asked: PanelAsk = {"expirationDate": expiration_of(contracts, "2026-10-16")}
        return push_chain.chain("$SPX", _SPX["ts_utc"], asked)
    finally:
        with level_store._lock:
            level_store._levels.pop("$SPX", None)
        lmp._by_ticker.pop("$SPX", None)
        mark_feed_down()


def _et_day(ms):
    return et_date(ms / 1000).isoformat()


def test_each_ladder_row_serves_its_listings_contract_fields_once():
    """Structures reads one served value per field, on every ladder row.

    The page read the call's fields, else the put's, and drew a strike's first row alone, so the
    SPXW listing at a strike also listed as SPX (PM-settled, its last trading day the 16th, not
    the 15th) was never shown. Each row now carries its legs' shared fields, as Schwab sent them.
    """
    body = _spx_chain(_SPX["contracts"])
    want = {}
    for c in _SPX["contracts"]:
        want.setdefault(c["strikePrice"], []).append(
            {
                "multiplier": c["multiplier"],
                "settlementType": c["settlementType"],
                "exerciseType": c["exerciseType"],
                "expirationType": c["expirationType"],
                "nonStandard": c["nonStandard"],
                "pennyPilot": c["pennyPilot"],
                "last_trading_day_et": _et_day(c["lastTradingDay"]),
            }
        )
    got = {}
    for r in body["ladder"]:
        got.setdefault(r["strikePrice"], []).append(r["series"])
    # each strike's two listings, a call and a put each, the two legs of a row sharing every field
    assert {k: v[::2] for k, v in want.items()} == got
    assert {k: v[::2] == v[1::2] for k, v in want.items()} == dict.fromkeys(want, True)
    assert [(s["settlementType"], s["last_trading_day_et"]) for s in got[7690.0]] == [
        ("A", "2026-10-15"),
        ("P", "2026-10-16"),
    ]


def test_a_field_a_rows_call_and_put_differ_on_is_unknown_not_one_legs():
    """INDUCED: Schwab has not sent a call and a put of one listing that differ.

    SPXW's 7690 put is sent here with SPX's AM settlement: the row's settlement is "-", never the
    call's; its other fields, which both legs share, stand.
    """
    put = "SPXW  261016P07690000"
    contracts = [
        dict(c, settlementType="A") if c["symbol"] == put else c for c in _SPX["contracts"]
    ]
    body = _spx_chain(contracts)
    (row,) = [r for r in body["ladder"] if r["put"] and _symbol(r["put"]) == put]
    assert row["series"]["settlementType"] is None
    assert row["series"]["last_trading_day_et"] == "2026-10-16"
    assert row["series"]["multiplier"] == 100.0


def test_the_largest_gex_strike_is_served(held):
    rows = held.snap.per_strike["gex"]
    body = push_strikes.strikes(TK, _NOW, AUTO)
    assert "today" in body, body
    top = max(rows, key=lambda r: abs(r.value))
    # the row by name, with its net GEX and volume as the screen shows them, and its marks
    assert body["max_abs_row"] == {
        "strikePrice": top.strikePrice,
        "strikePrice_text": strike_text(top.strikePrice),
        "value": top.value,
        "strike_volume": top.strike_volume,
        "text": dollars_text(top.value),
        "strike_volume_text": count_text(top.strike_volume),
        "marks": _marks_at(top.strikePrice, held.snap, [r.strikePrice for r in rows]),
    }


def _marks_at(strike, snap, listed):
    """Work out the marks a row at `strike` carries: the live price's, then the walls."""
    at = {
        "spot": min(listed, key=lambda k: abs(k - LIVE)),
        "call": snap.call_wall,
        "put": snap.put_wall,
    }
    named = {"spot": SPOT_MARK, "call": CALL_MARK, "put": PUT_MARK}
    return [named[kind] for kind, k in at.items() if k == strike]


def test_every_strike_row_serves_its_marks_and_the_page_compares_none(held):
    """Each row of every list is served with its marks: the strike at the live price and the walls.

    The Trade Desk compared each row's strike with the terrain panel's walls and the strikes
    panel's spot strike to choose its tags and row classes, and GEX by Strike, Vanna and Charm
    compared theirs with the spot strike (AGENTS.md rule 4). Every strike of CRWD's chain (the
    All window): today's GEX rows, the DEX and OI rows and the labelled rows carry the
    published levels' walls and the live price's strike (269.395 -> 270); Vanna's and Charm's
    rows the live price's strike of their own rows.
    """
    snap = held.snap
    assert snap.call_wall is not None and snap.put_wall is not None
    listed = [r.strikePrice for r in snap.per_strike["gex"]]
    at = _QUOTE["ts_recv"]  # the marks are of the levels and the price, at any instant
    body = push_strikes.strikes(TK, at, {**AUTO, "scope": "all"})
    assert "today" in body, body
    rows = _strike_lists(body)
    for r in rows:
        assert r["marks"] == _marks_at(r["strikePrice"], snap, listed), r["strikePrice"]
    marked = [m for r in body["today"] for m in r["marks"]]
    assert sorted(m["kind"] for m in marked) == ["call", "put", "spot"]
    assert "spot_strike" not in body  # its one reading is the row's mark
    for key in push_strike_bars.STRIKE_BAR_METHODS:
        bars = push_strike_bars.strike_bars(key, TK, at, {**AUTO, "scope": "all"})
        assert "rows" in bars, bars
        own = [r["strikePrice"] for r in bars["rows"]]
        spot = min(own, key=lambda k: abs(k - LIVE))
        assert [r["strikePrice"] for r in bars["rows"] if r["marks"]] == [spot], key
        assert all(r["marks"] in ([], [SPOT_MARK]) for r in bars["rows"]), key
        assert "spot_strike" not in bars, key


def test_at_any_hour_the_price_is_schwabs_last_trade_with_schwabs_trade_time():
    """Sunday 2026-09-27: the daemon held SPY's last trade (Friday 18:59:59 CT).

    It is replayed as it captured it (stream_quotes_raw). Operator, 2026-10-01: "From Schwab's
    mouth to our UI's ears. Period." -- no live/closed verdict by our clock: the row serves
    Schwab's last price as the spot with Schwab's trade time, and every consumer reads it.
    """
    sunday = et_ts("2026-09-27T12:00:00")
    mark_feed_live("SPY", now=sunday)
    lmp.record_from_level_one_equity(
        "SPY", {"LAST_PRICE": 772.04, "TRADE_TIME_MILLIS": 1790380799830}, received_ts=sunday
    )
    row = live_price_rows.price_row("SPY", sunday)  # the daemon's one row
    try:
        spot = server.resolve_spot("SPY", now=sunday)
    finally:
        lmp._by_ticker.pop("SPY", None)
    assert (row["LAST_PRICE"], row["LAST_PRICE_text"], row["TRADE_TIME_MILLIS_text"]) == (
        772.04,
        "772.04",
        "Fri 09/25 06:59 PM CT",
    )
    assert "spot_state" not in row and "closed_last" not in row
    assert spot == (772.04, server.SPOT_SOURCE_PLANE, 1790380799.83)
