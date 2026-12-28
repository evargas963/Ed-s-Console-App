"""The Desk Liquidity card's order-imbalance readout, on Schwab's real books.

The readout is engine.book_readout, engine.readout_card and push.book.liquidity_readout.

Books: SPY's NYSE_BOOK and NASDAQ_BOOK as sent on 2026-09-25 at 10:30 ET, one of each
(tests/fixtures/real_spy_nyse_nasdaq_books.json), and every SPY NYSE_BOOK and NASDAQ_BOOK message
Schwab sent on 2026-11-02 from 10:00:00 to 10:02:30 ET, in receive order
(tests/fixtures/real_spy_books_2026_11_02.json, read from production's stream_capture.db), and the
two books held when the composite was first locked and first crossed after 10:00 ET that day
(tests/fixtures/real_spy_crossed_locked_books_2026_11_02.json, from the same database). The
price row is the daemon's own, built from SPY's real LEVELONE_EQUITIES messages of 2026-10-23
(tests/fixtures/real_spy_level_one_2026_10_23.json): a different day's quote, named here; the card
reads no field of it but the book's live verdict. STAND-IN (named): the daemon's status, its Schwab
socket open and holding SPY on both books; no status message is captured.

The Playwright fixtures the card's browser tests draw are this route's answers
(write_readout_e2e_fixtures), never hand written:
  python -c "import tests.conftest, tests.test_liquidity_readout_v1 as t
  t.write_readout_e2e_fixtures()"
"""

from __future__ import annotations

import functools
import json
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

import pytest

import app.options.order_flow.state as ofls
import live_market_plane as lmp
from app.options.order_flow import history
from calc import order_flow as e
from push import book as push_book
from stream_spine import book_msg
from tests.conftest import MARKETS_ANSWERS
from tests.feed_live_helper import daemon_status, mark_feed_down, pushed, quote_on_the_bus
from tests.shared_helpers import counted
from tests.test_order_flow_book_payload_v1 import _same
from time_et import age_text, auction, ct_label, record_markets

_FX = Path(__file__).resolve().parent / "fixtures"
_E2E = Path(__file__).resolve().parent / "e2e" / "fixtures"
_PAIR = json.loads((_FX / "real_spy_nyse_nasdaq_books.json").read_text(encoding="utf-8"))["books"]
_ROWS = json.loads((_FX / "real_spy_books_2026_11_02.json").read_text(encoding="utf-8"))["rows"]
#: the books held when the composite was first locked and first crossed after 10:00 ET, 2026-11-02
_TOUCHING = json.loads(
    (_FX / "real_spy_crossed_locked_books_2026_11_02.json").read_text(encoding="utf-8")
)
_CROSSED = _TOUCHING["CROSSED"]
#: 2026-11-02 10:02:30 ET, the end of the captured window: regular hours in Schwab's answer
_END = datetime.fromisoformat("2026-11-02T10:02:30-05:00").timestamp()
#: 2026-11-02 15:55 ET: inside the closing auction of a normal day
_CLOSE_AUCTION = datetime.fromisoformat("2026-11-02T15:55:00-05:00").timestamp()
_HELD = {"LEVELONE_EQUITIES": ["SPY"], "NYSE_BOOK": ["SPY"], "NASDAQ_BOOK": ["SPY"]}


def _readout(sent: dict) -> Mapping[str, e.Readout]:
    """engine.book_readout of each venue's book as Schwab sent it.

    `sent`: venue -> its message content, or None; each read by the one reader,
    State's read_book, as the console's intake reads it.
    """
    return e.book_readout({v: None if c is None else ofls.read_book(c, v) for v, c in sent.items()})


#: every venue with no book
_NO_BOOK = _readout(dict.fromkeys(e.BOOK_VENUES))
#: every venue with no end time: readout_card serves no value for it
_NO_END: dict[str, float | None] = dict.fromkeys(_NO_BOOK)


def _pair_readout() -> Mapping[str, e.Readout]:
    return _readout({v: b["content"] for v, b in _PAIR.items()})


def _replay(rows: list = _ROWS) -> tuple[Mapping[str, e.Readout], e.Points]:
    """Every captured 2026-11-02 book (or `rows`) through the readout.

    As the console's intake records it: the readout of the newest book of each venue at each
    receipt, at the newest of their BOOK_TIMEs (Schwab's, in seconds).
    """
    newest: dict = dict.fromkeys(e.BOOK_VENUES)
    points: list[tuple[float, Mapping[str, e.Readout]]] = []
    for _ts, svc, content in rows:
        newest[svc] = content
        sent = max(c["BOOK_TIME"] for c in newest.values() if c is not None) / 1000
        points.append((sent, _readout(newest)))
    return points[-1][1], points


def build_readout_payload(
    now: float = _END, feed_down: bool = False, rows=None, held_after: dict | None = None
) -> dict:
    """Build the route's payload for SPY at `now` after Schwab's books `rows`.

    `rows` is every captured book when None, each through the console's own intake: the daemon
    holding both books, then holding only the services `held_after` when given, or its
    connection ended (`feed_down`).
    """
    quotes = json.loads((_FX / "real_spy_level_one_2026_10_23.json").read_text(encoding="utf-8"))[
        "messages"
    ]
    ofls.clear_all_live_state()
    try:
        lmp.record_feed_heartbeat(daemon_status(now, schwab_socket_open=True, held_symbols=_HELD))
        for m in sorted(quotes, key=lambda m: m["ts_recv"]):
            quote_on_the_bus(m["content"], m["ts_recv"])
        for ts, svc, content in _ROWS if rows is None else rows:
            pushed(
                "book.SPY",
                book_msg(key="SPY", service=svc, content=content, src="schwab_book", ts_recv=ts),
            )
        if held_after is not None:
            lmp.record_feed_heartbeat(
                daemon_status(now, schwab_socket_open=True, held_symbols=held_after)
            )
        if feed_down:
            mark_feed_down()
        return json.loads(json.dumps(push_book.order_flow_microstructure("SPY", "NYSE_BOOK", now)))
    finally:
        lmp._by_ticker.pop("SPY", None)
        mark_feed_down()
        ofls.clear_all_live_state()


# ── one book: Top 1, Top 3 and Top 5, plain sums of Schwab's sizes ───────────────────────────


def _sent_sizes(content: dict, side: str) -> list[float]:
    """Return a side's level sizes (TOTAL_VOLUME) as Schwab sent them, best price first."""
    key = "BID_PRICE" if side == "BIDS" else "ASK_PRICE"
    levels = sorted(content[side], key=lambda lv: lv[key], reverse=side == "BIDS")
    return [lv["TOTAL_VOLUME"] for lv in levels]


def test_the_views_of_schwabs_nyse_book_are_plain_sums():
    """NYSE_BOOK's best five bids 160, 120, 120, 360, 40 and asks 200, 320, 1560, 40, 40 shares.

    Each view sums the shares of its levels; no level weighs more than another, and no other
    view is served.
    """
    nyse = _pair_readout()["NYSE_BOOK"].views
    assert set(nyse) == {"1", "3", "5"}
    sent = _PAIR["NYSE_BOOK"]["content"]
    assert _sent_sizes(sent, "BIDS")[:5] == [160, 120, 120, 360, 40]
    assert _sent_sizes(sent, "ASKS")[:5] == [200, 320, 1560, 40, 40]
    for view, (b, a) in {"1": (160, 200), "3": (400, 2080), "5": (800, 2160)}.items():
        v = nyse[view]
        assert (v.bid_total, v.ask_total) == (b, a)
        assert v.imbalance is not None, view
        assert v.pct == v.imbalance * 100 == pytest.approx((b - a) / (b + a) * 100)
        assert (v.difference, v.total_depth) == (abs(b - a), b + a)


def test_venues_disagree_only_when_their_headlines_lean_opposite_ways():
    """Schwab's NYSE_BOOK and NASDAQ_BOOK at each view: disagree means BUY-HEAVY against SELL-HEAVY.

    Two percents of opposite sign inside the 10% line both read NEUTRAL, and two NEUTRAL
    headlines do not disagree (register audit, task 3 row 43). INDUCED as well, the touch's
    readings set to +5% and -5%.
    """
    ends = {v: 2.0 for v in (*e.BOOK_VENUES, e.COMPOSITE)}
    card = e.readout_card(_pair_readout(), [(1.0, _pair_readout())], ends)
    for view in e.READOUT_VIEWS:
        words = {card["venues"][v]["views"][view]["side_word"] for v in e.BOOK_VENUES}
        assert card["venues_disagree"][view] == (words == {"BUY-HEAVY", "SELL-HEAVY"}), view
    assert e.tilt_of(5.0) == e.tilt_of(-5.0) == "BALANCED"
    assert not e._opposite(5.0, -5.0)
    assert e._opposite(15.0, -15.0) and not e._opposite(15.0, 5.0)


def test_the_touch_and_the_top_five_are_served_apart():
    """Schwab's NASDAQ_BOOK: the touch leans to the bids, the top five to the offers.

    The touch leans to the bids (+17.6%) while the top five leans to the offers (-5.5%); each
    view says its own sum, with no flag of ours between them.
    """
    nq = _pair_readout()["NASDAQ_BOOK"].views
    touch, top_five = nq["1"].pct, nq["5"].pct
    assert touch is not None and top_five is not None
    assert touch > 0 > top_five
    card = e.readout_card(
        _pair_readout(),
        [(1.0, _pair_readout())],
        {v: 2.0 for v in (*e.BOOK_VENUES, e.COMPOSITE)},
    )
    for venue in card["venues"].values():
        assert set(venue["views"]) == {"1", "3", "5"}
        assert all("divergence" not in v for v in venue["views"].values())
    sent = _PAIR["NASDAQ_BOOK"]["content"]
    b5, a5 = sum(_sent_sizes(sent, "BIDS")[:5]), sum(_sent_sizes(sent, "ASKS")[:5])
    assert card["venues"]["NASDAQ_BOOK"]["views"]["5"]["pct"] == pytest.approx(
        (b5 - a5) / (b5 + a5) * 100
    )


# ── the composite: each exchange once, its newest quote ──────────────────────────────────────


def _merged(books: dict) -> dict:
    """Recompute the composite from the books as Schwab sent them, with no engine code.

    Each side's quotes, every code once (any case), from the book whose copy carries the newer
    quote time (SEQUENCE; an equal time keeps NYSE_BOOK's), summed at each price, best first.
    """
    out = {}
    for side, pk, sk in (("BIDS", "BID_PRICE", "BID_VOLUME"), ("ASKS", "ASK_PRICE", "ASK_VOLUME")):
        newest: dict = {}
        # each venue's levels on this side (Schwab leaves an empty side out), NYSE_BOOK first:
        # an equal quote time keeps its copy
        sent = [
            (venue, book[side])
            for venue, book in sorted(books.items(), key=lambda vb: vb[0] != "NYSE_BOOK")
            if side in book
        ]
        for venue, levels in sent:
            for lv in levels:
                for x in lv[side]:
                    code = x["EXCHANGE"].upper()
                    if code not in newest or x["SEQUENCE"] > newest[code][0]:
                        newest[code] = (x["SEQUENCE"], venue)
        at: dict = {}
        for venue, levels in sent:
            for lv in levels:
                for x in lv[side]:
                    if newest[x["EXCHANGE"].upper()][1] == venue:
                        at[lv[pk]] = at.get(lv[pk], 0) + x[sk]
        out[side] = sorted(at.items(), reverse=side == "BIDS")
    return out


def _expected(merged: dict, view: str) -> tuple[float, float, float]:
    """(bid total, ask total, percentage) of a recomputed composite's view."""
    bids, asks = ([s for _p, s in merged[side][:5]] for side in ("BIDS", "ASKS"))
    bt, at = sum(bids[: int(view)]), sum(asks[: int(view)])
    return bt, at, (bt - at) / (bt + at) * 100


_COMPOSITE_BOOKS = {
    # 2026-09-25 10:30 ET: NSDQ in NYSE_BOOK at 767.39 x 80 bid, 767.41 x 120 ask; in NASDAQ_BOOK
    # (431 ms newer) at 767.41 x 100 bid, 767.42 x 70 ask
    "pair": {v: b["content"] for v, b in _PAIR.items()},
    # 2026-11-02 10:00:08 ET: NASDAQ_BOOK's NSDQ bid 760.58 x 20, quoted after NYSE_BOOK's
    # 760.56 x 80
    "rows_15_16": {_ROWS[16][1]: _ROWS[16][2], _ROWS[15][1]: _ROWS[15][2]},
    "locked": {svc: c for _ts, svc, c in _TOUCHING["LOCKED"]},
    "crossed": {svc: c for _ts, svc, c in _TOUCHING["CROSSED"]},
}


@pytest.mark.parametrize("name", sorted(_COMPOSITE_BOOKS))
def test_the_composite_is_every_quote_once_its_newest_copy(name):
    """Schwab's books, each composite recomputed from them as sent.

    Every exchange and market maker once, NSDQ (in both books) from the book whose copy carries
    the newer quote time, the shares summed at each distinct price.
    """
    books = _COMPOSITE_BOOKS[name]
    comp = _readout(books)["COMPOSITE"]
    for view in e.READOUT_VIEWS:
        bt, at, pct = _expected(_merged(books), view)
        v = comp.views[view]
        assert (v.bid_total, v.ask_total) == (bt, at), view
        assert v.pct == pytest.approx(pct), view
    assert comp.dedup_partial is False
    assert comp.books == ["NYSE_BOOK", "NASDAQ_BOOK"]
    times = [b["BOOK_TIME"] for b in books.values()]
    assert min(times) == comp.BOOK_TIME  # the older book's


def test_the_newer_nsdq_quote_counts_and_the_older_copy_does_not():
    """Schwab's pair of 2026-09-25 10:30 ET: NASDAQ_BOOK's newer NSDQ copy counts.

    NSDQ in NYSE_BOOK at 767.39 x 80 bid and 767.41 x 120 ask; in NASDAQ_BOOK, quoted later on
    both sides, at 767.41 x 100 bid and 767.42 x 70 ask. NASDAQ_BOOK's copy counts: the best
    bid is Nasdaq's 767.41, which meets the other exchanges' 767.41 ask (the composite is
    locked), and the top five hold 780 bid and 2110 ask shares (NYSE_BOOK's older copy would
    give a 767.39 best bid, 800 and 2160).
    """
    nyse, nq = (_PAIR[v]["content"] for v in ("NYSE_BOOK", "NASDAQ_BOOK"))
    for side in ("BIDS", "ASKS"):
        seq = {
            v: {x["SEQUENCE"] for lv in b[side] for x in lv[side] if x["EXCHANGE"] == "NSDQ"}
            for v, b in (("NYSE_BOOK", nyse), ("NASDAQ_BOOK", nq))
        }
        assert min(seq["NASDAQ_BOOK"]) > max(seq["NYSE_BOOK"]), side
    comp = _pair_readout()["COMPOSITE"]
    assert (comp.views["5"].bid_total, comp.views["5"].ask_total) == (780, 2110)
    assert comp.views["1"].bid_total == 100  # Nasdaq's own 767.41 bid
    assert comp.touch_state == "LOCKED"


def test_the_composite_never_sums_the_books_level_totals():
    """Schwab's pair: the composite's best three asks are each contributor's newest quote once.

    Never the two books' TOTAL_VOLUMEs summed at those prices (2150) and never an average of
    NSDQ's two sizes.
    """
    comp = _pair_readout()["COMPOSITE"]
    bt, at, _pct = _expected(_merged({v: b["content"] for v, b in _PAIR.items()}), "3")
    assert (comp.views["3"].bid_total, comp.views["3"].ask_total) == (bt, at)
    assert (
        sum(
            lv["TOTAL_VOLUME"]
            for b in _PAIR.values()
            for lv in b["content"]["ASKS"]
            if lv["ASK_PRICE"] in (767.41, 767.42, 767.43)
        )
        == 2080 + 70
    )
    assert comp.views["3"].ask_total == 80 + 390 + 1560 != 2080 + 70


def _rows_without(book: dict, key: str, code: str) -> dict:
    """Copy a book as sent, with `key` taken from (or `code` spelled into) NSDQ's rows."""
    out = json.loads(json.dumps(book))
    for side in ("BIDS", "ASKS"):
        for lv in out[side]:
            for x in lv[side]:
                if x["EXCHANGE"] == "NSDQ":
                    x.pop(key, None)
                    x["EXCHANGE"] = code
    return out


def test_nsdq_is_one_contributor_however_spelled():
    """INDUCED: Schwab's NASDAQ_BOOK of the pair with NSDQ spelled in lower case.

    Schwab spells other exchanges so there (tests/fixtures/real_tsla_book_rows.json): the
    composite is the same, its dedup whole.
    """
    want = _pair_readout()["COMPOSITE"].views
    nq = _rows_without(_PAIR["NASDAQ_BOOK"]["content"], "nothing", "nsdq")
    comp = _readout({"NYSE_BOOK": _PAIR["NYSE_BOOK"]["content"], "NASDAQ_BOOK": nq})
    assert comp["COMPOSITE"].dedup_partial is False
    for view in e.READOUT_VIEWS:
        got = comp["COMPOSITE"].views[view]
        assert (got.bid_total, got.ask_total) == (
            want[view].bid_total,
            want[view].ask_total,
        )


def test_a_copy_without_its_quote_time_is_never_the_newer():
    """INDUCED: Schwab's pair with NASDAQ_BOOK's NSDQ rows sent without their quote time.

    Every row of SPY's and IWM's 2026-11-02 books carries one. NYSE_BOOK's timed NSDQ counts,
    once, at its 767.39 bid and 767.41 ask (the top five 800 bid and 2,160 ask, NASDAQ_BOOK's
    own book unchanged), and the composite says its dedup is partial, and why.
    """
    nq = _rows_without(_PAIR["NASDAQ_BOOK"]["content"], "SEQUENCE", "NSDQ")
    comp = _readout({"NYSE_BOOK": _PAIR["NYSE_BOOK"]["content"], "NASDAQ_BOOK": nq})
    assert comp["COMPOSITE"].dedup_partial is True
    five = comp["COMPOSITE"].views["5"]
    assert (five.bid_total, five.ask_total) == (800, 2160)
    assert comp["COMPOSITE"].views["1"].bid_total == 160  # ARCX 80 + NSDQ 80 at 767.39
    assert comp["NASDAQ_BOOK"] == _pair_readout()["NASDAQ_BOOK"]
    assert _served(comp)[e.COMPOSITE]["dedup_partial_text"] == (
        "Dedup partial: a level came without per-exchange sizes (its total taken whole), or a"
        " quote in both books without its quote time (a timed copy counts over it)"
    )


def test_a_quote_time_of_zero_is_no_time():
    """INDUCED: Schwab's pair with NASDAQ_BOOK's NSDQ rows sent with a quote time of 0.

    Each of Schwab's times is when an event occurred, and 0 is sent where none has (AGENTS.md rule
    2), so these copies carry no time: as with none sent, NYSE_BOOK's timed NSDQ counts once and
    the composite's dedup is partial.
    """
    nq = json.loads(json.dumps(_PAIR["NASDAQ_BOOK"]["content"]))
    for side in ("BIDS", "ASKS"):
        for lv in nq[side]:
            for x in lv[side]:
                if x["EXCHANGE"] == "NSDQ":
                    x["SEQUENCE"] = 0
    comp = _readout({"NYSE_BOOK": _PAIR["NYSE_BOOK"]["content"], "NASDAQ_BOOK": nq})
    assert comp["COMPOSITE"].dedup_partial is True
    five = comp["COMPOSITE"].views["5"]
    assert (five.bid_total, five.ask_total) == (800, 2160)


def test_on_an_equal_quote_time_nyse_books_copy_counts():
    """INDUCED: Schwab's pair with NASDAQ_BOOK's NSDQ rows given NYSE_BOOK's NSDQ quote times.

    The times are bid 37799874, ask 37800006: an equal time keeps NYSE_BOOK's copy (767.39 x 80
    bid, 767.41 x 120 ask), never NASDAQ_BOOK's (767.41 x 100, 767.42 x 70), never both.
    """
    nyse = _PAIR["NYSE_BOOK"]["content"]
    nq = json.loads(json.dumps(_PAIR["NASDAQ_BOOK"]["content"]))
    for side in ("BIDS", "ASKS"):
        (same,) = {x["SEQUENCE"] for lv in nyse[side] for x in lv[side] if x["EXCHANGE"] == "NSDQ"}
        for lv in nq[side]:
            for x in lv[side]:
                if x["EXCHANGE"] == "NSDQ":
                    x["SEQUENCE"] = same
    comp = _readout({"NYSE_BOOK": nyse, "NASDAQ_BOOK": nq})["COMPOSITE"]
    assert comp.dedup_partial is False
    assert (comp.views["5"].bid_total, comp.views["5"].ask_total) == (800, 2160)
    assert comp.views["1"].bid_total == 160


def _served(readout: Mapping[str, e.Readout]) -> dict:
    """Return the route's card for that one readout, recorded by the intake at _END - 1."""
    ofls.clear_all_live_state()
    try:
        history.LEAN.record("SPY", _END - 1, readout)
        return push_book.liquidity_readout("SPY", _END)["venues"]
    finally:
        ofls.clear_all_live_state()


def test_each_venue_is_served_with_the_name_its_dot_shows():
    """SPY's real pair of books: each venue of the card with its name, the composite too.

    The card's dots name their venue from the readout; the page holds no table of names.
    """
    names = {v: r["name"] for v, r in _served(_pair_readout()).items()}
    assert names == {"NYSE_BOOK": "NYSE", "NASDAQ_BOOK": "Nasdaq", e.COMPOSITE: "Aggregate"}


def test_a_level_without_per_exchange_rows_is_taken_whole_and_the_dedup_marked_partial():
    """A level as Schwab sent it, its own rows removed: its TOTAL_VOLUME is counted once.

    The composite says its dedup is partial.
    """
    nyse = json.loads(json.dumps(_PAIR["NYSE_BOOK"]["content"]))
    del nyse["BIDS"][1]["BIDS"]  # 767.38: BATX 80 + NYSE 40, TOTAL_VOLUME 120
    comp = _readout({"NYSE_BOOK": nyse, "NASDAQ_BOOK": _PAIR["NASDAQ_BOOK"]["content"]})
    assert comp["COMPOSITE"].dedup_partial is True
    assert comp["COMPOSITE"].views["5"].bid_total == 780  # 120 whole, as its rows summed


def test_any_code_in_both_books_counts_once():
    """Schwab has spelled exchanges in lower case in NASDAQ_BOOK where NYSE_BOOK uses upper case.

    TSLA's arcx, edgx and batx on 2026-09-25 (tests/fixtures/real_tsla_book_rows.json), where
    NYSE_BOOK spells them ARCX, EDGX, BATX. INDUCED: that real book, and the same book with its
    codes in upper case, as NYSE_BOOK spells them (no captured pair of the two spellings is
    held: SPY's and IWM's books of 2026-11-02 share NSDQ only). Matched without regard to case,
    every code is in both books with the same quote time: each counts once, so the composite is
    the one book, never doubled.
    """
    tsla = json.loads((_FX / "real_tsla_book_rows.json").read_text(encoding="utf-8"))["rows"]
    lower = {
        x["EXCHANGE"]
        for _ts, _svc, c in tsla
        for side in ("BIDS", "ASKS")
        if side in c  # Schwab leaves an empty side out
        for lv in c[side]
        for x in lv[side]
    }
    assert {"arcx", "edgx", "batx", "NSDQ"} <= lower
    newer = tsla[0][2]
    as_nyse = json.loads(json.dumps(newer))
    as_nyse["BOOK_TIME"] -= 1
    for side in ("BIDS", "ASKS"):
        for lv in as_nyse[side]:
            for x in lv[side]:
                x["EXCHANGE"] = x["EXCHANGE"].upper()
    r = _readout({"NYSE_BOOK": as_nyse, "NASDAQ_BOOK": newer})
    alone = _readout({"NYSE_BOOK": None, "NASDAQ_BOOK": newer})
    assert r["COMPOSITE"].book_status == "ok"
    for view in e.READOUT_VIEWS:
        got, one = r["COMPOSITE"].views[view], alone["COMPOSITE"].views[view]
        assert (got.bid_total, got.ask_total) == (one.bid_total, one.ask_total), view


def test_with_one_book_the_composite_is_that_book():
    """Schwab's NASDAQ_BOOK alone, as for a Nasdaq-listed ticker Schwab sends no NYSE_BOOK for.

    The composite is NASDAQ_BOOK's numbers, its source names that book.
    """
    r = _readout({"NYSE_BOOK": None, "NASDAQ_BOOK": _PAIR["NASDAQ_BOOK"]["content"]})
    assert r["COMPOSITE"].books == ["NASDAQ_BOOK"]
    for view in e.READOUT_VIEWS:
        comp, nq = r["COMPOSITE"].views[view], r["NASDAQ_BOOK"].views[view]
        assert (comp.bid_total, comp.ask_total, comp.pct) == (
            nq.bid_total,
            nq.ask_total,
            nq.pct,
        ), view
    got = _served(r)
    assert got["NYSE_BOOK"]["no_number_head"] == "NO BOOK"
    assert got[e.COMPOSITE]["no_number_text"] is None
    assert got[e.COMPOSITE]["source_text"].startswith(
        "Schwab Nasdaq book · aggregate, newest quote of each exchange"
    )


def test_a_nasdaq_only_composite_is_live_while_the_feed_holds_both_books():
    """Schwab's NASDAQ_BOOK messages of 2026-11-02 alone, the daemon holding SPY on both books.

    As it holds every watchlist ticker: its status of 2026-11-04 holds 10 symbols on each. The
    composite is NASDAQ_BOOK's book, live, its source naming that one book.
    """
    rows = [r for r in _ROWS if r[1] == "NASDAQ_BOOK"]
    comp = build_readout_payload(rows=rows)["readout"]["venues"][e.COMPOSITE]
    assert (comp["live"], comp["feed_label"], comp["books"]) == (True, "LIVE", ["NASDAQ_BOOK"])
    assert comp["source_text"] == "Schwab Nasdaq book · aggregate, newest quote of each exchange"
    assert comp["views"]["5"]["pct"] is not None


def test_with_no_book_the_composite_names_the_two_books_it_reads():
    got = _served(_NO_BOOK)[e.COMPOSITE]
    assert got["no_number_head"] == "NO BOOK"
    assert got["source_text"].startswith(
        "Schwab NYSE book + Nasdaq book · aggregate, newest quote of each exchange · no book"
    )


def test_a_book_with_no_levels_adds_nothing_to_the_composite():
    """INDUCED: Schwab's pair with NASDAQ_BOOK as Schwab sends a book after the close.

    No levels (tests/test_order_flow_served_v1.py): the composite is NYSE_BOOK's quotes alone.
    With NYSE_BOOK's asks so, the composite's asks are NASDAQ_BOOK's and its bids both books'.
    """
    nyse, nq = _PAIR["NYSE_BOOK"]["content"], _PAIR["NASDAQ_BOOK"]["content"]
    r = _readout({"NYSE_BOOK": nyse, "NASDAQ_BOOK": {**nq, "BIDS": [], "ASKS": []}})
    for view in e.READOUT_VIEWS:
        comp, one = r[e.COMPOSITE].views[view], r["NYSE_BOOK"].views[view]
        assert (comp.bid_total, comp.ask_total) == (one.bid_total, one.ask_total)
    books = {"NYSE_BOOK": {**nyse, "ASKS": []}, "NASDAQ_BOOK": nq}
    r = _readout(books)
    assert r[e.COMPOSITE].book_status == "ok"
    for view in e.READOUT_VIEWS:
        bt, at, _pct = _expected(_merged(books), view)
        got = r[e.COMPOSITE].views[view]
        assert (got.bid_total, got.ask_total) == (bt, at), view


def test_crossed_withholds_the_sentence_and_locked_keeps_it():
    """Schwab's books when the composite was first locked and first crossed on 2026-11-02.

    First locked (NYSE_BOOK's 760.25 bid and ask) and first crossed (NYSE_BOOK's 757.58 bid
    over its 757.57 ask) after 10:00 ET on 2026-11-02.
    """
    for state, flag in (("LOCKED", "BOOK LOCKED"), ("CROSSED", "BOOK CROSSED")):
        readout = _readout({svc: content for _ts, svc, content in _TOUCHING[state]})
        card = e.readout_card(readout, [(1.0, readout)], dict.fromkeys(readout, 1.0))
        for venue in ("NYSE_BOOK", e.COMPOSITE):
            got = card["venues"][venue]
            assert (got["touch_state"], got["touch_state_text"]) == (state, flag), venue
            for shown in got["views"].values():
                v = _shown(shown)
                assert v["pct"] is not None and v["bid_total"] is not None
                assert v["ask_total"] is not None, venue
                if state == "CROSSED":
                    assert v["sentence"] == "Book crossed — the best bid is above the best offer."
                else:
                    diff = abs(v["bid_total"] - v["ask_total"])
                    more = (
                        "bid than offered"
                        if v["bid_total"] > v["ask_total"]
                        else ("offered than bid")
                    )
                    assert v["sentence"] == (
                        "Equal shares bid and offered."
                        if diff == 0
                        else f"{counted(diff)} more shares {more}."
                    )
        assert card["venues"]["NASDAQ_BOOK"]["touch_state_text"] is None


# ── spans and thin ladders ───────────────────────────────────────────────────────────────────


def test_the_spans_run_from_the_touch_to_the_depths_last_level():
    """Schwab's pair: NYSE_BOOK bids 767.39 to 767.35 and asks 767.41 to 767.60 over five levels.

    NASDAQ_BOOK bids 767.41 to 753.40; a one-level span is 0.
    """
    card = e.readout_card(
        _pair_readout(), [(1.0, _pair_readout())], dict.fromkeys(_pair_readout(), 1.0)
    )
    nyse, nq = (
        {k: _shown(w) for k, w in card["venues"][venue]["views"].items()}
        for venue in ("NYSE_BOOK", "NASDAQ_BOOK")
    )
    # prices, as the screen shows them (two decimals, no "$")
    assert (nyse["5"]["span_bid_text"], nyse["5"]["span_ask_text"]) == ("0.04", "0.19")
    assert (nyse["3"]["span_bid_text"], nyse["1"]["span_bid_text"]) == ("0.02", "0.00")
    assert nq["5"]["span_bid_text"] == "14.01"  # 767.41 - 753.40, by hand
    assert (nq["1"]["span_bid_text"], nq["1"]["span_ask_text"]) == ("0.00", "0.00")


def test_a_thin_side_is_read_over_the_levels_it_has():
    """Schwab's NYSE_BOOK at 10:00:34 ET on 2026-11-02 (row 66): seven bid and four ask levels.

    The asks' top five is its four, no level invented; the counts line says so.
    """
    _ts, svc, content = _ROWS[66]
    r = _readout({v: content if v == svc else None for v in e.BOOK_VENUES})[svc]
    bids = _sent_sizes(content, "BIDS")[:5]
    asks = _sent_sizes(content, "ASKS")
    assert (len(content["BIDS"]), len(asks)) == (7, 4)
    assert r.views["5"].pct == pytest.approx(
        (sum(bids) - sum(asks)) / (sum(bids) + sum(asks)) * 100
    )
    assert r.views["5"].ask_total == sum(asks)
    span = max(lv["ASK_PRICE"] for lv in content["ASKS"]) - min(
        lv["ASK_PRICE"] for lv in content["ASKS"]
    )
    assert r.views["5"].span_ask == pytest.approx(span)
    card = e.readout_card(
        {**_NO_BOOK, svc: r}, [(1.0, {**_NO_BOOK, svc: r})], {**_NO_END, svc: 1.0}
    )
    assert card["venues"][svc]["levels_text"] == "Levels available: bids 7 · asks 4"
    full = e.readout_card(
        _pair_readout(), [(1.0, _pair_readout())], dict.fromkeys(_pair_readout(), 1.0)
    )
    assert full["venues"]["NYSE_BOOK"]["levels_text"] is None


# ── words: tilts, sentence ───────────────────────────────────────────────────────────────────


def _shown(view: e.CardView | e.NoView) -> e.CardView:
    """Return a venue's view read at its end second, so with its values (CardView)."""
    assert "bid_total" in view, view
    return view


def _steady(readout: Mapping[str, e.Readout], venue: str, view: str) -> e.CardView:
    """INDUCED times: one of Schwab's readouts standing ten seconds; the card's view of it."""
    points = [(1000.0 + k, readout) for k in range(10)]
    card = e.readout_card(readout, points, dict.fromkeys(readout, points[-1][0]))
    return _shown(card["venues"][venue]["views"][view])


@pytest.mark.parametrize(
    ("row", "venue", "view", "bid", "ask", "tilt"),
    [
        (16, "NYSE_BOOK", "1", 80, 80, "BALANCED"),
        (14, "NYSE_BOOK", "5", 1720, 2080, "BALANCED"),
        (119, "COMPOSITE", "5", 2401, 1970, "BALANCED"),
        (8, "NYSE_BOOK", "5", 1760, 1440, "BID_HEAVY"),
        (2, "NYSE_BOOK", "5", 1080, 1320, "OFFER_HEAVY"),
        (69, "NASDAQ_BOOK", "1", 110, 20, "BID_HEAVY"),
        (123, "NASDAQ_BOOK", "1", 40, 220, "OFFER_HEAVY"),
        (82, "NYSE_BOOK", "1", 680, 120, "BID_HEAVY"),
        (18, "NYSE_BOOK", "1", 200, 1480, "OFFER_HEAVY"),
    ],
)
def test_the_tilt_turns_at_10_percent(row, venue, view, bid, ask, tilt):
    """Schwab's readouts of 2026-11-02 10:00-10:02:30 ET on each side of the 10% line.

    Held ten seconds: 10% exactly (NYSE_BOOK's 1,760 / 1,440 shares) is the side's tilt, and
    so is every value past it.
    """
    w = _steady(_replayed()[1][row][1], venue, view)
    # the shares summed by hand from Schwab's books (the composite: each contributor's newest
    # copy, by its quote time), and their (bid - ask) / (bid + ask)
    assert (w["bid_total"], w["ask_total"]) == (bid, ask)
    assert w["pct"] == pytest.approx(100 * (bid - ask) / (bid + ask))
    assert (w["tilt"], w["side_word"]) == (tilt, e.TILT_WORDS[tilt])
    # the tilt as the headline says it and as running text says it, each served: the Desk's
    # strip and Right Now's unit draw the second and change no case
    assert (w["side_word"], w["side_word_text"]) == {
        "BALANCED": ("NEUTRAL", "neutral"),
        "BID_HEAVY": ("BUY-HEAVY", "buy-heavy"),
        "OFFER_HEAVY": ("SELL-HEAVY", "sell-heavy"),
    }[tilt]


_LINES = json.loads((_FX / "real_spy_zone_line_books_2026_11_02.json").read_text(encoding="utf-8"))[
    "cases"
]


@pytest.mark.parametrize(
    ("case", "line", "bid", "ask", "tilt"),
    [("under -10", -10.0, 401, 490, "BALANCED")],
)
def test_the_tilts_on_the_books_nearest_the_line(case, line, bid, ask, tilt):
    """The two books held, over SPY's whole 2026-11-02 session, nearest the -10% line.

    When a venue and view read nearest inside it (NASDAQ_BOOK's top five, 401 / 490 shares,
    -9.989%), held ten seconds: just inside the line is not past it. The +10% side is the
    composite's top five at 9.860% (test_the_tilt_turns_at_10_percent).
    """
    c = _LINES[case]
    readout = _readout({svc: content for _ts, svc, content in c["books"]})
    w = _steady(readout, c["venue"], c["view"])
    assert (w["bid_total"], w["ask_total"]) == (bid, ask)  # summed by hand from the book
    assert w["pct"] == pytest.approx(100 * (bid - ask) / (bid + ask))
    pct = w["pct"]
    assert pct is not None
    assert abs(pct) < abs(line)
    assert (w["tilt"], w["side_word"]) == (tilt, e.TILT_WORDS[tilt])


def test_no_value_has_no_tilt():
    """With no book there is no value and no tilt; the lean's words are why: no book.

    As the card's heading says it (NO BOOK), and as running text says it for the Desk's strip
    (the operator's decision of 2026-11-24: the strip says what the card says).
    """
    w = _steady(_NO_BOOK, "NYSE_BOOK", "5")
    assert (w["pct"], w["tilt"]) == (None, None)
    assert (w["side_word"], w["side_word_text"]) == ("NO BOOK", "no book")


def test_a_book_with_no_tilt_serves_the_state_that_is_why_as_the_card_says_it():
    """The Desk's strip draws `side_word_text`; with no tilt it is the book's state, as on the card.

    INDUCED: Schwab's NYSE_BOOK of SPY with a side, then both sides, as Schwab sends a side it
    has no level for (an empty list). One-sided: ONE-SIDED (the card's headline), "one-sided"
    (the strip); no levels: NO LEVELS, as the card's heading. A view whose book has both sides
    but no value yet (no end second) has no words: "-".
    """
    one = json.loads(json.dumps(_PAIR["NYSE_BOOK"]["content"]))
    one["ASKS"] = []
    none = json.loads(json.dumps(one))
    none["BIDS"] = []
    for content, words in ((one, ("ONE-SIDED", "one-sided")), (none, ("NO LEVELS", "no levels"))):
        readout = _readout({"NYSE_BOOK": content, "NASDAQ_BOOK": None})
        for view in e.READOUT_VIEWS:
            w = _steady(readout, "NYSE_BOOK", view)
            assert w["tilt"] is None and (w["side_word"], w["side_word_text"]) == words
    pair = _pair_readout()
    for v, venue in e.readout_card(pair, [], _NO_END)["venues"].items():
        assert venue["book_status"] == "ok", v
        assert all(
            (w["side_word"], w["side_word_text"]) == (None, None) for w in venue["views"].values()
        )


def test_the_sentence_four_cases_from_the_flat_shares():
    """Schwab's own books, each held ten seconds.

    NYSE_BOOK's touch at 10:00:08 ET on 2026-11-02 (80 bid, 80 ask), its top five at 10:00:01
    (-10.0%, 240 shares apart), NYSE_BOOK's touch on 2026-09-25 (160 bid, 200 ask),
    NASDAQ_BOOK's then (100 bid, 70 ask) and the composite's top five then (780 bid, 2,110 ask).
    """
    rows, pair = _replayed()[1], _pair_readout()
    assert _steady(rows[16][1], "NYSE_BOOK", "1")["sentence"] == "Equal shares bid and offered."
    assert _steady(rows[2][1], "NYSE_BOOK", "5")["sentence"] == (
        "240 more shares offered than bid."
    )
    assert _steady(pair, "NYSE_BOOK", "1")["sentence"] == "40 more shares offered than bid."
    assert _steady(pair, e.COMPOSITE, "5")["sentence"] == "1,330 more shares offered than bid."
    assert _steady(pair, "NASDAQ_BOOK", "1")["sentence"] == "30 more shares bid than offered."
    assert _steady(_NO_BOOK, "NYSE_BOOK", "1")["sentence"] is None


# ── over time: the tilt's hold, flips, the lean windows ──────────────────────────────────────


@pytest.mark.parametrize(
    ("runs", "tilt", "held"),
    [
        # two seconds of bid heavy books are shown as they are; BALANCED again from 1012: at
        # 1021 it has held 9 seconds
        ((("bal", 10), ("bid", 2), ("bal", 10)), "BALANCED", 9),
        # bid heavy from second 1010: the tilt changes that second; at 1019 it has held 9
        ((("bal", 10), ("bid", 10)), "BID_HEAVY", 9),
        # through BALANCED (1010-1012) to offer heavy from 1013: held 9 at 1022
        ((("bid", 10), ("bal", 3), ("offer", 10)), "OFFER_HEAVY", 9),
        # a single second across and back is shown: bid heavy again from 1011, held 9 at 1020
        ((("bid", 10), ("offer", 1), ("bid", 10)), "BID_HEAVY", 9),
        # past 70% is still its side's tilt, dated from when the value entered the side (1010)
        ((("bal", 10), ("bid", 3), ("very_bid", 10)), "BID_HEAVY", 12),
    ],
)
def test_a_tilt_is_the_values_own_dated_from_the_second_it_entered(runs, tilt, held):
    """INDUCED times: Schwab's readouts of 2026-11-02 by the tilt of NYSE_BOOK's touch.

    One a second from second 1000.
    """
    w = _touch_card(*runs)
    assert (w["tilt"], w["held_sec"]) == (tilt, held)


def test_an_unknown_value_starts_the_tilt_over():
    """INDUCED times: BALANCED books 1000-1004, no book 1005-1014, BALANCED again from 1015.

    The tilt is dated from 1015, not from the first value known, and says so (held 9 at 1024).
    """
    w = _touch_card(("bal", 5), ("none", 10), ("bal", 10))
    assert (w["tilt"], w["held_sec"], w["held_open"]) == ("BALANCED", 9, False)


def _tilt_of(pct: float | None) -> str | None:
    """Return a percentage's tilt by its definition (the register's line, OF_TILT_PCT)."""
    if pct is None:
        return None
    if abs(pct) < e.OF_TILT_PCT:
        return "BALANCED"
    return "BID_HEAVY" if pct > 0 else "OFFER_HEAVY"


def test_on_schwabs_books_the_tilt_is_the_headlines_own_dated_from_when_it_entered():
    """Every venue and view of the captured books, read at each second.

    The tilt shown is the tilt of the headline (the 2-minute series' last value) that second,
    and is dated from the second the headline entered it.
    """
    readout, points = _replayed()
    for s in range(int(points[0][0]), int(points[-1][0]) + 1):
        card = e.readout_card(readout, points, dict.fromkeys(readout, float(s)))
        for v in (*e.BOOK_VENUES, e.COMPOSITE):
            for view in e.READOUT_VIEWS:
                w = _shown(card["venues"][v]["views"][view])
                series, tilt, held = w["lean_series"]["2m"]["values"], w["tilt"], w["held_sec"]
                assert series[-1] == w["pct"]
                assert tilt == _tilt_of(w["pct"]), (v, view, s)
                assert tilt is None or held is not None, (v, view, s)
                at = None if tilt is None or held is None else len(series) - 1 - held
                if at is not None and at >= 0:
                    assert _tilt_of(series[at]) == tilt, (v, view, s)
                    assert at == 0 or _tilt_of(series[at - 1]) != tilt, (v, view, s)


def test_held_is_at_least_when_the_tilt_stood_from_the_first_value_kept():
    """INDUCED: one of Schwab's books, recorded again 400 s later with nothing between.

    A quiet ticker: the first still stands at the window's start, so the tilt has held at least
    the window, and says so.
    """
    ofls.clear_all_live_state()
    try:
        for ts, svc, content in (_ROWS[0], [_ROWS[0][0] + 400, _ROWS[0][1], _ROWS[0][2]]):
            history.LEAN.record(
                "SPY", ts, _readout({v: content if v == svc else None for v in e.BOOK_VENUES})
            )
        points = history.LEAN.points("SPY")
        assert len(points) == 2
        card = e.readout_card(points[-1][1], points, {**_NO_END, _ROWS[0][1]: points[-1][0]})
        w = _shown(card["venues"][_ROWS[0][1]]["views"]["5"])
        assert w["held_open"] is True and w["held_sec"] == e.OF_LEAN_KEPT_SEC
        assert None not in w["lean_series"]["5m"]["values"]
    finally:
        ofls.clear_all_live_state()


def test_held_is_at_least_when_the_values_began_inside_the_window():
    """The console started inside the window.

    The tilt standing since the first value known has held at least that long, never exactly.
    """
    _readout, points = _replayed()
    end = int(points[19][0])
    card = e.readout_card(points[-1][1], points[:20], {v: points[19][0] for v in points[-1][1]})
    for v in (*e.BOOK_VENUES, e.COMPOSITE):
        w = _shown(card["venues"][v]["views"]["5"])
        series = w["lean_series"]["2m"]["values"]
        known = end - (len(series) - 1) + next(k for k, x in enumerate(series) if x is not None)
        held = w["held_sec"]
        assert held is not None, v
        assert w["held_open"] is (end - held == known), v
        assert w["held_sec_text"] == f"FOR {'≥' if w['held_open'] else ''}{w['held_sec']}s"


def test_the_headline_is_the_value_standing_at_the_last_second():
    """The composite's Top 5 headline at the last captured second.

    It is the newest readout's own value received by that second's end, as it is.
    """
    readout, points = _replayed()
    card = e.readout_card(readout, points, dict.fromkeys(readout, points[-1][0]))
    assert (
        card["venues"][e.COMPOSITE]["views"]["5"]["pct"]
        == points[-1][1][e.COMPOSITE].views["5"].pct
    )


def test_the_lean_windows_are_two_and_five_minutes_and_none_is_one():
    assert [(n, s) for n, s, _step in e.OF_LEAN_WINDOWS] == [("2m", 120), ("5m", 300)]
    readout, points = _replay()
    card = e.readout_card(readout, points, {v: points[-1][0] for v in readout})
    lean = _shown(card["venues"]["COMPOSITE"]["views"]["5"])["lean_series"]
    assert set(lean) == {"2m", "5m"}
    assert (len(lean["2m"]["values"]), len(lean["5m"]["values"])) == (121, 61)


#: Schwab's readouts of 2026-11-02 (replay index) by the tilt of NYSE_BOOK's touch: +33% bid
#: heavy, -33% offer heavy, 0% balanced (80 / 80), +71% and -76% very one-sided
_TOUCH = {"bid": 2, "offer": 0, "bal": 16, "very_bid": 4, "very_offer": 18}


@functools.cache
def _replayed() -> tuple[Mapping[str, e.Readout], e.Points]:
    return _replay()


def _touch_card(*runs: tuple[str, int]) -> e.CardView:
    """INDUCED times: Schwab's readouts named by the tilt of NYSE_BOOK's touch.

    Each run of them one a second (`none`: no book); the card's NYSE_BOOK touch view after the
    last.
    """
    pts = _replayed()[1]
    seq = [_NO_BOOK if n == "none" else pts[_TOUCH[n]][1] for n, k in runs for _ in range(k)]
    points = [(1000.0 + i, r) for i, r in enumerate(seq)]
    card = e.readout_card(seq[-1], points, dict.fromkeys(seq[-1], points[-1][0]))
    return _shown(card["venues"]["NYSE_BOOK"]["views"]["1"])


@pytest.mark.parametrize(
    ("runs", "flips"),
    [
        # the first lean from BALANCED is no flip
        ((("bal", 10), ("bid", 10)), 0),
        # bid to offer: one flip; a single second across and back is two
        ((("bid", 10), ("offer", 10)), 1),
        ((("bid", 10), ("offer", 1), ("bid", 10)), 2),
        # bid, BALANCED, offer: one flip, counted on arrival at the offer side
        ((("bid", 10), ("bal", 10)), 0),
        ((("bid", 10), ("bal", 10), ("offer", 10)), 1),
        # past 70% is still its side
        ((("bid", 10), ("very_bid", 10)), 0),
        ((("very_bid", 10), ("offer", 10), ("very_offer", 10), ("bid", 10)), 2),
        # an unknown value starts the count of sides over
        ((("bid", 10), ("none", 10), ("offer", 10)), 0),
        # only flips arriving in the last two minutes count
        ((("bid", 10), ("offer", 140)), 0),
        ((("bid", 10), ("offer", 100)), 1),
        # six runs, side to side: five flips
        (tuple((side, 10) for side in ("bid", "offer") * 3), 5),
    ],
)
def test_a_flip_is_a_change_of_side(runs, flips):
    w = _touch_card(*runs)
    assert w["flips_2m"] == flips


@pytest.mark.parametrize(
    ("runs", "lean"),
    [
        ((("bid", 10),), "BID_HEAVY"),
        ((("offer", 10),), "OFFER_HEAVY"),
        # a window touching zero is gold
        ((("bid", 10), ("bal", 10)), "MIXED"),
        ((("bid", 10), ("offer", 10)), "MIXED"),
        # an unknown value is not drawn
        ((("none", 5), ("bid", 10)), "BID_HEAVY"),
        ((("none", 5),), None),
    ],
)
def test_a_sparkline_is_green_or_red_only_when_every_value_is_on_one_side(runs, lean):
    assert _touch_card(*runs)["lean_series"]["2m"]["lean"] == lean


# ── the route, end to end through the console's intake ───────────────────────────────────────


def test_the_route_serves_the_readout_of_both_books_and_the_composite_live():
    """Every captured book through the console's intake.

    The route's readout is the readout of the newest book of each venue, read over the
    one-second values the intake kept; each venue LIVE; in regular hours, outside the auctions.
    """
    p = build_readout_payload()
    rd = p["readout"]
    readout, points = _replay()
    expected = e.readout_card(readout, points, {v: _END for v in readout})
    for v in (*e.BOOK_VENUES, e.COMPOSITE):
        got = rd["venues"][v]
        assert (got["live"], got["feed_label"]) == (True, "LIVE")
        assert got["views"] == expected["venues"][v]["views"], v
        assert set(got["views"]) == {"1", "3", "5"}, v
    assert rd["disagree_said"] == {
        view: push_book.DISAGREE_SAID if opposite else None
        for view, opposite in expected["venues_disagree"].items()
    }
    assert set(rd["disagree_said"]) == {"1", "3", "5"} and "weights" not in rd["explanations"]
    assert (rd["auction"], rd["auction_text"]) == ("NONE", None)
    assert [rd["venues"][v]["source_text"] for v in (*e.BOOK_VENUES, e.COMPOSITE)] == [
        "Schwab NYSE book · live book",
        "Schwab Nasdaq book · live book",
        "Schwab NYSE book + Nasdaq book · aggregate, newest quote of each exchange",
    ]
    assert rd["explanations"] == e.READOUT_DETAIL
    # the readout served is the one the intake computed on the newest book, not a second one
    assert rd["venues"]["COMPOSITE"]["BOOK_TIME"] == readout["COMPOSITE"].BOOK_TIME
    # the payload's own book fields stay the one venue asked for
    assert p["venue"] == "NYSE_BOOK" and p["provenance"]["book_source"] == "NYSE_BOOK"


def test_a_book_that_stops_keeps_its_last_numbers_marked_not_live():
    """The daemon's connection ended: every venue OFFLINE.

    Its last values stand with their time, read to the last value's second, never blanked.
    """
    p = build_readout_payload(feed_down=True)
    for v, got in p["readout"]["venues"].items():
        assert (got["live"], got["feed_label"]) == (False, "OFFLINE"), v
        age = age_text(_END - got["BOOK_TIME"] / 1000.0)
        assert got["book_age_text"] == age
        assert got["BOOK_TIME_text"] == ct_label(got["BOOK_TIME"] / 1000.0)
        assert got["views"]["5"]["pct"] is not None
        assert got["views"]["5"]["bid_total"] is not None
        assert got["source_text"].endswith(f"book {got['BOOK_TIME_text']} · {age} old · not live")
        # said once, on the source line, as every other card says it
        words = [t for k, t in got.items() if k.endswith("_text") and isinstance(t, str)]
        assert sum("not live" in t.lower() for t in words) == 1, words


def test_a_book_without_its_time_says_not_live_and_that_no_time_was_sent():
    """INDUCED: Schwab's pair with NYSE_BOOK's BOOK_TIME removed, read with no feed (not live).

    It and the composite keep their words, with "-" never a blank.
    """
    nyse = {k: v for k, v in _PAIR["NYSE_BOOK"]["content"].items() if k != "BOOK_TIME"}
    got = _served(_readout({"NYSE_BOOK": nyse, "NASDAQ_BOOK": _PAIR["NASDAQ_BOOK"]["content"]}))
    assert got["NYSE_BOOK"]["source_text"].startswith(
        "Schwab NYSE book · not live, no book time sent"
    )
    assert got[e.COMPOSITE]["source_text"].startswith(
        "Schwab NYSE book + Nasdaq book · aggregate, newest quote of each exchange · not live, no"
        " book time sent"
    )


def test_a_book_that_stopped_is_read_to_its_own_last_book_while_the_other_runs():
    """INDUCED: the captured books with NASDAQ_BOOK's after 10:01:30 ET left out.

    As if it stopped then, through the intake, the daemon then holding NYSE_BOOK only:
    NASDAQ_BOOK is not live, and its held time and flips are read to the second its last book
    arrived, not on with NYSE_BOOK's. The composite, not live either, still moves with
    NYSE_BOOK: its headline is read to its own last change, the same moment as its bars and
    sentence.
    """
    cut = datetime.fromisoformat("2026-11-02T10:01:30-05:00").timestamp()
    rows = [r for r in _ROWS if r[1] == "NYSE_BOOK" or r[0] < cut]
    p = build_readout_payload(
        rows=rows, held_after={"LEVELONE_EQUITIES": ["SPY"], "NYSE_BOOK": ["SPY"]}
    )
    rd = p["readout"]["venues"]
    assert (rd["NYSE_BOOK"]["live"], rd["NASDAQ_BOOK"]["live"]) == (True, False)
    assert rd[e.COMPOSITE]["live"] is False
    readout, points = _replay(rows)
    last_nq = max(ts for ts, svc, _c in rows if svc == "NASDAQ_BOOK")
    own = e.readout_card(readout, points, {**_NO_END, "NASDAQ_BOOK": last_nq})["venues"][
        "NASDAQ_BOOK"
    ]
    on = e.readout_card(readout, points, {**_NO_END, "NASDAQ_BOOK": _END})["venues"]["NASDAQ_BOOK"]
    assert rd["NASDAQ_BOOK"]["views"] == own["views"]
    held_own, held_on = (_shown(card["views"]["5"])["held_sec"] for card in (own, on))
    assert held_own is not None and held_on is not None
    assert held_own < held_on
    # the composite changed after NASDAQ_BOOK's last book: it is read to its own last change
    changed = [
        ts
        for (ts, r), (_t, q) in zip(points[1:], points, strict=False)
        if r[e.COMPOSITE] != q[e.COMPOSITE]
    ]
    assert int(changed[-1]) > int(last_nq)
    comp = e.readout_card(readout, points, {**_NO_END, e.COMPOSITE: changed[-1]})["venues"][
        e.COMPOSITE
    ]
    assert rd[e.COMPOSITE]["views"] == comp["views"]


def test_no_book_serves_no_number():
    p = build_readout_payload(rows=[])
    for got in p["readout"]["venues"].values():
        assert got["book_status"] == "no_book" and got["touch_pct"] is None
        assert all(v["pct"] is None for v in got["views"].values())
        assert got["no_number_text"] == "No book for this symbol right now"
        assert got["no_number_head"] == "NO BOOK"
        assert got["source_text"].endswith("no book for this symbol right now")


def test_a_one_sided_book_shows_the_side_it_has_and_no_percentage():
    """INDUCED: Schwab's NYSE_BOOK with its asks as Schwab sends a side it has no level for.

    That is an empty list.
    """
    nyse = json.loads(json.dumps(_PAIR["NYSE_BOOK"]["content"]))
    nyse["ASKS"] = []
    r = _readout({"NYSE_BOOK": nyse, "NASDAQ_BOOK": None})["NYSE_BOOK"]
    assert r.book_status == "one_sided"
    assert all(v.pct is None and v.ask_total is None for v in r.views.values())
    assert r.views["5"].bid_total == 800
    assert r.one_sided_text == "Only the bid side has levels in this book: no percentage."


def test_a_book_with_no_levels_says_so_in_words():
    """INDUCED: Schwab's NYSE_BOOK with both sides as Schwab sends a side it has no level for."""
    nyse = json.loads(json.dumps(_PAIR["NYSE_BOOK"]["content"]))
    nyse["BIDS"] = nyse["ASKS"] = []
    r = _readout({"NYSE_BOOK": nyse, "NASDAQ_BOOK": None})["NYSE_BOOK"]
    assert r.book_status == "empty"
    got = _served(_readout({"NYSE_BOOK": nyse, "NASDAQ_BOOK": None}))["NYSE_BOOK"]
    assert (got["no_number_head"], got["no_number_text"]) == (
        "NO LEVELS",
        "The book Schwab sent has no levels",
    )
    assert "the book Schwab sent has no levels" in got["source_text"]


@pytest.mark.parametrize(
    ("at", "window"),
    [
        ("2026-11-25T09:24:59-05:00", "NONE"),
        ("2026-11-25T09:25:00-05:00", "OPEN"),
        ("2026-11-25T09:29:59-05:00", "OPEN"),
        ("2026-11-25T09:30:00-05:00", "NONE"),
        ("2026-11-25T15:49:59-05:00", "NONE"),
        ("2026-11-25T15:50:00-05:00", "CLOSE"),
        ("2026-11-25T16:00:00-05:00", "NONE"),
        # 2026-11-27: Schwab's regular window ends at 13:00 ET
        ("2026-11-27T12:49:59-05:00", "NONE"),
        ("2026-11-27T12:50:00-05:00", "CLOSE"),
        ("2026-11-27T13:00:00-05:00", "NONE"),
        ("2026-11-27T15:55:00-05:00", "NONE"),
        # Thanksgiving: Schwab says closed
        ("2026-11-26T09:27:00-05:00", "NONE"),
    ],
)
def test_the_auction_windows_come_from_schwabs_regular_window(at, window):
    assert auction(datetime.fromisoformat(at)) == window


def test_the_closing_auction_keeps_the_number_and_adds_its_line():
    """Continuous trading runs through the closing auction window: the book's number stands.

    A line says the auction imbalance is a different number.
    """
    p = build_readout_payload(now=_CLOSE_AUCTION)
    assert p["readout"]["auction"] == "CLOSE"
    assert p["readout"]["auction_text"] == (
        "Closing auction window — auction imbalance is a different number, not shown here."
    )
    for got in p["readout"]["venues"].values():
        assert got["views"]["5"]["pct"] is not None and got["no_number_text"] is None


def test_the_opening_auction_line():
    """The route at 09:27 ET on 2026-11-25, inside Schwab's opening window's five minutes."""
    p = build_readout_payload(now=datetime.fromisoformat("2026-11-25T09:27:00-05:00").timestamp())
    assert p["readout"]["auction"] == "OPEN"
    assert p["readout"]["auction_text"] == (
        "Opening auction window — auction imbalance is a different number, not shown here."
    )
    assert p["readout"]["venues"][e.COMPOSITE]["views"]["5"]["pct"] is not None


def test_a_day_schwabs_market_hours_are_not_held_for_has_no_auction_line_and_says_so():
    """The route on 2031-03-04, a day none of Schwab's /markets answers held covers.

    Its auction windows are unknown: no auction line, and each venue's source line says so.
    """
    at = datetime.fromisoformat("2031-03-04T10:30:00-05:00")
    assert auction(at) is None
    rd = build_readout_payload(now=at.timestamp())["readout"]
    assert (rd["auction"], rd["auction_text"]) == (None, None)
    for got in rd["venues"].values():
        assert got["source_text"].endswith(
            "auction windows unknown: no Schwab market hours held for today"
        )


def test_a_ticker_without_readouts_has_an_empty_series():
    ofls.clear_all_live_state()
    assert history.LEAN.points("SPY") == []


def test_the_intake_keeps_one_value_a_second_for_the_windows_and_no_longer():
    ofls.clear_all_live_state()
    try:
        _readout, points = _replay()
        for ts, readout in points:
            history.LEAN.record("SPY", ts, readout)
        kept = history.LEAN.points("SPY")
        assert len({int(t) for t, _v in kept}) == len(kept)
        # the window and the one value before it, which still stands at its start
        assert kept[-1][0] - kept[1][0] <= e.OF_LEAN_KEPT_SEC
    finally:
        ofls.clear_all_live_state()


def test_values_the_windows_no_longer_reach_are_let_go_and_a_blank_ticker_keeps_none():
    """The replay's readouts, then the last one again OF_LEAN_KEPT_SEC past it (INDUCED: a time).

    Every value the windows no longer reach is let go, but the one that still stands at the
    window's start; a readout under a blank ticker is kept for none.
    """
    ofls.clear_all_live_state()
    try:
        _readout, points = _replay()
        for ts, readout in points:
            history.LEAN.record("SPY", ts, readout)
        last_ts, last = points[-1]
        later = last_ts + e.OF_LEAN_KEPT_SEC + 1
        history.LEAN.record("SPY", later, last)
        history.LEAN.record(" ", later, last)
        assert [t for t, _v in history.LEAN.points("SPY")] == [last_ts, later]
        assert history.LEAN.points(" ") == []
    finally:
        ofls.clear_all_live_state()


# ── the browser tests' fixtures are the route's answers ──────────────────────────────────────

_E2E_FILES = {
    "liquidity_readout_live.json": {},
    "liquidity_readout_offline.json": {"feed_down": True},
    "liquidity_readout_no_book.json": {"rows": []},
    # the first books held after 10:00 ET in which the composite is crossed, read inside the
    # closing auction window: the number stands, crossed, with the auction line
    "liquidity_readout_close_auction.json": {"now": _CLOSE_AUCTION, "rows": _CROSSED},
    # INDUCED: those crossed books with NASDAQ_BOOK's NSDQ rows sent without their quote time,
    # read inside the closing auction after the feed went down: five of the card's added lines at
    # once (crossed, BOOK OFFLINE, the auction line, the not-live words, the dedup note)
    "liquidity_readout_every_line.json": {
        "now": _CLOSE_AUCTION,
        "feed_down": True,
        "rows": [
            (ts, svc, _rows_without(c, "SEQUENCE", "NSDQ") if svc == "NASDAQ_BOOK" else c)
            for ts, svc, c in _CROSSED
        ],
    },
}


def test_a_nasdaq_listed_tickers_book_is_the_one_venue_schwab_sends():
    """QQQ's Nasdaq book as sent, 2026-12-24: read alone, since Schwab sent no NYSE book of it.

    The capture counts every stock book the record holds of two regular sessions: the tickers
    Schwab calls NASDAQ-listed (QQQ, NVDA, META, TSLA) have the Nasdaq book and no NYSE book;
    SPY and IWM (NYSE Arca) have both.
    """
    capture = json.loads((_FX / "real_qqq_nasdaq_book_2026_12_24.json").read_text(encoding="utf-8"))
    for sent_by_ticker in capture["books_sent"].values():
        for ticker in ("QQQ", "NVDA", "META", "TSLA"):
            assert set(sent_by_ticker[ticker]) == {"NASDAQ_BOOK"}
        for ticker in ("SPY", "IWM"):
            assert set(sent_by_ticker[ticker]) == set(e.BOOK_VENUES)
    sent = capture["books"]["NASDAQ_BOOK"]["content"]
    held = {"NYSE_BOOK": None, "NASDAQ_BOOK": ofls.read_book(sent, "NASDAQ_BOOK")}
    bid = sum(lv["BID_PRICE"] * lv["TOTAL_VOLUME"] for lv in sent["BIDS"])
    ask = sum(lv["ASK_PRICE"] * lv["TOTAL_VOLUME"] for lv in sent["ASKS"])
    assert bid > 0
    assert ask > 0
    assert e.resting_dollars(held) == pytest.approx((bid, ask, sent["BOOK_TIME"], None, False))


def test_the_dollars_resting_on_a_book_are_each_levels_shares_at_its_price():
    """SPY's NYSE book as sent: every level's TOTAL_VOLUME at its price, each side summed."""
    sent = _PAIR["NYSE_BOOK"]["content"]
    nyse = ofls.read_book(sent, "NYSE_BOOK")
    held = {"NYSE_BOOK": nyse, "NASDAQ_BOOK": None}
    bid = sum(lv["BID_PRICE"] * lv["TOTAL_VOLUME"] for lv in sent["BIDS"])
    ask = sum(lv["ASK_PRICE"] * lv["TOTAL_VOLUME"] for lv in sent["ASKS"])
    assert bid > 0
    assert ask > 0
    # one venue's book alone is read as it is: Schwab sends a Nasdaq-listed ticker no NYSE book
    # (docs/decisions.md 2026-12-28, the capture below), and the caller says which venue it is
    assert e.resting_dollars(held) == pytest.approx((bid, ask, sent["BOOK_TIME"], None, False))
    # INDUCED: the same book held as both venues': each level counted once, the sides summed
    twice = e.resting_dollars(dict.fromkeys(e.BOOK_VENUES, nyse))
    assert twice[:3] == pytest.approx((bid, ask, sent["BOOK_TIME"]))
    assert twice[3:] == (None, False), "every quote sent with its time: counted once"
    # INDUCED: a held book with no level on a side is not an even book: not known
    bare = ofls.read_book({**sent, "ASKS": []}, "NYSE_BOOK")
    assert e.resting_dollars(dict.fromkeys(e.BOOK_VENUES, bare)) == (
        None,
        None,
        sent["BOOK_TIME"],
        e.BOOK_SIDE_EMPTY,
        False,
    )
    # both books: a quote in both is counted once, so never more than the two summed; its time
    # is the older book's
    both = {v: ofls.read_book(_PAIR[v]["content"], v) for v in e.BOOK_VENUES}
    nq = _PAIR["NASDAQ_BOOK"]["content"]
    got = e.resting_dollars(both)
    assert got[0] is not None
    assert bid <= got[0] <= bid + sum(lv["BID_PRICE"] * lv["TOTAL_VOLUME"] for lv in nq["BIDS"])
    assert got[2] == min(sent["BOOK_TIME"], nq["BOOK_TIME"])
    # no book: no number on either side, never a 0
    assert e.resting_dollars(dict.fromkeys(e.BOOK_VENUES)) == (
        None,
        None,
        None,
        e.NO_STOCK_BOOK,
        False,
    )


def write_readout_e2e_fixtures() -> None:
    """Regeneration utility (never called by a test).

    Schwab's /markets answers held as the tests hold them (tests/conftest.py), then each route
    payload written to its e2e fixture.
    """
    for a in json.loads(MARKETS_ANSWERS.read_text(encoding="utf-8"))["answers"].values():
        if a["status"] == 200:
            record_markets(json.loads(a["body"]))
    for name, kw in _E2E_FILES.items():
        (_E2E / name).write_text(
            json.dumps(build_readout_payload(**kw), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )


@pytest.mark.parametrize("name", sorted(_E2E_FILES))
def test_each_browser_fixture_is_the_routes_answer(name):
    fixture = json.loads((_E2E / name).read_text(encoding="utf-8"))
    assert _same(fixture, build_readout_payload(**_E2E_FILES[name])), (
        f"{name} drifted from the route; regenerate with write_readout_e2e_fixtures()"
    )
