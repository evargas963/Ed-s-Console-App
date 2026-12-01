"""SINGLE-STREAM-AUTHORITY root fix — the live plane is fed by the canonical capture daemon.

It has zero Schwab connection of its own.

This is the seam that used to be a second `schwab.streaming.StreamClient`. Since 2026-09-23
the daemon publishes each message on its bus, which the console in the same program reads
(order_flow_streaming._bus_loop); these tests drive the REAL message constructors the daemon
publishes with (stream_spine.quote_msg / book_msg) through the REAL ingest
(order_flow_streaming._ingest_pushed), a quote by way of its record on the bus
(feed_live_helper.pushed). The bus end to end is tests/test_live_push_channel_v1.py.
"""

from __future__ import annotations

import json
from pathlib import Path

import app.options.order_flow.state as ofls
import app.options.order_flow.streaming as ofs
import live_market_plane as lmp
from app.options.order_flow import history as recent
from app.options.order_flow.state import read_book
from push import book as push_book
from stream_spine import book_msg, quote_msg
from tests.feed_live_helper import RTH_INSTANT, Staged, daemon_status, mark_feed_down, pushed


def _reset(tmp_path):
    ofs.FEED.running = False
    ofls.clear_all_live_state()
    return tmp_path / "stream_capture.db"


def _push_l1(symbol, native, ts_recv):
    pushed(
        f"quote.{symbol}",
        quote_msg(
            symbol=symbol,
            src="schwab_l1",
            ts_recv=ts_recv,
            native=native,
        ),
    )


def _push_book(symbol, content, ts_recv):
    ofs._ingest_pushed(
        f"book.{symbol}",
        book_msg(
            symbol=symbol,
            service="NASDAQ_BOOK",
            content=content,
            src="schwab_book",
            ts_recv=ts_recv,
        ),
    )


def _push_real_spy_books() -> dict:
    """Push the real SPY NASDAQ_BOOK and NYSE_BOOK messages through the real ingest.

    They are from tests/fixtures/real_spy_nyse_nasdaq_books.json; return them by service.
    """
    fx = json.loads(
        (Path(__file__).parent / "fixtures" / "real_spy_nyse_nasdaq_books.json").read_text(
            encoding="utf-8"
        )
    )["books"]
    for svc in ("NASDAQ_BOOK", "NYSE_BOOK"):
        ofs._ingest_pushed(
            "book.SPY",
            book_msg(
                symbol="SPY",
                service=svc,
                content=fx[svc]["content"],
                src="schwab_book",
                ts_recv=fx[svc]["ts_recv"],
            ),
        )
    return fx


def test_l1_message_lands_in_the_tape_and_the_console_keeps_no_price(tmp_path):
    _reset(tmp_path)
    lmp._by_ticker.pop("SPY", None)  # a plane row an earlier test wrote
    native = {
        "key": "SPY",
        "BID_PRICE": 449.98,
        "ASK_PRICE": 450.02,
        "LAST_PRICE": 450.0,
        "LAST_SIZE": 100,
        "TRADE_TIME_MILLIS": 1000,
        "TOTAL_VOLUME": 5000,
    }
    _push_l1("SPY", native, ts_recv=RTH_INSTANT)

    assert any(item.price == 450.0 for item in ofls.prints("SPY"))
    assert lmp.get_quote("SPY") is lmp.NO_QUOTE  # the price is the daemon's row, not a copy here


def test_a_book_message_lands_as_the_one_reader_reads_it(tmp_path):
    """A real SPY NASDAQ_BOOK message through the real ingest.

    The message is from tests/fixtures/real_spy_nyse_nasdaq_books.json. The console holds the
    book as State's read_book reads it, every level Schwab sent with its price and size.
    """
    _reset(tmp_path)
    fx = Path(__file__).resolve().parent / "fixtures" / "real_spy_nyse_nasdaq_books.json"
    content = json.loads(fx.read_text(encoding="utf-8"))["books"]["NASDAQ_BOOK"]["content"]
    _push_book("SPY", content, ts_recv=RTH_INSTANT)

    held = read_book(content, "NASDAQ_BOOK")
    assert held is not None, "Schwab's real book is read as a book"
    assert ofls.newest_book("SPY", "NASDAQ_BOOK") == held
    assert [p for p, _v in held.pairs("BIDS")] == [lv["BID_PRICE"] for lv in content["BIDS"]]


def test_a_book_message_with_neither_side_leaves_the_venues_book_as_it_was(tmp_path):
    """The real SPY NASDAQ_BOOK message, then one of SPY's with its time and no side (INDUCED).

    The second carries no book (read_book: None): the venue's newest book stays the real one,
    and the books kept for the heatmap and the Liquidity card take nothing from it.
    """
    _reset(tmp_path)
    fx = Path(__file__).resolve().parent / "fixtures" / "real_spy_nyse_nasdaq_books.json"
    content = json.loads(fx.read_text(encoding="utf-8"))["books"]["NASDAQ_BOOK"]["content"]
    _push_book("SPY", content, ts_recv=RTH_INSTANT)
    kept = recent.BOOKS.window("SPY", "NASDAQ_BOOK", 60.0)
    _push_book("SPY", {"key": "SPY", "BOOK_TIME": content["BOOK_TIME"]}, ts_recv=RTH_INSTANT + 1)
    assert ofls.newest_book("SPY", "NASDAQ_BOOK") == read_book(content, "NASDAQ_BOOK")
    assert recent.BOOKS.window("SPY", "NASDAQ_BOOK", 60.0) == kept and kept


def test_a_book_in_a_shape_schwab_does_not_send_is_read_for_what_it_holds_alone():
    """INDUCED on the real SPY NASDAQ_BOOK message: shapes Schwab's book definition excludes.

    A message with neither side is no book. A level that is no object is not a level, and the
    others are read as sent. A level whose exchange rows are not rows, or whose row lacks its
    code, keeps its price and size with no per-exchange rows, never a part of them.
    """
    fx = Path(__file__).resolve().parent / "fixtures" / "real_spy_nyse_nasdaq_books.json"
    content = json.loads(fx.read_text(encoding="utf-8"))["books"]["NASDAQ_BOOK"]["content"]
    whole = read_book(content, "NASDAQ_BOOK")
    assert whole is not None, "Schwab's real book is read as a book"
    first, *rest = content["BIDS"]
    assert read_book({"key": "SPY", "BOOK_TIME": content["BOOK_TIME"]}, "NASDAQ_BOOK") is None
    assert read_book({**content, "BIDS": ["no level", *content["BIDS"]]}, "NASDAQ_BOOK") == whole
    nameless = [{k: v for k, v in row.items() if k != "EXCHANGE"} for row in first["BIDS"]]
    for rows in (nameless, ["NSDQ"]):
        held = read_book({**content, "BIDS": [{**first, "BIDS": rows}, *rest]}, "NASDAQ_BOOK")
        assert held is not None, rows
        assert held.bids[0] == (first["BID_PRICE"], first["TOTAL_VOLUME"], None)
        assert held.bids[1:] == whole.bids[1:] and held.asks == whole.asks


def test_each_venue_serves_only_its_own_book(tmp_path):
    """Real SPY NYSE_BOOK and NASDAQ_BOOK messages through the real ingest.

    The messages are from tests/fixtures/real_spy_nyse_nasdaq_books.json. Each venue's route
    answer is that venue's book, never the newest of the two.
    """
    _reset(tmp_path)
    fx = _push_real_spy_books()
    for svc in ("NASDAQ_BOOK", "NYSE_BOOK"):
        body = push_book.order_flow_microstructure("SPY", svc, RTH_INSTANT)
        prov = body["provenance"]
        assert (body["venue"], prov["book_source"]) == (svc, svc)
        assert prov["n_bid_levels"] == len(fx[svc]["content"]["BIDS"])
        assert prov["book_time_ms"] == fx[svc]["content"]["BOOK_TIME"]


def test_a_book_is_live_by_the_one_rule_on_its_venue_not_by_its_book_time(tmp_path):
    """ONE-15: a book read stale once its BOOK_TIME was 25 s old -- a fourth liveness limit.

    It is live while the daemon's heartbeat is live and it holds the ticker on that venue's service,
    however old its last change (these real books are days old), at any hour: no clock of ours
    judges it (operator 2026-10-01, "From Schwab's mouth to our UI's ears. Period."). Real SPY
    books (tests/fixtures/real_spy_nyse_nasdaq_books.json), judged in regular hours
    (RTH_INSTANT).
    """
    _reset(tmp_path)
    _push_real_spy_books()

    def stale(svc):
        return push_book.order_flow_microstructure("SPY", svc, RTH_INSTANT)["ages"]["book_stale"]

    held: Staged = {
        "schwab_socket_open": True,
        "held": {"LEVELONE_EQUITIES": ["SPY"], "NASDAQ_BOOK": ["SPY"], "NYSE_BOOK": []},
    }
    lmp.record_feed_heartbeat(daemon_status(RTH_INSTANT, **held))
    assert (stale("NASDAQ_BOOK"), stale("NYSE_BOOK")) == (False, True)
    mark_feed_down()
    assert (stale("NASDAQ_BOOK"), stale("NYSE_BOOK")) == (True, True)


def test_each_symbol_lands_in_its_own_state_only(tmp_path):
    """Every roster symbol is applied, each into its OWN state.

    A QQQ tick must never appear in SPY's.
    """
    _reset(tmp_path)
    _push_l1("QQQ", {"key": "QQQ", "LAST_PRICE": 380.0}, ts_recv=RTH_INSTANT)

    def prices(sym: str) -> list:
        return [i.price for i in ofls.prints(sym)]

    assert 380.0 not in prices("SPY")
    assert 380.0 in prices("QQQ")
