"""The Options Book: each contract's resting book and volume, their summary and the options lean.

Real data, read-only from production data/ed.db on 2026-11-20
(tests/fixtures/real_spy_option_book_2026_11_19.json.gz, its source named in the file): SPY's
/chains answer for the 2026-11-19 expiry received 10:00:50 ET; at 10:01:50 ET, each contract's
newest OPTIONS_BOOK message of the 120 s before and newest LEVELONE_OPTIONS message carrying
TOTAL_VOLUME of the 600 s before, SPY's newest LEVELONE_EQUITIES message with LAST_PRICE and
Schwab's /markets answer of the day. The chain is published by the one levels producer, each message
goes through the console's own intake, and the panel is read at 10:01:50 ET. STAND-IN (named): the
daemon's status, holding SPY, each contract a message was stored for, on its service.

Every expected value is worked out here from the raw messages: each contract's resting bid and
ask (every level's TOTAL_VOLUME summed) and its volume, the summary's totals and shares, the three
readings, their average and its zone.

Regenerate the browser tests' file (tests/e2e/fixtures/option_book_spy.json):
  python -c "import tests.conftest, tests.test_option_book_v1 as t; t.write_option_book_panels()"
"""

from __future__ import annotations

import gzip
import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import pytest

import app.options.order_flow.state as ofls
import live_market_plane as lmp
import server
import time_et
from calc.option_book import ZONES, lean, split
from calc.order_flow import STATE_WORDS
from feed.schwab_client import flatten_chain_contracts
from option_contract import read_chain
from push import confluence as push_confluence
from push import option_book as push_option_book
from push import strike_rows
from push.asked import PanelAsk
from push.option_book import OptionBookPanel
from state import level_store
from stream_spine import book_msg, verbatim_msg
from tests.feed_live_helper import (
    ROUND_SEC,
    daemon_status,
    forget_streamed,
    levels_of,
    mark_feed_down,
    pushed,
)
from tests.shared_helpers import counted, decimals, signed
from tests.test_order_flow_book_payload_v1 import _same

_FX = Path(__file__).resolve().parent / "fixtures" / "real_spy_option_book_2026_11_19.json.gz"
_E2E = Path(__file__).resolve().parent / "e2e" / "fixtures" / "option_book_spy.json"
REAL = json.loads(gzip.decompress(_FX.read_bytes()))
TK = REAL["ticker"]
AT = REAL["at"]
#: the windows the page asks: Auto and Wider, following the price, at the front expiry
AUTO: PanelAsk = {"scope": "auto", "centre": None, "shift": 0, "expirationDate": None}
WIDER: PanelAsk = {**AUTO, "scope": "wider"}
#: how long after AT the panel is read again with nothing renewed (INDUCED): ten minutes, past
#: two of the daemon's chain rounds, so the levels read STALE
LATER = 600.0
#: each contract's newest stored book and option quote, as Schwab sent them
BOOKS = {b["key"]: b["content"] for b in REAL["books"]}
QUOTES = {q["key"]: q["content"] for q in REAL["option_quotes"]}
#: the chain's contracts as Schwab listed them
LISTED = flatten_chain_contracts(REAL["chain"]["answer"])


def _clear() -> None:
    with level_store._lock:
        level_store._levels.pop(TK, None)
    server._gamma_surface_seq.pop(TK, None)
    lmp._by_ticker.pop(TK, None)
    mark_feed_down()
    ofls.clear_all_live_state()
    forget_streamed()  # the bus's records, which the stream state reads: none left for the next


@contextmanager
def held(
    *,
    books_held: bool = True,
    books: list[dict] = REAL["books"],
    priced: bool = True,
    listed: list[dict] = LISTED,
) -> Iterator[None]:
    """SPY's chain published and its messages taken in, as the console holds them at AT.

    `books_held` False: the daemon's status holds no contract on OPTIONS_BOOK (the books stand,
    not live). `books`: the OPTIONS_BOOK messages taken in (none: no book is held). `priced`
    False: SPY's price message is not taken in (no live price is held). `listed`: the chain's
    contracts as published.
    """
    sessions = time_et.HELD.sessions
    time_et.HELD.sessions = {}  # the day's own answer, whatever else a test run holds
    _clear()
    try:
        time_et.record_markets(REAL["markets"]["body"])
        if priced:
            lmp.record_from_level_one_equity(
                TK, REAL["equity"]["content"], received_ts=REAL["equity"]["ts_recv"]
            )
        lmp.record_feed_heartbeat(
            daemon_status(
                AT,
                schwab_socket_open=True,
                held_symbols={
                    "LEVELONE_EQUITIES": [TK],
                    "LEVELONE_OPTIONS": sorted(QUOTES),
                    "OPTIONS_BOOK": sorted(BOOKS) if books_held else [],
                },
                chain_round_sec=ROUND_SEC,
            )
        )
        for b in books:
            pushed(
                f"book.{b['key']}",
                book_msg(
                    key=b["key"],
                    service="OPTIONS_BOOK",
                    content=b["content"],
                    src="schwab_book",
                    ts_recv=b["ts_recv"],
                ),
            )
        for q in REAL["option_quotes"]:
            pushed(
                f"optquote.{q['key']}",
                verbatim_msg(
                    key=q["key"],
                    content=q["content"],
                    src="schwab_options_l1",
                    ts_recv=q["ts_recv"],
                ),
            )
        # the chain as the sweep delivers it, with Schwab's underlyingPrice in its answer
        chain = REAL["chain"]
        server._publish_levels(
            TK,
            read_chain(listed),
            chain["ts_recv"],
            chain_spot=(chain["answer"]["underlyingPrice"], chain["ts_recv"]),
            now=datetime.fromtimestamp(AT, time_et.ET),
        )
        yield
    finally:
        _clear()
        time_et.HELD.sessions = sessions


def build_option_book_panels() -> dict:
    """Return the `option_book` panel as sent on the socket, in each state the browser tests draw.

    At AT in the Auto and the Wider window: the Options Book subview and the Trade Desk card ask
    it at the front expiry. INDUCED on the same captures: the Auto window read LATER seconds on
    with no chain, book or heartbeat since (`stale`), read at AT with no live price held
    (`no_price`), and read at AT with no book taken in (`no_book`).
    """
    with held():
        panels = {
            "auto": push_option_book.option_book(TK, AT, AUTO),
            "wider": push_option_book.option_book(TK, AT, WIDER),
            "stale": push_option_book.option_book(TK, AT + LATER, AUTO),
        }
    with held(priced=False):
        panels["no_price"] = push_option_book.option_book(TK, AT, AUTO)
    with held(books=[]):
        panels["no_book"] = push_option_book.option_book(TK, AT, AUTO)
    return json.loads(json.dumps(panels))


def write_option_book_panels() -> None:
    """Regeneration utility (never called by a test), then Prettier, which sets a JSON's layout."""
    _E2E.write_text(
        json.dumps(build_option_book_panels(), indent=2) + "\n",
        encoding="utf-8",
    )


def _resting(symbol: str, side: str) -> float:
    """Sum a contract's resting size on `side` ("BIDS", "ASKS"): its book's levels' TOTAL_VOLUME."""
    return float(sum(level["TOTAL_VOLUME"] for level in BOOKS[symbol][side]))


def _volume(symbol: str) -> float:
    """Return a contract's volume today: its newest streamed TOTAL_VOLUME, else its chain's."""
    if symbol in QUOTES:
        return float(QUOTES[symbol]["TOTAL_VOLUME"])
    return float(next(c["totalVolume"] for c in LISTED if c["symbol"] == symbol))


def _tilt(a: float, b: float) -> float:
    return (a - b) / (a + b)


def test_the_browser_tests_option_book_is_the_producers_own():
    fixture = json.loads(_E2E.read_text(encoding="utf-8"))
    assert _same(fixture, build_option_book_panels()), (
        "the browser tests' file drifted from the server; regenerate with "
        "write_option_book_panels()"
    )


def test_each_contract_shows_its_book_summed_and_its_volume_as_sent():
    """Every contract shown: resting bid and ask, each its book's levels summed; volume as sent."""
    panel = build_option_book_panels()["wider"]
    shown = [x for r in panel["rows"] for x in (r["call"], r["put"]) if x is not None]
    booked = [x for x in shown if x["symbol"] in BOOKS]
    assert len(booked) == 24  # every contract Schwab streamed a book for: 731 to 742, both sides
    for x in booked:
        assert (x["resting_bid"], x["resting_ask"]) == (
            _resting(x["symbol"], "BIDS"),
            _resting(x["symbol"], "ASKS"),
        )
        assert x["resting_bid_text"] == counted(x["resting_bid"]) and x["book_live"] is True
    for x in shown:
        assert x["TOTAL_VOLUME"] == _volume(x["symbol"])
        assert x["TOTAL_VOLUME_text"] == counted(_volume(x["symbol"]))


def _matrix_sent() -> dict:
    """Return SPY's matrix at AT at the front expiry, as it is sent on the socket."""
    at = datetime.fromtimestamp(AT, time_et.ET)
    return json.loads(json.dumps(push_confluence.confluence_payload(TK, None, at)))


def test_the_matrix_shows_each_strikes_resting_contracts_summed_from_the_raw_books():
    """The matrix's rows carry what rests on the option books at each strike, and score it.

    Each row's resting to buy is its call's and its put's raw bid levels summed, its resting to
    sell their ask levels; a strike with a contract Schwab sent no book for says why, never a
    part sum; they are shown, not scored: the hold score, in dollars of stock, names no book.
    """
    with held():
        got = _matrix_sent()
    assert got["available"] is True
    # the capture is one expiry's chain: a strike's contracts are its call and its put
    at = {
        row["strikePrice"]: [c["symbol"] for c in LISTED if c["strikePrice"] == row["strikePrice"]]
        for row in got["rows"]
    }
    known = 0
    for row in got["rows"]:
        symbols = at[row["strikePrice"]]
        assert symbols
        if all(s in BOOKS for s in symbols):
            known += 1
            bid = sum(_resting(s, "BIDS") for s in symbols)
            ask = sum(_resting(s, "ASKS") for s in symbols)
            assert (row["option_book_bid"], row["option_book_ask"]) == (bid, ask)
            assert row["option_book_reason"] is None
            assert row["option_book_hover"].startswith("every level of the call's and the put's")
            # shown, not scored: the hold score is in dollars of stock and names no book
            scored = row["hold_score_hover"]
            assert scored is None or "Option book" not in scored
        else:
            assert (row["option_book_bid"], row["option_book_ask"]) == (None, None)
            assert row["option_book_reason"] == push_confluence.NO_OPTION_BOOK
            assert row["option_book_hover"] is None
    assert known > 0
    # INDUCED: no book taken in: every strike says why, and the score names no book
    with held(books=[]):
        bare = _matrix_sent()
    for row in bare["rows"]:
        assert row["option_book_bid"] is None
        assert row["option_book_reason"] == push_confluence.NO_OPTION_BOOK
        hover = row["hold_score_hover"]
        assert hover is None or "Option book" not in hover


def test_a_contract_with_no_book_streamed_is_unknown_never_zero():
    """Wider's 23 strikes: those outside the books Schwab streamed show '-' and are not summed."""
    panel = build_option_book_panels()["wider"]
    unbooked = [r for r in panel["rows"] if r["call"]["symbol"] not in BOOKS]
    assert len(panel["rows"]) == 23 and unbooked
    for r in unbooked:
        assert r["summed"] is False
        call = r["call"]
        assert (call["resting_bid"], call["resting_bid_text"], call["book_live"]) == (
            None,
            None,
            None,
        )
        assert call["TOTAL_VOLUME"] is not None  # the volume is still Schwab's
    assert panel["book_summary"]["left_out_text"] == (
        f"{len(unbooked)} rows shown without a Schwab book on both sides: not summed"
    )


def test_the_summary_and_the_lean_are_the_books_worked_out_from_the_raw_messages():
    panel = build_option_book_panels()["auto"]
    rows = panel["rows"]
    # Auto: 11 strikes around 737, the listed strike nearest SPY's 736.695, marked; high to low
    assert [r["strikePrice"] for r in rows] == [float(k) for k in range(742, 731, -1)]
    assert [r["strikePrice"] for r in rows if r["marks"]] == [737.0]
    calls = [r["call"]["symbol"] for r in rows]
    puts = [r["put"]["symbol"] for r in rows]
    call_bid = sum(_resting(s, "BIDS") for s in calls)
    call_ask = sum(_resting(s, "ASKS") for s in calls)
    put_bid = sum(_resting(s, "BIDS") for s in puts)
    put_ask = sum(_resting(s, "ASKS") for s in puts)
    call_vol = sum(_volume(s) for s in calls)
    put_vol = sum(_volume(s) for s in puts)
    s = panel["book_summary"]
    assert (s["calls_bar"]["left"], s["calls_bar"]["right"]) == (call_bid, call_ask)
    assert (s["puts_bar"]["left"], s["puts_bar"]["right"]) == (put_bid, put_ask)
    assert (s["volume_bar"]["left"], s["volume_bar"]["right"]) == (call_vol, put_vol)
    assert s["calls_bar"]["left_share"] == pytest.approx(call_bid / (call_bid + call_ask))
    share = decimals(call_bid / (call_bid + call_ask), 0, 2)
    assert s["calls_bar"]["left_share_text"] == f"{share}%"
    assert (
        s["summed_text"] == "11 strikes 732–742: those whose call and put both have a Schwab book"
    )
    assert s["left_out_text"] is None
    c, p, v = _tilt(call_bid, call_ask), -_tilt(put_bid, put_ask), _tilt(call_vol, put_vol)
    got = panel["options_lean"]
    readings = (got["calls_reading"], got["puts_reading"], got["volume_reading"])
    assert readings == pytest.approx((c, p, v))
    value = (c + p + v) / 3
    assert got["lean_value"] == pytest.approx(value)
    assert got["lean_value_text"] == signed(value, 2)
    zone = next(i for i, top in enumerate((-0.6, -0.2, 0.2, 0.6, 1.0)) if value < top or i == 4)
    assert (got["zone_index"], got["zone"]) == (zone, ZONES[zone])
    assert got["needle_deg"] == pytest.approx(value * 90)
    assert panel["book_state"] == lmp.LIVE and panel["lean_zones"] == list(ZONES)
    # the dial's bounds, served: its ends and each zone's edge at the needle's angles, so the
    # needle lies on its own zone's arc (the page holds no cut of its own)
    bounds = panel["zone_bounds_deg"]
    assert bounds == pytest.approx([-90.0, -54.0, -18.0, 18.0, 54.0, 90.0])
    assert bounds[zone] <= got["needle_deg"] < bounds[zone + 1]


def _book(now: float, params: PanelAsk) -> OptionBookPanel:
    """Return the `option_book` panel at `now` in `params`'s window, with its rows."""
    panel = push_option_book.option_book(TK, now, params)
    assert "rows" in panel, panel
    return panel


def test_a_strike_listed_on_one_side_and_a_summary_of_one_strike():
    """INDUCED on the captures: the 737 put left out of the chain, and 736's books alone taken in.

    The 737 row shows its call and no put, for no put is listed there; the summary sums the one
    strike whose call and put both have a book, and says so in the singular.
    """
    put = next(c for c in LISTED if c["strikePrice"] == 737.0 and c["putCall"] == "PUT")
    at_736 = {c["symbol"] for c in LISTED if c["strikePrice"] == 736.0}
    with held(
        listed=[c for c in LISTED if c is not put],
        books=[b for b in REAL["books"] if b["key"] in at_736],
    ):
        panel = _book(AT, AUTO)
    row = next(r for r in panel["rows"] if r["strikePrice"] == 737.0)
    call = row["call"]
    assert row["put"] is None and call is not None and call["symbol"] in QUOTES
    assert panel["book_summary"]["summed_text"] == (
        "1 strike 736: those whose call and put both have a Schwab book"
    )


def test_books_that_stopped_stand_marked_not_live():
    """The daemon holds no contract on OPTIONS_BOOK: the last books stand, NOT LIVE, with why."""
    with held(books_held=False):
        panel = _book(AT, AUTO)
    legs = [x for r in panel["rows"] for x in (r["call"], r["put"])]
    shown = [x for x in legs if x is not None]
    assert shown == legs, "every row shows its call and its put"
    assert all(x["resting_bid"] is not None and x["book_live"] is False for x in shown)
    assert panel["book_state"] == lmp.NOT_LIVE
    assert panel["book_outage"] in {
        f"{x['symbol']} is not streamed on Schwab's options book" for x in shown
    }
    oldest = panel["book_oldest_text"]
    assert oldest is not None and oldest.startswith("oldest book ")
    # the books' mark (operator 2026-12-01): their state word, then the oldest book's time
    assert panel["book_state_text"] == f"NOT LIVE · {oldest}"


def test_with_no_book_taken_in_the_books_say_no_book_as_every_screen_does():
    """INDUCED: no OPTIONS_BOOK message taken in, so no contract shown has a book.

    The books' state is the word every screen says for a book not held (calc.order_flow
    STATE_WORDS, the stock book's too), with no reason and no time; every leg shows no book.
    """
    panel = build_option_book_panels()["no_book"]
    assert panel["book_state"] == STATE_WORDS["no_book"] == "NO BOOK"
    assert (panel["book_outage"], panel["book_oldest_text"]) == (None, None)
    assert panel["book_state_text"] == "NO BOOK"  # no book's time: the word alone
    assert panel["books_age_text"] is None
    legs = [x for r in panel["rows"] for x in (r["call"], r["put"]) if x is not None]
    assert legs and all(x["book_live"] is None and x["resting_bid"] is None for x in legs)
    assert panel["books_held_text"] == f"0 of {len(legs)} contracts shown have a Schwab book"


def test_a_chain_no_longer_delivered_stands_marked_stale_with_its_time_and_age():
    """INDUCED: the panel read LATER seconds on, with no chain, book or heartbeat since.

    Its volumes and its listing are the chain's, so the levels' verdict is served with them: the
    rows are the ones the live panel showed (the last values stand), the verdict says STALE with
    the levels' time (the newest Schwab put on what they priced), their age and why, and the
    books say their own state. The
    Book tab draws both (tests/e2e/console-options-book.spec.js).
    """
    panels = build_option_book_panels()
    live, stale = panels["auto"], panels["stale"]
    with held():  # the levels' time: the newest of Schwab's times on the values priced
        sent = levels_of(TK).levels_ts_utc
    assert sent is not None
    assert (live["levels_state"], live["levels_age_text"]) == (
        lmp.LIVE,
        time_et.age_text(AT - sent),
    )
    assert stale["levels_state"] == "STALE"
    assert stale["levels_time_ct"] == live["levels_time_ct"] == time_et.ct_label(sent)
    assert stale["levels_age_text"] == "10m"
    assert stale["levels_stale_reason"].startswith("levels are ")

    def stands(panel: dict) -> list:
        return [
            (
                r["strikePrice"],
                x["symbol"],
                x["resting_bid"],
                x["resting_ask"],
                x["TOTAL_VOLUME"],
            )
            for r in panel["rows"]
            for x in (r["call"], r["put"])
        ]

    assert stands(stale) == stands(live) and len(stands(live)) == 22
    assert stale["book_state"] == lmp.OFFLINE and live["book_state"] == lmp.LIVE
    assert all(x["book_live"] is False for r in stale["rows"] for x in (r["call"], r["put"]))
    # the oldest book's time stands and its age grows, the age served apart from the time, as
    # every as-of mark's, so the page drops it while its push is down (AGENTS.md rule 5)
    assert stale["book_oldest_text"] == live["book_oldest_text"]
    assert (live["books_age_text"], stale["books_age_text"]) == ("2s", "10m")
    assert stale["book_state_text"] == f"OFFLINE · {live['book_oldest_text']}"


def test_with_no_live_price_the_window_is_the_chains_middle_and_says_so():
    """INDUCED: SPY's price message not taken in, so no live price is held.

    The window cannot be around the price: it is the 11 strikes around the middle one of the 120
    Schwab listed, no row is marked as the price's, and the view says why. The Book tab draws
    that note (tests/e2e/console-options-book.spec.js).
    """
    panel = build_option_book_panels()["no_price"]
    listed = sorted({float(c["strikePrice"]) for c in LISTED})
    middle = listed[len(listed) // 2]
    assert len(listed) == 120 and middle == 740.0
    assert panel["view"] == {
        "centre": middle,
        "centre_text": "740",
        "note": strike_rows.WINDOW_NO_PRICE,
    }
    assert [r["strikePrice"] for r in panel["rows"]] == [middle + n for n in range(5, -6, -1)]
    assert not [r for r in panel["rows"] if r["marks"]]


def test_with_no_chain_held_the_panel_says_why():
    panel = push_option_book.option_book("ZZNOCHAIN", AT, AUTO)
    assert panel["available"] is False and panel["reason"]


def test_a_window_that_names_no_centre_is_said_never_drawn_around_the_price():
    """A request with no `centre` is not one whose centre is null (follow the price).

    The page sends `centre` with every window (ed-core.js windowParams). Without it the panel
    says which key the window does not name; with `centre` null it is Auto's 11 strikes around
    the price, as before.
    """
    with held():
        said = push_option_book.option_book(
            TK, AT, {"scope": "auto", "shift": 0, "expirationDate": None}
        )
        panel = push_option_book.option_book(TK, AT, AUTO)
    assert said == {"ticker": TK, "available": False, "reason": "the window names no centre"}
    assert panel["available"] is True and len(panel["rows"]) == 11


@pytest.mark.parametrize(
    ("lean_value", "zone"),
    [
        (-1.0, "Defensive"),
        (-0.8, "Defensive"),
        (-0.4, "Leaning defensive"),
        (0.0, "Neutral"),
        (0.4, "Leaning constructive"),
        (0.8, "Constructive"),
        (1.0, "Constructive"),
    ],
)
def test_the_zones_are_five_equal_fifths(lean_value, zone):
    """INDUCED: three equal readings, each `lean_value`, so their average is `lean_value`."""
    a, b = 1.0 + lean_value, 1.0 - lean_value
    got = lean(split(a, b), split(b, a), split(a, b))
    assert got.lean_value == pytest.approx(lean_value) and got.zone == zone


def test_a_reading_with_nothing_on_either_side_leaves_the_lean_unknown():
    """INDUCED: no put volume and no call volume traded: no volume reading, so no lean."""
    got = lean(split(10.0, 5.0), split(5.0, 10.0), split(0.0, 0.0))
    assert got.volume_reading is None and got.lean_value is None and got.zone is None
    assert got.calls_reading == pytest.approx(1 / 3) and got.puts_reading == pytest.approx(1 / 3)


def test_each_quote_and_book_of_a_contract_sends_the_option_book_again():
    """The panel is live: an option's quote or book (server.flow_changed) and new levels send it."""
    assert "option_book" in server.OPTION_PANELS
    assert "option_book" in server.FLOW_PANELS
    assert "option_book" in server.LEVELS_PANELS
