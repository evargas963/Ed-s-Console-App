"""The daemon's status is current at a time only when its stamp is not older than the live limit.

The limit is live_market_plane.daemon_status's. A stamp after that time is a later moment.

End to end through the real code: the daemon's status (record_feed_heartbeat), Schwab's SPY quote
through the daemon's plane and its price row (record_from_level_one_equity,
live_price_rows.price_row), the pushed option message (streaming._ingest_pushed), the levels
producer (server._publish_levels) and the heatmap route (push.surface.gamma_surface_payload).
Real data: SPY's 2026-11-20 chain captured 2026-09-30 15:31:57 ET
(tests/fixtures/real_spy_2026_11_20_chain_and_quotes.json, fetched at its capture), and
Schwab's LEVELONE_EQUITIES SPY quote and LEVELONE_OPTIONS message for one of the chain's
contracts received 2026-10-05 14:00 CT (tests/fixtures/real_stream_mix_2026_10_05_1400ct.json),
priced and judged a second after that message. The daemon's status is the console's own message,
built here in its shape (no status is captured).
"""

from __future__ import annotations

import json
import logging
import math
import threading
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Literal

import pytest

import app.options.order_flow.state as ofls
import app.options.order_flow.streaming as ofs
import live_market_plane as lmp
import live_price_rows
import server
import time_et
from option_contract import read_chain
from push import book as push_book
from push import desk as push_desk
from push import surface as push_surface
from state import level_store
from stream_spine import MessageBus
from tests.feed_live_helper import (
    daemon_status,
    legs_listing,
    levels_of,
    on_the_bus,
    quote_on_the_bus,
    repriced,
    stream_leg,
    surface_of,
)
from tests.page_on_socket import pages
from tests.real_chains import CRWD, TSLA
from time_et import ET

_FX = Path(__file__).resolve().parent / "fixtures"
_CAPTURE = json.loads(
    (_FX / "real_spy_2026_11_20_chain_and_quotes.json").read_text(encoding="utf-8")
)
_LISTED = {c["symbol"] for c in _CAPTURE["chain"]}
_MIX = json.loads((_FX / "real_stream_mix_2026_10_05_1400ct.json").read_text(encoding="utf-8"))[
    "messages"
]
_MSG = next(
    m
    for m in _MIX
    if m["service"] == "LEVELONE_OPTIONS"
    and m["content"]["key"] in _LISTED
    and {"GAMMA", "DELTA", "OPEN_INTEREST", "TOTAL_VOLUME"} & set(m["content"])
)
_QUOTE = next(
    m
    for m in _MIX
    if m["service"] == "LEVELONE_EQUITIES"
    and m["content"]["key"] == "SPY"
    and "LAST_PRICE" in m["content"]
)
SYM = _MSG["content"]["key"]
TK = server.ticker_storage_key("SPY")
_AT = _MSG["ts_recv"] + 1.0


@pytest.fixture(autouse=True)
def _clean():
    ofls.clear_all_live_state()
    yield
    ofls.clear_all_live_state()
    lmp._by_ticker.pop(TK, None)
    with level_store._lock:
        level_store._levels.pop(TK, None)


def _beat(ts: float, *, socket_open: bool = True, options: list[str] | None = None) -> None:
    lmp.record_feed_heartbeat(
        daemon_status(
            ts,
            schwab_socket_open=socket_open,
            held_symbols={
                "LEVELONE_EQUITIES": [TK],
                "LEVELONE_OPTIONS": [SYM] if options is None else options,
            },
        )
    )


def _states_when_the_status_was_sent(offset: float) -> list[str]:
    """Return the states of SYM's heatmap legs, SPY's chain priced and its heatmap served at `_AT`.

    The daemon's status is stamped `offset` seconds from `_AT` (negative: earlier).
    """
    return _leg_states(_heatmap(_priced_when_the_status_was_sent(offset)))


#: a cell's two sides, as its contracts and its stream legs name them
_SIDES: tuple[Literal["call"], Literal["put"]] = ("call", "put")


def _heatmap(at: datetime) -> push_surface.SurfacePanel:
    """Return TK's heatmap at `at`, every expiration, said to be a surface."""
    body = push_surface.gamma_surface_payload(TK, "all", None, 0, None, None, at, requested=False)
    assert body["available"] is True, body
    return body


def _stamped_in_force(at: float) -> float:
    """Return the time stamped on the daemon's status in force at `at`, said to be one."""
    status = lmp.daemon_status(at)
    assert status is not None, f"no status in force at {at}"
    return status["status_ts"]


def _leg_states(body: push_surface.SurfacePanel | level_store.GammaSurface) -> list[str]:
    """Return the states of SYM's legs on the heatmap `body`."""
    return [leg["state"] for leg in legs_listing(body, SYM)]


def _state_by_symbol(surface: level_store.GammaSurface) -> dict[str, str]:
    """Return each contract's stream state on `surface`, by its symbol."""
    return {
        s: stream_leg(col, side)["state"]
        for cell in surface["cells"]
        for col in cell["stream"]
        if col
        for side in _SIDES
        if side in col
        for s in stream_leg(col, side)["symbols"]
    }


def _priced_when_the_status_was_sent(offset: float) -> datetime:
    """SPY's chain priced at `_AT`, with SPY's quote and SYM's message taken in; return `_AT`.

    The daemon's status is stamped `offset` seconds from `_AT` (negative: earlier).
    """
    _beat(_AT + offset)
    lmp.record_from_level_one_equity(TK, _QUOTE["content"], received_ts=_QUOTE["ts_recv"])
    spot, _source, traded = server.resolve_spot(TK, now=_AT)
    _push()
    at = datetime.fromtimestamp(_AT, ET)
    server._publish_levels(
        TK,
        read_chain(_CAPTURE["chain"]),
        _CAPTURE["capture_ts_utc"],
        chain_spot=(spot, traded),
        now=at,
    )
    return at


@pytest.mark.parametrize("before", [0.001, 0.5, 2.9])
def test_a_status_stamped_before_the_time_judged_keeps_the_streamed_cell_live(before):
    assert _states_when_the_status_was_sent(-before) == ["live"]


@pytest.mark.parametrize("after", [0.001, 0.5, 2.9])
def test_a_status_stamped_after_the_time_judged_is_not_that_time(after):
    """A stamp after `_AT` is not `_AT`, and no status before it answers for `_AT`.

    The last price still stands, and the cell is not live.
    """
    states = _states_when_the_status_was_sent(after)
    assert lmp.daemon_status(_AT) is None
    assert states and "live" not in states


@pytest.mark.parametrize("after", [0.001, 0.5, 2.9])
def test_a_status_stamped_after_the_time_judged_leaves_the_one_before_it_in_force(after):
    """The status in force at `_AT` is the latest stamped at or before it (an as-of join).

    INDUCED: the daemon's next status lands after the instant a panel is stamped and before it is
    judged (the daemon beats every second; the panel is computed on another thread). The status
    stamped 0.5 s before `_AT` still answers for `_AT`: the streamed cell is live.
    """
    _beat(_AT - 0.5)
    assert _states_when_the_status_was_sent(after) == ["live"]
    assert _stamped_in_force(_AT) == _AT - 0.5


def test_every_time_within_the_live_limit_of_the_newest_status_finds_the_one_in_force():
    """Twenty statuses a second apart: each time judged finds the latest stamped at or before it.

    Every time from the newest status back to the live limit before it, and the one at the limit
    itself, which is no longer current.
    """
    for k in range(20):
        _beat(_AT - (19 - k))
    for back in (0.0, 0.4, 1.0, 1.7, 2.0, 2.99):
        at = _AT - back
        assert _stamped_in_force(at) == _AT - math.ceil(back)
    assert lmp.daemon_status(_AT + lmp.FEED_HEARTBEAT_MAX_AGE_SEC) is None


def test_a_status_that_arrives_late_answers_only_by_its_own_stamp():
    """INDUCED: the status stamped 0.5 s before `_AT` arrives after the one stamped `_AT`.

    Each time judged still finds the latest stamped at or before it.
    """
    _beat(_AT - 1.0)
    _beat(_AT)
    _beat(_AT - 0.5)
    assert _stamped_in_force(_AT) == _AT
    assert _stamped_in_force(_AT - 0.2) == _AT - 0.5
    assert _stamped_in_force(_AT - 0.7) == _AT - 1.0


def test_a_streamed_cell_is_not_live_after_its_own_option_close():
    """SPY's chain priced at `_AT` (2026-10-05, regular hours) with SYM streaming: legs live.

    Its legs are live. At 16:05 ET that day, after the stock options' 16:00 close, SPY's own
    option market (index-close options, 16:15 in Schwab's /markets answer) is still open: its
    legs stay live. At 16:20 it has closed, the feed up and the daemon still holding SYM: no
    leg reads live, and the heatmap's levels are STALE (the chain was fetched 2026-09-30, not
    after this close).
    """
    assert _states_when_the_status_was_sent(-0.5) == ["live"]

    def legs_at(hhmm: str) -> tuple[list[str], push_surface.SurfacePanel]:
        at = datetime.fromisoformat(f"2026-10-05T{hhmm}:00-04:00").timestamp()
        _beat(at - 0.5, options=[SYM])
        server.restamp_open_surfaces(at)
        body = _heatmap(datetime.fromtimestamp(at, ET))
        return _leg_states(body), body

    open_states, _ = legs_at("16:05")
    closed_states, body = legs_at("16:20")
    assert open_states == ["live"]
    assert closed_states and "live" not in closed_states
    assert body["levels_state"] == "STALE"


def test_the_desks_stale_levels_item_carries_the_levels_time():
    """At 16:20 ET SPY's levels are STALE (the chain fetched 2026-09-30, not after this close).

    The Desk's queue says so at the levels' time: the newest Schwab option value they hold, their
    producer's (state.level_store), the time the levels' verdict shows beside them
    (`levels_time_ct`); never an item with no time.
    """
    assert _states_when_the_status_was_sent(-0.5) == ["live"]
    at = datetime.fromisoformat("2026-10-05T16:20:00-04:00").timestamp()
    _beat(at - 0.5, options=[SYM])
    queue = push_desk.desk_events_payload(TK, "1", datetime.fromtimestamp(at, ET), 120)
    (stale,) = [it for it in queue["items"] if it["item_key"] == "ls"]
    published = level_store.published_levels(TK)
    assert published is not None
    assert stale["ts"] is not None, "never an item with no time"
    assert stale["ts"] == published.levels_ts_utc
    assert (
        time_et.ct_label(stale["ts"]) == _heatmap(datetime.fromtimestamp(at, ET))["levels_time_ct"]
    )


def _listed() -> None:
    """Publish SPY's captured chain, which lists SYM: an option's market is its chain's."""
    server._publish_levels(
        TK,
        read_chain(_CAPTURE["chain"]),
        _CAPTURE["capture_ts_utc"],
        now=datetime.fromtimestamp(_AT, ET),
    )


def test_a_status_sent_past_the_live_limit_is_not_current():
    _listed()
    _beat(_AT - lmp.FEED_HEARTBEAT_MAX_AGE_SEC)
    assert lmp.daemon_status(_AT) is None and not lmp.feed_live_for(SYM, "LEVELONE_OPTIONS", _AT)
    _beat(_AT - 1.0)
    assert lmp.feed_live_for(SYM, "LEVELONE_OPTIONS", _AT)


def test_the_levels_keep_every_contract_their_heatmap_names_read_once_as_published():
    """The beat's restamp reads the heatmap's contracts from the levels, never its cells again.

    CRWD's real chain, priced: the symbols kept with the published levels are exactly the
    contracts the heatmap's cells name (worked out here from the cells), so the restamp every
    second for every ticker walks no grid.
    """
    _priced_when_the_status_was_sent(-0.5)
    levels = levels_of(TK)
    named = {
        s
        for cell in surface_of(levels)["cells"]
        for pair in cell["contracts"]
        for s in pair["call"] + pair["put"]
    }
    assert named and levels.surface_symbols == named


def test_a_closed_socket_keeps_the_last_option_value_and_names_its_time():
    """Schwab's socket drops and the daemon's held set empties: the last streamed gamma stays.

    The cell is stale, and its tooltip carries Schwab's time and the age.
    """
    at = _priced_when_the_status_was_sent(-0.5)
    gex = [cell["gex"] for cell in surface_of(levels_of(TK))["cells"]]
    kept = ofls.streamed_values([SYM])
    _beat(_AT, socket_open=False, options=[])
    server.restamp_open_surfaces(_AT)
    body = _heatmap(at)
    cells = [
        col
        for cell in body["cells"]
        for col, pair in zip(cell["stream"], cell["contracts"])
        if col and SYM in pair["call"] + pair["put"]
    ]
    after = [cell["gex"] for cell in surface_of(levels_of(TK))["cells"]]
    assert kept and ofls.streamed_values([SYM]) == kept
    assert after == gex
    assert cells and all(col["state"] == "stale" for col in cells)
    title = cells[0]["tooltip"]
    assert title is not None, "a stale cell says why"
    assert title.startswith("this cell has stopped streaming")
    # the word and the time the value was last received; no age, which would be read hours
    # after the stamp that wrote it
    assert title.endswith(" CT")


def _et(day: str, hh: int, mm: int = 0) -> float:
    return datetime.fromisoformat(f"{day}T{hh:02d}:{mm:02d}:00").replace(tzinfo=ET).timestamp()


def _all_held(now: float, *tickers: str) -> None:
    """Return the daemon's status at `now`: the Schwab socket open, every service holding these."""
    lmp.record_feed_heartbeat(
        daemon_status(
            now,
            schwab_socket_open=True,
            held_symbols={
                "LEVELONE_EQUITIES": list(tickers),
                "NYSE_BOOK": list(tickers),
                "LEVELONE_OPTIONS": [SYM],
                "OPTIONS_BOOK": [SYM],
            },
        )
    )


@pytest.mark.parametrize(
    "at, equities, options, why",
    [
        (_et("2026-10-05", 5), False, False, "outside Schwab's market hours"),  # before its windows
        (_et("2026-10-05", 8), True, False, "outside Schwab's option market hours"),  # Pre-Market
        (_et("2026-10-05", 11), True, True, None),  # RTH
        (_et("2026-10-05", 17), True, False, "outside Schwab's option market hours"),  # After-Hours
        (_et("2026-10-03", 12), False, False, "outside Schwab's market hours"),  # Saturday
        (_et("2026-11-26", 12), False, False, "outside Schwab's market hours"),  # Thanksgiving
        (
            _et("2026-09-20", 11),
            False,
            False,
            "the market session is unknown",
        ),  # no /markets answer held
    ],
)
def test_a_value_is_live_only_while_its_market_trades(at, equities, options, why):
    """The daemon's socket is open and it holds SPY and SYM at every instant.

    Schwab's /markets answers captured 2026-10-07 say which days those are: a valid session is
    live, stock and option alike, and with none each names why not. SYM's market is its
    chain's, SPY's, published.
    """
    _listed()
    lmp.record_from_level_one_equity(TK, _QUOTE["content"], received_ts=_QUOTE["ts_recv"])
    _all_held(at, TK)
    assert lmp.feed_live_for(TK, "LEVELONE_EQUITIES", at) is equities
    assert lmp.feed_live_for(TK, "NYSE_BOOK", at) is equities
    assert lmp.feed_live_for(SYM, "LEVELONE_OPTIONS", at) is options  # an SPY option
    assert lmp.feed_live_for(SYM, "OPTIONS_BOOK", at) is options
    assert lmp.outage(TK, "LEVELONE_EQUITIES", at) == (None if equities else why)
    assert lmp.outage(SYM, "LEVELONE_OPTIONS", at) == (None if options else why)
    row = live_price_rows.price_row(TK, at)
    assert (row["feed_live"], row["feed_label"]) == (
        (True, "LIVE") if equities else (False, "NOT LIVE")
    )


def test_a_feed_down_in_a_trading_session_reads_offline():
    """Regular hours, the Schwab socket closed: not live, OFFLINE, and the feed is named."""
    at = _et("2026-10-07", 11)
    lmp.record_from_level_one_equity(TK, _QUOTE["content"], received_ts=_QUOTE["ts_recv"])
    _beat(at, socket_open=False)
    row = live_price_rows.price_row(TK, at)
    assert (row["feed_live"], row["feed_label"]) == (False, "OFFLINE")
    assert row["outage"] == "Schwab's stock quotes feed down during REGULAR"


def test_a_symbol_the_daemon_does_not_hold_reads_not_live_not_offline():
    """Regular hours, the Schwab socket open, SPY not held on LEVELONE_EQUITIES.

    The feed is up, so the header word is NOT LIVE, and the reason names the symbol, not a feed
    outage.
    """
    at = _et("2026-10-07", 11)
    lmp.record_from_level_one_equity(TK, _QUOTE["content"], received_ts=_QUOTE["ts_recv"])
    _all_held(at)
    row = live_price_rows.price_row(TK, at)
    assert (row["feed_live"], row["feed_label"]) == (False, "NOT LIVE")
    assert row["outage"] == f"{TK} is not streamed on Schwab's stock quotes"


_STATUS = json.loads((_FX / "real_security_status_2026_10_19.json").read_text(encoding="utf-8"))[
    "messages"
]


def test_a_symbol_schwab_marks_closed_is_not_live_in_an_open_session():
    """$SPX as Schwab streamed it 2026-10-19: SECURITY_STATUS Normal at the open, Closed at close.

    Normal at the 09:30 open, Closed at the 16:00 close. At 17:00 ET (After-Hours, the stock
    market still trading) $SPX is not live and says Schwab marks it Closed. NVDA, Closed with
    the evening's last trade, is not live at 03:00; Normal with the day's first trade (04:00), it
    is live at 04:30, before the 07:00 pre-market Schwab's /markets sent (operator 2026-11-11),
    and at 07:30, and is not live once the day's last window has ended.
    """
    spx_open, spx_close = (m for m in _STATUS if m["key"] == "$SPX")
    nvda_closed, nvda_normal = (
        next(m for m in _STATUS if m["key"] == "NVDA" and m["content"]["SECURITY_STATUS"] == s)
        for s in ("Closed", "Normal")
    )
    try:
        lmp.record_from_level_one_equity(
            "$SPX", spx_open["content"], received_ts=spx_open["ts_recv"]
        )
        at = _et("2026-10-19", 10)
        _all_held(at, "$SPX", "NVDA")
        assert lmp.feed_live_for("$SPX", "LEVELONE_EQUITIES", at) is True
        lmp.record_from_level_one_equity(
            "$SPX", spx_close["content"], received_ts=spx_close["ts_recv"]
        )
        at = _et("2026-10-19", 17)
        _all_held(at, "$SPX", "NVDA")
        assert lmp.feed_live_for("$SPX", "LEVELONE_EQUITIES", at) is False
        assert lmp.outage("$SPX", "LEVELONE_EQUITIES", at) == "Schwab marks SPX Closed"
        assert live_price_rows.price_row("$SPX", at)["feed_label"] == "NOT LIVE"
        # on the bus, as the daemon takes them: a symbol's record is its full refresh merged with
        # each change after it (the change alone carries no EXCHANGE_NAME)
        quote_on_the_bus(nvda_closed["content"], nvda_closed["ts_recv"])
        at = _et("2026-10-19", 3)
        _all_held(at, "$SPX", "NVDA")
        assert lmp.outage("NVDA", "LEVELONE_EQUITIES", at) == "outside Schwab's market hours"
        quote_on_the_bus(nvda_normal["content"], nvda_normal["ts_recv"])
        at = _et("2026-10-19", 4, 30)
        _all_held(at, "$SPX", "NVDA")
        assert lmp.outage("NVDA", "LEVELONE_EQUITIES", at) is None
        at = _et("2026-10-19", 7, 30)
        _all_held(at, "$SPX", "NVDA")
        assert lmp.feed_live_for("NVDA", "LEVELONE_EQUITIES", at) is True
        assert live_price_rows.price_row("NVDA", at)["feed_label"] == "LIVE"
        at = _et("2026-10-19", 20, 30)
        _all_held(at, "$SPX", "NVDA")
        assert lmp.outage("NVDA", "LEVELONE_EQUITIES", at) == "outside Schwab's market hours"
    finally:
        lmp._by_ticker.pop("$SPX", None)
        lmp._by_ticker.pop("NVDA", None)


def test_the_console_serves_the_daemons_verdict_on_a_price_schwab_marks_closed():
    """The daemon's plane holds Schwab's SECURITY_STATUS; the console reads its one price row.

    The console in the same program reads the daemon's one price row. At 17:00 ET on
    2026-10-19 (After-Hours, the feed up and holding $SPX) the row says NOT LIVE, "Schwab marks
    SPX Closed"; the price's state, the equity book's top and its book and the spot's reason
    (a row with no price: Schwab's -999 for LAST_PRICE) say the same. The page draws the
    price's mark from that row, which each beat carries: a page open on $SPX with no levels
    published is not told to read its levels again for it (the not-live refresh is the levels').
    """
    spx_close = next(
        m for m in _STATUS if m["key"] == "$SPX" and m["content"]["SECURITY_STATUS"] == "Closed"
    )
    at = _et("2026-10-19", 17)
    try:
        quote_on_the_bus(spx_close["content"], spx_close["ts_recv"])
        _all_held(at, "$SPX")
        row = live_price_rows.price_row("$SPX", at)
        assert (row["feed_label"], row["outage"]) == ("NOT LIVE", "Schwab marks SPX Closed")
        assert ofs.price_state("$SPX", at) == ("NOT LIVE", "Schwab marks SPX Closed")
        book = push_book.order_flow_microstructure("$SPX", "NYSE_BOOK", at)
        assert (book["top_feed_label"], book["top_outage"]) == (
            "NOT LIVE",
            "Schwab marks SPX Closed",
        )
        assert book["book_feed_label"] == "NOT LIVE"

        with pages() as served:
            page = served.open("$SPX", "levels")
            server.refresh_not_live_pages(at)
            assert served.told(page, 0.3) == set()
        quote_on_the_bus({"key": "$SPX", "LAST_PRICE": -999.0}, spx_close["ts_recv"])
        assert live_price_rows.price_row("$SPX", at)["LAST_PRICE"] is None
        assert server.resolve_spot("$SPX", now=at) == (None, "Schwab marks SPX Closed", None)
    finally:
        lmp._by_ticker.pop("$SPX", None)


def test_a_row_the_daemon_no_longer_holds_is_not_live_and_no_row_is_not_live():
    """Regular hours, the feed up.

    SPY's row said LIVE; the daemon then stops holding SPY. The console serves NOT LIVE with
    the reason, not the last row's LIVE. And before Schwab's first quote for a held symbol, the
    console serves the daemon's own row: the feed's word, LIVE, and no price ("-"), never a
    price of ours.
    """
    at = _et("2026-10-05", 11)
    lmp.record_from_level_one_equity(TK, _QUOTE["content"], received_ts=_QUOTE["ts_recv"])
    _all_held(at, TK)
    assert live_price_rows.price_row(TK, at)["feed_label"] == "LIVE"
    _all_held(at)  # SPY no longer held
    assert ofs.price_state(TK, at) == (
        "NOT LIVE",
        f"{TK} is not streamed on Schwab's stock quotes",
    )
    row = live_price_rows.price_row(TK, at)
    assert (row["feed_label"], row["outage"]) == (
        "NOT LIVE",
        f"{TK} is not streamed on Schwab's stock quotes",
    )
    _all_held(at, TK)
    lmp._by_ticker.pop(TK, None)  # held, no quote from Schwab yet
    assert ofs.price_state(TK, at) == ("LIVE", None)
    assert live_price_rows.price_row(TK, at)["LAST_PRICE"] is None
    assert live_price_rows.price_row(TK, at)["feed_label"] == "LIVE"
    assert server.resolve_spot(TK, now=at) == (None, server.SPOT_SOURCE_NONE, None)


def test_a_change_to_one_tickers_held_contracts_restamps_that_surface_alone():
    """CRWD and TSLA priced (their real 2026-10-07 chains): only CRWD's held contracts change.

    Only CRWD's heatmap is restamped (its stream state, its sequence). TSLA's levels, surface
    included, are the very records they were, and CRWD's levels keep everything but the stamp:
    nothing is repriced or rebuilt. The restamp had keyed on the whole held set, so any change
    restamped every surface (2026-11-09: 423 option-rule changes, each of one ticker's
    contracts).
    """
    names = (CRWD.ticker, TSLA.ticker)
    for chain in (CRWD, TSLA):
        at = chain.now.timestamp()
        server._publish_levels(
            chain.ticker, read_chain(chain.chain), at, chain_spot=(chain.spot, at), now=chain.now
        )
        surface_of(levels_of(chain.ticker))  # a page shows its heatmap: the grid is built
    crwd = [c["symbol"] for c in CRWD.chain]
    at = max(CRWD.now.timestamp(), TSLA.now.timestamp())

    def beat(options: list[str]) -> None:
        lmp.record_feed_heartbeat(
            daemon_status(at, schwab_socket_open=True, held_symbols={"LEVELONE_OPTIONS": options})
        )
        server.restamp_open_surfaces(at)

    try:
        beat(crwd[:1])
        before = {tk: levels_of(tk) for tk in names}
        beat(crwd[:2])
        after = {tk: levels_of(tk) for tk in names}
    finally:
        with level_store._lock:
            for tk in names:
                level_store._levels.pop(tk, None)
    assert after[TSLA.ticker] is before[TSLA.ticker], "the other surface is not restamped"
    old, new = before[CRWD.ticker], after[CRWD.ticker]
    assert new.gamma_surface is not old.gamma_surface, "the changed surface is restamped"
    assert surface_of(new)["surface_seq"] > surface_of(old)["surface_seq"]
    assert (new.snap, new.sent_chain, new.priced_chain) == (
        old.snap,
        old.sent_chain,
        old.priced_chain,
    )
    assert new.snap is old.snap and new.sent_chain is old.sent_chain, "nothing repriced or rebuilt"
    states = _state_by_symbol(surface_of(new))
    assert [states[s] for s in crwd[:2]] == ["pending", "pending"], "held, no tick yet"


def test_a_cell_says_one_stream_state_whichever_job_stamped_it_last():
    """CRWD priced (its real 2026-10-07 chain) while Schwab's socket is closed.

    The daemon's last beat holds every CRWD contract, none ticked. The pricing stamps the
    heatmap, then the beat's restamp stamps it again from the same beat: both read one set of
    held contracts and streamed values (server._stream_of), so each leg reads the same state from
    either, requested with no tick yet. The restamp had read the held set as empty with the
    socket closed and said "not streaming".
    """
    at = CRWD.now.timestamp()
    crwd = [c["symbol"] for c in CRWD.chain]
    lmp.record_feed_heartbeat(
        daemon_status(at, schwab_socket_open=False, held_symbols={"LEVELONE_OPTIONS": crwd})
    )

    def states() -> dict[str, str]:
        return _state_by_symbol(surface_of(levels_of(CRWD.ticker)))

    try:
        server._publish_levels(
            CRWD.ticker, read_chain(CRWD.chain), at, chain_spot=(CRWD.spot, at), now=CRWD.now
        )
        priced = states()
        levels = levels_of(CRWD.ticker)  # its grid kept with no beat's stamp: the restamp runs
        level_store.publish(CRWD.ticker, levels.restamped(replace(levels.surface, feed_stamp=None)))
        server.restamp_open_surfaces(at)
        restamped = states()
    finally:
        with level_store._lock:
            level_store._levels.pop(CRWD.ticker, None)
    assert priced and set(priced.values()) == {"pending"}
    assert restamped == priced


def _sym_states() -> list[str]:
    """Return the states of SYM's legs on SPY's published heatmap."""
    return _leg_states(surface_of(levels_of(TK)))


def _publish_chain(at: float) -> None:
    """SPY's chain delivered and priced at `at`, at the price row Schwab's quote made."""
    lmp.record_from_level_one_equity(TK, _QUOTE["content"], received_ts=_QUOTE["ts_recv"])
    spot, _source, traded = server.resolve_spot(TK, now=at)
    server._publish_levels(
        TK,
        read_chain(_CAPTURE["chain"]),
        _CAPTURE["capture_ts_utc"],
        chain_spot=(spot, traded),
        now=datetime.fromtimestamp(at, ET),
    )


def _push() -> None:
    """Schwab's LEVELONE_OPTIONS message for SYM, as the daemon pushes it to the console.

    STAND-IN: the 2026-10-05 recording kept no frame time; its receive time stands for Schwab's.
    """
    bus = MessageBus()
    ofls.bind_bus(bus.current)
    sent = round(_MSG["ts_recv"] * 1000)
    ofs._ingest_pushed(*on_the_bus(bus, "LEVELONE_OPTIONS", _MSG["content"], _MSG["ts_recv"], sent))


def test_the_reprice_a_push_queues_keeps_the_held_contracts_legs_live():
    """Schwab's push -> the console's feed -> the reprice it queues -> the heatmap: still live.

    SPY's chain priced at `_AT`, SYM held on the daemon's beat stamped after Schwab's message
    arrived (the daemon beats every second). The message reaches the console's feed
    (streaming._ingest_pushed, server._on_stream_tick as its tick callback) and queues SPY's
    reprice; the pricing job runs it at its own instant, `_AT`, as _price_waiting_chain does.
    Production's SPY heatmap read 33 of 33 cells "unavailable" (2026-11-09 15:10 CT) while the
    daemon held 375 SPY contracts, those cells' among them.
    """
    _beat(_AT - 0.5)
    _publish_chain(_AT)
    gate = threading.Event()
    server.chain_pricing.submit(gate.wait, 10)  # the job waits, as behind another ticker's
    ofs.FEED.on_tick = server._on_stream_tick
    try:
        with pages() as served:
            served.open(TK)  # a page shows SPY, so its ticks reprice it
            _push()
        with server._chains_waiting_lock:
            job = server._chains_waiting.pop(TK)
    finally:
        ofs.FEED.on_tick = None
        gate.set()
    server._price_chain(TK, *job, datetime.fromtimestamp(_AT, ET))
    assert job[0] == server.REPRICE
    states = _sym_states()
    assert states and set(states) == {"live"}
    assert repriced(levels_of(TK)) == [SYM]


def test_a_reprice_that_fails_is_logged_and_the_next_one_prices(caplog):
    """INDUCED: SPY's held chain carries an entry that is no contract, and the reprice fails.

    The pricing job logs the failure with its ticker and returns (server._price_chain): the
    levels published before stand, and once the held chain is SPY's own again the next reprice
    publishes. A failure the job let out would end the one pricing thread every ticker waits on.
    """
    _beat(_AT - 0.5)
    _publish_chain(_AT)
    good = levels_of(TK)
    bad = replace(good, sent_chain=[*good.sent_chain, "no contract"])
    level_store.publish(TK, bad)
    job = (server.REPRICE, None, None, (None, None))
    with caplog.at_level(logging.WARNING, logger="ed_server"):
        server._price_chain(TK, *job, datetime.fromtimestamp(_AT, ET))
    assert f"levels reprice failed for {TK}" in caplog.text
    assert level_store.published_levels(TK) is bad, "nothing published over it"
    level_store.publish(TK, good)
    server._price_chain(TK, *job, datetime.fromtimestamp(_AT + 1, ET))
    repriced_levels = levels_of(TK)
    assert repriced_levels is not good and repriced_levels.sent_chain == good.sent_chain


def test_levels_with_no_surface_are_passed_over_by_the_beats_restamp():
    """SPY's chain priced with no spot held: its levels hold no heatmap surface (no price).

    The beat's restamp leaves them as published, the same record, and keeps no stamp for SPY.
    """
    server._publish_levels(
        TK,
        read_chain(_CAPTURE["chain"]),
        _CAPTURE["capture_ts_utc"],
        now=datetime.fromtimestamp(_AT, ET),
    )
    levels = levels_of(TK)
    assert levels.gamma_surface is None
    server.restamp_open_surfaces(_AT)
    assert levels_of(TK) is levels
    assert levels.surface.feed_stamp is None


def test_the_beat_after_a_new_surface_stamps_it_whatever_beat_stamped_the_last():
    """A newly priced surface is stamped by the next beat, even one like the last restamp's.

    SPY's chain priced at `_AT` with SYM held and streamed: live, and the beat restamps it. The
    daemon drops SYM and the next chain is priced then: SYM is not live. The daemon holds SYM
    again on the next beat, the same holding the last restamp saw: SYM is live again.
    """
    _push()
    _beat(_AT - 0.5)
    _publish_chain(_AT)
    server.restamp_open_surfaces(_AT)
    assert set(_sym_states()) == {"live"}
    _beat(_AT + 0.2, options=[])
    _publish_chain(_AT + 0.3)
    assert "live" not in _sym_states()
    _beat(_AT + 0.5)
    server.restamp_open_surfaces(_AT + 0.6)
    states = _sym_states()
    assert states and set(states) == {"live"}


def test_a_restamp_that_waited_is_stamped_from_the_beat_of_the_instant_it_runs():
    """A restamp queued behind a pricing judges the feed when it runs, not when it was queued.

    SPY's chain is priced with SYM held and no tick landed. A beat queues the restamp while the
    pricing thread is busy with another ticker, and a later beat lands before it runs: SYM is
    pending (held, no tick yet), as that newest beat says, not a contract the daemon does not
    stream.
    """
    _publish_chain(_AT)
    _sym_states()  # a page shows its heatmap: the grid is built
    gate = threading.Event()
    server.chain_pricing.submit(gate.wait, 10)  # the pricing thread is busy, as with a ticker
    try:
        queued = time_et.now()
        _beat(queued)
        server.restamp_off_the_loop()
        while time_et.now() <= queued:  # the clock moves on while the restamp waits
            pass
        _beat(time_et.now())
    finally:
        gate.set()
    server.chain_pricing.submit(int).result(10)  # the restamp queued before this has run
    states = _sym_states()
    assert states and set(states) == {"pending"}
