"""Schwab -> the levels, the chain and every option contract: one served verdict each.

Each is judged by the ticker's own option market (docs/DATA_FLOW.md §2 D5).

Real data: TSLA's (stock options, whose market Schwab's /markets answer closes at 16:00 ET) and
SPY's 0DTE (index-close options, 16:15 ET) chains captured 2026-10-07, a date the held /markets
answers cover (tests/conftest.py), each published by the levels producer (server._publish_levels)
at the price Schwab's LEVELONE_EQUITIES quote at that capture gave (server.resolve_spot).
STAND-IN (named): each chain delivered at the instant a test names rather than its capture's, its
Schwab times moved so the newest is that instant (tests.real_chains.sent_at_moved), and the
daemon's status typed in its shape (none is captured).
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest

import live_market_plane as lmp
import server
from calibration.complete_chain_capture import CAPTURE_BASIS
from option_contract import read_chain
from push import contract as push_contract
from push import strikes as push_strikes
from push import terrain as push_terrain
from push import verdict as push_verdict
from state import capture_store, level_store
from tests.capture_store import store_capture
from tests.conftest import MARKETS_ANSWERS
from tests.feed_live_helper import ROUND_SEC, daemon_status, levels_of, mark_feed_down
from tests.page_on_socket import pages
from tests.real_chains import SPY_0DTE, TSLA, sent_at_moved
from time_et import ET, age_text, record_markets

_QUOTES = {
    q["ticker"]: q
    for q in json.loads(
        (
            Path(__file__).parent
            / "fixtures"
            / "real_spy_tsla_quotes_at_chain_capture_2026_10_07.json"
        ).read_text(encoding="utf-8")
    )["quotes"]
}


def _et(hh: int, mm: int = 0, day: str = "2026-10-07") -> datetime:
    return datetime.fromisoformat(f"{day}T{hh:02d}:{mm:02d}:00").replace(tzinfo=ET)


def _forget() -> None:
    """Forget what a restart forgets: levels, chain failures, the plane's rows, the captures."""
    capture_store.clear()
    with level_store._lock:
        for tk in ("TSLA", "SPY"):
            level_store._levels.pop(tk, None)
    for tk in ("TSLA", "SPY"):
        level_store.chain_priced(tk)
        lmp._by_ticker.pop(tk, None)
    mark_feed_down()


def _publish(tk: str, chain, delivered: datetime) -> None:
    """Publish `chain` by the levels producer as delivered at `delivered`.

    It is published at the price the daemon's price row gave from Schwab's quote at that
    chain's capture, the daemon reporting a round of the watchlist of 245 s (its log of
    2026-11-06, ROUND_SEC).
    """
    quote = _QUOTES[tk]
    lmp.record_from_level_one_equity(tk, quote["content"], received_ts=quote["ts_recv"])
    lmp.record_feed_heartbeat(
        daemon_status(
            quote["ts_recv"],
            schwab_socket_open=True,
            held_symbols={"LEVELONE_EQUITIES": [tk]},
            chain_round_sec=ROUND_SEC,
        )
    )
    spot, _source, traded = server.resolve_spot(tk, now=quote["ts_recv"])
    server._publish_levels(
        tk,
        read_chain(sent_at_moved(chain.chain, delivered.timestamp())),
        delivered.timestamp(),
        chain_spot=(spot, traded),
        now=delivered,
    )


@pytest.fixture
def published():
    _forget()
    yield _publish
    _forget()


@pytest.mark.parametrize(
    "tk, chain, delivered, at, state",
    [
        ("TSLA", TSLA, _et(13, 0), _et(13, 1), "LIVE"),  # its options open, the chain current
        (
            "TSLA",
            TSLA,
            _et(13, 0),
            _et(13, 30),
            "STALE",
        ),  # its options open, no chain for 30 minutes
        ("TSLA", TSLA, _et(16, 1), _et(16, 5), "CLOSE"),  # fetched after its own 16:00 close
        # its last chain, 10 minutes before its 16:00 close, was past two rounds (245 s): not
        # current at the close
        ("TSLA", TSLA, _et(15, 50), _et(16, 5), "STALE"),
        ("SPY", SPY_0DTE, _et(16, 4), _et(16, 5), "LIVE"),  # its options still open until 16:15
        ("SPY", SPY_0DTE, _et(16, 4), _et(16, 20), "STALE"),  # fetched before its own 16:15 close
        ("SPY", SPY_0DTE, _et(16, 16), _et(16, 20), "CLOSE"),
        ("SPY", SPY_0DTE, _et(16, 16, "2026-10-06"), _et(9, 31), "CLOSE"),  # the day's first round
        ("SPY", SPY_0DTE, _et(15, 59, "2026-10-06"), _et(9, 31), "STALE"),  # close never fetched
        (
            "SPY",
            SPY_0DTE,
            _et(16, 16, "2026-10-09"),
            _et(12, 0, "2026-10-10"),
            "CLOSE",
        ),  # Saturday: Friday's close
        (
            "SPY",
            SPY_0DTE,
            _et(16, 16),
            _et(12, 0, "2026-10-10"),
            "STALE",
        ),  # Saturday: Wednesday's, not Friday's
    ],
)
def test_the_levels_are_judged_by_the_tickers_own_option_market(
    published, tk, chain, delivered, at, state
):
    """The levels' one served word, judged by the ticker's own option market.

    LIVE while the ticker's own option market is open and its chain current, STALE when the
    chain is overdue or the close values were never fetched, CLOSE once its own market has
    closed and a chain fetched after that close stands.
    """
    published(tk, chain, delivered)
    body = push_terrain.terrain(tk, at.timestamp())
    assert body["levels_state"] == state
    assert body["levels_age_text"] == age_text(at.timestamp() - delivered.timestamp())
    assert body["levels_time_ct"] is not None
    # every as-of mark's phrase (operator 2026-12-01): the state word, then the time
    assert body["levels_state_text"] == f"{state} · {body['levels_time_ct']}"
    # the close's levels while the ticker's options trade say what they stand on; after its own
    # close they need no why
    if state == "CLOSE":
        why = push_verdict.ON_THE_LAST_CLOSE if at == _et(9, 31) else ""
        assert body["levels_stale_reason"] == why


@pytest.mark.parametrize(
    "round_sec, began, after, state, why",
    [
        (40.0, None, 80, "LIVE", ""),  # two rounds of 40 s: due by 80 s
        (
            40.0,
            None,
            81,
            "STALE",
            "levels are 81s old; the daemon's chain sweep has not delivered this ticker in two "
            "of its rounds (40s each)",
        ),  # no number of ours holds it LIVE to 180 s
        # the first round after a restart: a chain fetched since it began is live, however long
        # the round runs; one from before this run stands, not live, until its own arrives
        (None, -60, 300, "LIVE", ""),
        (
            None,
            60,
            30,
            "NOT LIVE",
            "this ticker's first chain since the daemon started has not arrived",
        ),
        (
            None,
            None,
            30,
            "NOT LIVE",
            "this ticker's first chain since the daemon started has not arrived",
        ),
    ],
)
def test_the_levels_are_due_by_two_of_the_daemons_rounds_and_nothing_of_ours(
    published, round_sec, began, after, state, why
):
    """A chain is due by two of the daemon's rounds; before its first, from the chain's arrival.

    Operator 2026-11-15: "yes remove the floor"; 2026-11-17: during any open session the levels
    are live once Schwab sends the chain, after hours the last balance stands. A chain is overdue
    past two of the daemon's reported rounds, however short. Before the daemon has reported a
    round, a chain fetched since its first round began (`began`, seconds from the delivery) is
    LIVE, and an older one is NOT LIVE. STAND-IN: the round.
    """
    delivered = _et(13, 0)
    published("TSLA", TSLA, delivered)
    lmp.record_feed_heartbeat(
        daemon_status(
            delivered.timestamp(),
            schwab_socket_open=True,
            chain_round_sec=round_sec,
            chains_began=None if began is None else delivered.timestamp() + began,
        )
    )
    body = push_terrain.terrain("TSLA", delivered.timestamp() + after)
    assert (body["levels_state"], body["levels_stale_reason"]) == (state, why)


def test_levels_overdue_with_every_chain_since_failed_say_the_failure(published):
    """Levels past two of the daemon's rounds whose ticker's chains have failed since say so.

    The failure is the daemon's answer for the ticker's chain, taken by the program's chain
    callback (server._on_chain), and it outranks the round: the reason is the levels' age and
    the failure, never that the sweep has not delivered the ticker.
    """
    delivered = _et(13, 0)
    published("TSLA", TSLA, delivered)
    lmp.record_feed_heartbeat(
        daemon_status(delivered.timestamp(), schwab_socket_open=True, chain_round_sec=40.0)
    )
    server._on_chain(
        "TSLA", None, delivered.timestamp() + 60, "full chain returned HTTP 400", None, False
    )
    body = push_terrain.terrain("TSLA", delivered.timestamp() + 81)
    assert (body["levels_state"], body["levels_stale_reason"]) == (
        "STALE",
        "levels are 81s old and every chain since has failed — "
        "chain fetch failed (full chain returned HTTP 400)",
    )


@pytest.mark.usefixtures("published")  # its forgetting, before and after
def test_live_levels_priced_with_no_price_say_why_the_strikes_have_no_row():
    """TSLA's captured chain delivered with no price held: its levels are LIVE, with no row.

    The strikes panel says why in a whole sentence, the levels' snapshot's own reason (no spot
    price); a live verdict gives no reason of its own, so nothing trails it.
    """
    delivered = _et(13, 0)
    lmp.record_feed_heartbeat(
        daemon_status(delivered.timestamp(), schwab_socket_open=True, chain_round_sec=40.0)
    )
    server._publish_levels(
        "TSLA",
        read_chain(TSLA.chain),
        delivered.timestamp(),
        chain_spot=(None, None),
        now=delivered,
    )
    body = push_strikes.terrain_strikes_payload(
        "TSLA", "auto", None, 0, None, delivered.timestamp() + 1
    )
    assert "today" in body, body  # Auto: answered with its rows, here none
    assert (body["levels_state"], body["today"], body["none_said"]) == (
        "LIVE",
        [],
        "no per-strike rows — no spot price",
    )


def test_in_schwabs_option_pre_market_the_levels_are_live_and_stand_through_the_gap(published):
    """Schwab's /markets answer of 2026-11-02 sends the options a preMarket, 07:30 to 09:25 ET.

    A chain delivered inside it is published and its levels are LIVE (operator 2026-11-12:
    "Yes, make them live"); in the gap before the 09:30 open a later chain replaces nothing and
    the levels read CLOSE; from 09:30 a chain is published again. Stock options' postMarket
    window (16:00 to 16:15) is part of TSLA's option day: its levels stay LIVE through it, and
    the last values computed in it stand after its 16:15 close.
    """
    fixtures = Path(__file__).parent / "fixtures"
    sent = json.loads((fixtures / "real_schwab_markets_2026_11_02.json").read_text("utf-8"))
    held = json.loads(MARKETS_ANSWERS.read_text(encoding="utf-8"))["answers"]["2026-11-02"]
    day = "2026-11-02"
    record_markets(sent["body"])
    try:
        published("SPY", SPY_0DTE, _et(16, 16, "2026-10-30"))
        before = push_terrain.terrain("SPY", _et(7, 29, day).timestamp())["levels_state"]
        published("SPY", SPY_0DTE, _et(8, 0, day))
        in_pre_market = levels_of("SPY").computed_ts_utc
        live = push_terrain.terrain("SPY", _et(8, 1, day).timestamp())["levels_state"]
        published("SPY", SPY_0DTE, _et(9, 27, day))
        in_gap = levels_of("SPY").computed_ts_utc
        gap = push_terrain.terrain("SPY", _et(9, 28, day).timestamp())["levels_state"]
        published("SPY", SPY_0DTE, _et(9, 31, day))
        at_open = levels_of("SPY").computed_ts_utc
        published("TSLA", TSLA, _et(16, 10, day))
        post_market = push_terrain.terrain("TSLA", _et(16, 11, day).timestamp())["levels_state"]
        published("TSLA", TSLA, _et(16, 16, day))
        published("TSLA", TSLA, _et(16, 20, day))
        after_close = levels_of("TSLA").computed_ts_utc
        closed = push_terrain.terrain("TSLA", _et(16, 21, day).timestamp())["levels_state"]
    finally:
        record_markets(json.loads(held["body"]))
    assert (before, live, gap, post_market, closed) == ("CLOSE", "LIVE", "CLOSE", "LIVE", "CLOSE")
    assert in_pre_market == _et(8, 0, day).timestamp(), "the pre-market chain is published"
    assert in_gap == _et(8, 0, day).timestamp(), "between the windows the levels stand"
    assert at_open == _et(9, 31, day).timestamp()
    assert after_close == _et(16, 10, day).timestamp(), "TSLA's post-market values stand"


def test_levels_with_no_markets_answer_held_are_not_live(published):
    """2026-09-20: no /markets answer held for that date, so the levels are not live."""
    published("TSLA", TSLA, _et(11, 0, "2026-09-20"))
    body = push_terrain.terrain("TSLA", _et(11, 1, "2026-09-20").timestamp())
    assert (body["levels_state"], body["levels_stale_reason"]) == (
        "NOT LIVE",
        "the market session is unknown",
    )


@pytest.mark.parametrize(
    "after, state, why",
    [
        (200, "LIVE", ""),
        (
            500,
            "STALE",
            "levels are 500s old; the daemon's chain sweep has not delivered this ticker in two "
            "of its rounds (245s each)",
        ),
    ],
)
def test_a_late_heartbeat_does_not_shorten_the_round_a_chain_is_judged_by(
    published, after, state, why
):
    """Production 2026-11-06 12:46 to 12:47 CT: META, NVDA and QQQ read STALE at 200 to 205 s.

    They read STALE at 200 to 205 s old, "the daemon reports no round of its sweep", while the
    daemon's last round of the watchlist had taken 245 s (its log): a heartbeat more than 3 s
    old was read as no round, and the limit fell to its 180 s floor. The round the daemon last
    reported stands while its beat is late; the chain is overdue only past two of them.
    """
    delivered = _et(13, 0)
    published("TSLA", TSLA, delivered)
    lmp.record_feed_heartbeat(
        daemon_status(delivered.timestamp(), schwab_socket_open=True, chain_round_sec=245.0)
    )
    body = push_terrain.terrain("TSLA", delivered.timestamp() + after)
    assert (body["levels_state"], body["levels_stale_reason"]) == (state, why)


@pytest.mark.parametrize(
    "tk, at, state, why",
    [
        ("TSLA", _et(15, 59), "LIVE", None),
        # Schwab's answer for 2026-10-07 sends the stock options no post-market (a day it sends
        # one: tests/test_option_live_by_its_market_v1.py)
        ("TSLA", _et(16, 5), "NOT LIVE", "outside Schwab's option market hours"),
        ("SPY", _et(16, 5), "LIVE", None),
        ("SPY", _et(16, 20), "NOT LIVE", "outside Schwab's option market hours"),
    ],
)
def test_the_flow_panel_judges_a_contract_by_the_option_market_of_the_chain_that_lists_it(
    published, tk, at, state, why
):
    """A contract of TSLA's or SPY's published chain is served by its ticker's option market.

    The contract is held on LEVELONE_OPTIONS and OPTIONS_BOOK, the feed up: the route
    (push.contract.options_microstructure) finds its ticker by the chain that lists it and serves it
    live by that ticker's own option market.
    """
    chain = {"TSLA": TSLA, "SPY": SPY_0DTE}[tk]
    published(tk, chain, _et(13, 0))
    sym = chain.chain[0]["symbol"]
    lmp.record_feed_heartbeat(
        daemon_status(
            at.timestamp(),
            schwab_socket_open=True,
            held_symbols={"LEVELONE_OPTIONS": [sym], "OPTIONS_BOOK": [sym]},
        )
    )
    body = push_contract.options_microstructure(sym, at.timestamp())
    assert (body["top_feed_label"], body["top_outage"]) == (state, why)
    assert body["streaming_plane"]["feed_health"]["l1"]["state"] == state


_SUNDAY = json.loads(
    (
        Path(__file__).parent
        / "fixtures"
        / "real_spy_2026_10_26_expiry_friday_close_and_sunday_chain.json"
    ).read_text(encoding="utf-8")
)


def test_on_a_closed_day_a_delivered_chain_keeps_the_close_counts_schwab_blanks():
    """Sunday 2026-10-25, a day Schwab's /markets answer says is closed.

    The daemon, restarted, fetches SPY's chain again (09:37 ET) and Schwab sends open interest
    0 for contracts Friday's 16:16 close had above 0. A closed day is outside every option
    market's window (time_et.option_market_open): Friday's close capture, taken after that
    close, is the balance until the next open, and Sunday's chain does not replace it. With no
    close values stored, Sunday's chain is the first after the close and is priced as Schwab sent
    it. STAND-IN (named): the chain's price is Friday's close capture's underlying price, not
    Schwab's LAST_PRICE with its trade time.
    """
    friday, sunday = _SUNDAY["friday_close"], _SUNDAY["sunday"]
    close_oi = {c["symbol"]: c["openInterest"] for c in friday["chain"]}
    blanked = [
        c["symbol"] for c in sunday["chain"] if c["openInterest"] == 0 and close_oi[c["symbol"]] > 0
    ]
    at = datetime.fromtimestamp(sunday["ts_utc"], ET)

    def publish_sunday():
        server._publish_levels(
            "SPY",
            read_chain(sunday["chain"]),
            sunday["ts_utc"],
            chain_spot=(friday["spot"], friday["ts_utc"]),
            now=at,
        )
        return levels_of("SPY")

    _forget()
    try:
        store_capture(
            server.get_db().db_path,
            ticker="SPY",
            expiry=_SUNDAY["expiry"],
            contracts=[dict(c) for c in friday["chain"]],
            spot=friday["spot"],
            completeness_basis=CAPTURE_BASIS,
            ts_utc=friday["ts_utc"],
        )
        balance = publish_sunday()
    finally:
        _forget()
        # the session's shared database keeps no SPY capture
        with closing(sqlite3.connect(server.get_db().db_path)) as db, db:
            db.execute(
                "DELETE FROM complete_chain_captures WHERE ticker = 'SPY' AND ts_utc = ?",
                (friday["ts_utc"],),
            )
    try:
        sent = {c.symbol: c for c in publish_sunday().priced_chain}
        same_day = push_terrain.terrain("SPY", at.timestamp())["same_day"]
    finally:
        _forget()
    priced = {c.symbol: c for c in balance.priced_chain}
    assert len(blanked) == 46
    assert balance.computed_ts_utc == friday["ts_utc"]
    assert {s: priced[s].openInterest for s in blanked} == {s: close_oi[s] for s in blanked}
    assert {s: sent[s].openInterest for s in blanked} == dict.fromkeys(blanked, 0)
    # no option market trades on Sunday, so there is no same-day close to reprice to: no 0DTE level
    # is made from the next expiry
    assert same_day and all(v is None for v in same_day.values()), same_day
    with closing(sqlite3.connect(server.get_db().db_path)) as db, db:
        assert db.execute(
            "SELECT COUNT(*) FROM complete_chain_captures WHERE ticker = 'SPY'"
        ).fetchone() == (0,)


def _told(tk: str, at: datetime) -> set:
    """Return what a page open on `tk` is told by the levels loop's minute.

    The minute is server.refresh_not_live_pages.
    """
    with pages() as served:
        page = served.open(tk, *server.PAGE_PANELS)
        server.refresh_not_live_pages(at.timestamp())
        return served.told(page, 0.3)


def test_a_page_is_told_to_read_again_only_while_its_price_or_its_levels_are_not_live(published):
    """TSLA's price live and its chain current: the page is not told.

    TSLA's price is live (its quote's receipt, the daemon holding it) and its chain current:
    the page is not told, each new price and chain tell it. The same chain at 15:58, then 16:05,
    after TSLA's own 16:00 option close: the 15:58 values stand as the close values (current at
    the close, within two of the daemon's rounds), the levels are CLOSE, so the page is told each
    minute and the close values' age keeps counting.
    """
    quote = _QUOTES["TSLA"]
    at = datetime.fromtimestamp(quote["ts_recv"], ET)
    published("TSLA", TSLA, at)
    assert push_terrain.terrain("TSLA", at.timestamp())["levels_state"] == "LIVE"
    assert _told("TSLA", at) == set()
    published("TSLA", TSLA, _et(15, 58))
    later = _et(16, 5)
    lmp.record_feed_heartbeat(
        daemon_status(
            later.timestamp(),
            schwab_socket_open=True,
            held_symbols={"LEVELONE_EQUITIES": ["TSLA"]},
            chain_round_sec=ROUND_SEC,
        )
    )
    assert push_terrain.terrain("TSLA", later.timestamp())["levels_state"] == "CLOSE"
    assert _told("TSLA", later) == set(server.LEVELS_PANELS)
