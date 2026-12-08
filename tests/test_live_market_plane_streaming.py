"""live_market_plane: streaming Level One ingestion vs REST."""

from __future__ import annotations

import inspect
from dataclasses import asdict

import pytest

import live_market_plane as lmp
import live_price_rows
import server
from tests.feed_live_helper import (
    RTH_INSTANT,
    daemon_status,
    mark_feed_down,
    mark_feed_live,
    quote_on_the_bus,
)
from tests.real_chains import SPY_FULL


def _rec(ticker, item, received_ts):
    """One streamed message of `ticker`, received at `received_ts`, taken as the daemon takes it.

    The bus merges it into the symbol's record, and the price row is built from that record
    (quote_on_the_bus).
    """
    assert item["key"] == ticker
    return quote_on_the_bus(item, received_ts)


def test_record_from_level_one_equity_updates_plane():
    _rec("ZZZ", {"key": "ZZZ", "LAST_PRICE": 1.0, "BID_PRICE": 0.9, "ASK_PRICE": 1.1}, 100.0)
    ok = _rec(
        "ZZZ",
        {"key": "ZZZ", "LAST_PRICE": 101.0, "BID_PRICE": 100.9, "ASK_PRICE": 101.1},
        105.0,
    )
    assert ok is True
    row = lmp.get_quote("ZZZ")
    assert row is not lmp.NO_QUOTE
    assert row.QUOTE_TIME_MILLIS is None  # no QUOTE_TIME_MILLIS sent: none filled in
    assert row.LAST_PRICE is not None and abs(row.LAST_PRICE - 101.0) < 1e-6
    assert row.MARK is None  # no MARK sent: the bid/ask midpoint never stands in
    assert row.BID_PRICE == 100.9 and row.ASK_PRICE == 101.1


def test_record_from_level_one_uses_schwab_quote_timestamp_for_fast_ts():
    ok = _rec(
        "TIMEAUTH",
        {
            "key": "TIMEAUTH",
            "LAST_PRICE": 101.0,
            "BID_PRICE": 100.9,
            "ASK_PRICE": 101.1,
            "QUOTE_TIME_MILLIS": 1_778_018_399_000,
        },
        100.0,
    )

    assert ok is True
    row = lmp.get_quote("TIMEAUTH")
    assert row is not lmp.NO_QUOTE
    assert row.QUOTE_TIME_MILLIS == 1_778_018_399_000  # as sent, in milliseconds
    assert row.TRADE_TIME_MILLIS is None  # no TRADE_TIME_MILLIS sent
    assert isinstance(row.ts_recv, float)
    # QUOTE_TIME_MILLIS is the exchange QUOTE clock; ts_recv is the distinct wall clock
    assert row.LAST_PRICE == 101.0
    assert row.ts_recv != row.QUOTE_TIME_MILLIS / 1000


def test_record_from_level_one_never_uses_trade_time_as_the_quote_time():
    """No fallbacks (operator rule 2026-09-23): TRADE_TIME_MILLIS is a different clock.

    With no QUOTE_TIME_MILLIS the quote time is unavailable -- never the trade time relabeled.
    """
    ok = _rec(
        "TRADEPROXY",
        {
            "key": "TRADEPROXY",
            "LAST_PRICE": 77.0,
            "BID_PRICE": 76.9,
            "ASK_PRICE": 77.1,
            "TRADE_TIME_MILLIS": 1_778_018_500_000,
            # no QUOTE_TIME_MILLIS
        },
        100.0,
    )
    assert ok is True
    row = lmp.get_quote("TRADEPROXY")
    assert row.QUOTE_TIME_MILLIS is None
    assert row.TRADE_TIME_MILLIS == 1_778_018_500_000  # the trade's own clock, kept as the trade's


def test_received_ts_is_required_and_is_what_freshness_judges():
    param = inspect.signature(lmp.record_from_level_one_equity).parameters["received_ts"]
    assert param.default is inspect.Parameter.empty, "no wall-clock default"
    with pytest.raises(TypeError):
        lmp.record_from_level_one_equity("RQD", {"key": "RQD", "LAST_PRICE": 1.0})
    old = 100.0
    assert _rec("RQD", {"key": "RQD", "LAST_PRICE": 1.0}, received_ts=old)
    row = lmp.get_quote("RQD")
    assert row.ts_recv == old


def test_a_carried_last_price_is_the_current_price_on_a_live_feed():
    """The unchanged LAST_PRICE keeps its own receive time.

    With the feed live the price row carries it and the quote as Schwab last sent them, and it is
    the console's spot. (A feed down: docs/DATA_FLOW.md §2 D5, tests/test_data_path_rules_v1.py.)
    Judged in regular hours.
    """
    now = RTH_INSTANT
    t_trade = now - 45.0
    _rec(
        "CARRY",
        {"key": "CARRY", "LAST_PRICE": 10.0, "BID_PRICE": 9.9, "ASK_PRICE": 10.1},
        received_ts=t_trade,
    )
    _rec("CARRY", {"key": "CARRY", "BID_PRICE": 9.95, "ASK_PRICE": 10.05}, received_ts=now)
    row = lmp.get_quote("CARRY")
    assert row.LAST_PRICE == 10.0
    mark_feed_live("CARRY", now=now)
    try:
        price = live_price_rows.price_row("CARRY", now)
        assert (
            price["LAST_PRICE"],
            price["BID_PRICE"],
            price["ASK_PRICE"],
            price["feed_live"],
            price["TRADE_TIME_MILLIS"],
        ) == (10.0, 9.95, 10.05, True, None)
        assert server.resolve_spot("CARRY", now=now) == (
            10.0,
            server.SPOT_SOURCE_PLANE,
            None,  # no TRADE_TIME_MILLIS sent: no time
        )
    finally:
        lmp._by_ticker.pop("CARRY", None)
        mark_feed_down()


def test_a_minus_999_last_price_clears_the_spot_and_the_quote_stays():
    """Schwab's -999 (no value) for LAST_PRICE clears it.

    The row is published with no spot, never the previous price, and the bid and ask Schwab sent
    stand.
    """
    _rec(
        "NOLAST", {"key": "NOLAST", "LAST_PRICE": 10.0, "BID_PRICE": 9.9, "ASK_PRICE": 10.1}, 100.0
    )
    assert _rec("NOLAST", {"key": "NOLAST", "LAST_PRICE": -999.0, "BID_PRICE": 9.8}, 105.0) is True
    row = lmp.get_quote("NOLAST")
    assert (row.LAST_PRICE, row.BID_PRICE, row.ASK_PRICE) == (None, 9.8, 10.1)


def test_a_quote_before_the_first_trade_is_published():
    """BID/ASK before any LAST_PRICE: the row carries the quote Schwab sent, and no spot."""
    assert (
        _rec(
            "PRETRADE",
            {"key": "PRETRADE", "BID_PRICE": 4.9, "ASK_PRICE": 5.1, "BID_SIZE": 0},
            100.0,
        )
        is True
    )
    row = lmp.get_quote("PRETRADE")
    assert (row.LAST_PRICE, row.BID_PRICE, row.ASK_PRICE, row.BID_SIZE) == (None, 4.9, 5.1, 0.0)


def test_record_from_level_one_new_schwab_timestamp_not_suppressed_as_duplicate():
    _rec(
        "TIMEDUP",
        {
            "key": "TIMEDUP",
            "LAST_PRICE": 50.0,
            "BID_PRICE": 49.9,
            "ASK_PRICE": 50.1,
            "QUOTE_TIME_MILLIS": 1_778_018_399_000,
        },
        100.0,
    )

    ok = _rec(
        "TIMEDUP",
        {
            "key": "TIMEDUP",
            "LAST_PRICE": 50.0,
            "BID_PRICE": 49.9,
            "ASK_PRICE": 50.1,
            "QUOTE_TIME_MILLIS": 1_778_018_400_000,
        },
        105.0,
    )

    assert ok is True
    row = lmp.get_quote("TIMEDUP")
    assert row.QUOTE_TIME_MILLIS == 1_778_018_400_000


def test_unchanged_bid_ask_stand_with_their_own_age():
    """Schwab LEVELONE sends only CHANGED fields.

    Measured 2026-09-24 on 4,039 captured messages: 11% carried bid+ask+last together, 17%
    ask-only, 15% bid-only. A message with no BID_PRICE means the bid is unchanged -- it used to
    blank the bid and ask.
    """
    t0 = 100.0
    _rec(
        "NOCARRY",
        {"key": "NOCARRY", "LAST_PRICE": 10.0, "BID_PRICE": 9.9, "ASK_PRICE": 10.1},
        received_ts=t0,
    )
    assert _rec("NOCARRY", {"key": "NOCARRY", "LAST_PRICE": 11.0}, t0 + 5.0) is True
    row = lmp.get_quote("NOCARRY")
    assert row.LAST_PRICE == 11.0 and row.BID_PRICE == 9.9 and row.ASK_PRICE == 10.1


def test_the_price_row_is_the_record_it_is_handed_with_nothing_kept_beside_it():
    """The plane builds each row from the record it is handed alone; it keeps no copy of fields.

    The bus's record of a symbol holds every field Schwab has sent (stream_spine.MessageBus), and
    the daemon hands the plane that record whole. INDUCED: two records handed directly, the second
    without the bid and ask the first held; the row then has none, since the record says none.
    """
    lmp.record_from_level_one_equity(
        "ONEHOLDER",
        {"key": "ONEHOLDER", "LAST_PRICE": 10.0, "BID_PRICE": 9.9, "ASK_PRICE": 10.1},
        received_ts=100.0,
    )
    lmp.record_from_level_one_equity(
        "ONEHOLDER", {"key": "ONEHOLDER", "LAST_PRICE": 11.0}, received_ts=105.0
    )
    row = lmp.get_quote("ONEHOLDER")
    assert (row.LAST_PRICE, row.BID_PRICE, row.ASK_PRICE) == (11.0, None, None)


def test_a_zero_price_is_taken_as_sent():
    """Operator ruling 2026-09-27: take what Schwab sends; a reported 0 is 0."""
    _rec("ZRO", {"key": "ZRO", "LAST_PRICE": 10.0, "BID_PRICE": 9.9, "ASK_PRICE": 10.1}, 100.0)
    _rec("ZRO", {"key": "ZRO", "BID_PRICE": 0}, 105.0)
    row = lmp.get_quote("ZRO")
    assert row.BID_PRICE == 0.0 and row.ASK_PRICE == 10.1


def test_a_value_that_is_not_a_number_clears_the_field():
    """AGENTS.md rule 2: -999 and text are not numbers."""
    for bad in (-999, "9.9"):
        _rec("CLR", {"key": "CLR", "LAST_PRICE": 10.0, "BID_PRICE": 9.9, "ASK_PRICE": 10.1}, 100.0)
        _rec("CLR", {"key": "CLR", "BID_PRICE": bad}, 105.0)
        row = lmp.get_quote("CLR")
        assert row.BID_PRICE is None and row.ASK_PRICE == 10.1, bad


def test_record_from_level_one_rejects_mark_as_current_spot():
    """MARK never stands in for the spot: the row carries the quote Schwab sent and no spot."""
    ok = _rec(
        "MARKONLY",
        {"key": "MARKONLY", "MARK": 20.95, "BID_PRICE": 20.9, "ASK_PRICE": 21.1},
        100.0,
    )

    assert ok is True
    row = lmp.get_quote("MARKONLY")
    assert (row.LAST_PRICE, row.MARK, row.BID_PRICE, row.ASK_PRICE) == (None, 20.95, 20.9, 21.1)


def test_record_from_level_one_rejects_midpoint_spot_fabrication():
    ok = _rec(
        "MIDONLY",
        {"key": "MIDONLY", "BID_PRICE": 30.0, "ASK_PRICE": 30.2},
        100.0,
    )

    assert ok is True
    assert lmp.get_quote("MIDONLY").LAST_PRICE is None


def test_record_from_level_one_ignores_non_canonical_bid_ask_keys():
    """Schwab streaming dictionary uses BID_PRICE/ASK_PRICE only.

    Bare BID/ASK are not wire leaves.
    """
    ok = _rec(
        "NOCANON",
        {"key": "NOCANON", "LAST_PRICE": 100.0, "BID": 99.5, "ASK": 100.5},
        100.0,
    )
    assert ok is True
    row = lmp.get_quote("NOCANON")
    assert row is not lmp.NO_QUOTE
    assert row.BID_PRICE is None
    assert row.ASK_PRICE is None
    assert "BID" not in asdict(row) and "ASK" not in asdict(row)
    assert row.LAST_PRICE == 100.0


def test_last_price_is_carried_forward_only_from_a_streamed_row():
    """Only a streamed LAST_PRICE is the price, and only it carries across a bid/ask tick.

    The plane has one writer, the stream, and builds each row from the fields streamed: a ticker
    whose LAST_PRICE was never streamed has no price after a bid tick, and one whose LAST_PRICE
    was streamed keeps it.
    """
    assert not hasattr(lmp, "record_quote"), "the plane has ONE writer: the stream"
    assert _rec("RESTROW", {"key": "RESTROW", "BID_PRICE": 49.9}, 100.0) is True
    row = lmp.get_quote("RESTROW")  # the streamed fields only: a price not streamed never carries
    assert (row.LAST_PRICE, row.BID_PRICE) == (None, 49.9)
    _rec("STREAMROW", {"key": "STREAMROW", "LAST_PRICE": 50.0}, 100.0)
    assert _rec("STREAMROW", {"key": "STREAMROW", "BID_PRICE": 49.9}, 105.0) is True
    row = lmp.get_quote("STREAMROW")
    assert row.LAST_PRICE == 50.0 and row.BID_PRICE == 49.9


def test_an_expirys_held_contracts_are_found_by_lookup_not_by_walking_every_held_one():
    """SPY's whole 2026-11-09 chain held on LEVELONE_OPTIONS; one expiry's symbols asked as a list.

    The chain panel asks for one expiry's contracts as a list on every quote it is sent for. Each
    is looked up in the beat's set: measured 2026-11-19 at the open, walking the thousands held
    and testing each in the list was 26% of the program's time (100 asks took 8.4 s). The asked
    list is never searched: each of its 330 is one lookup in the beat's set.
    """

    class Searched(list[str]):
        """The asked list, counting each time it is searched."""

        searches = 0

        def __contains__(self, item: object) -> bool:
            self.searches += 1
            return super().__contains__(item)

    held = [c["symbol"] for c in SPY_FULL.chain]
    front = min(c["expirationDate"][:10] for c in SPY_FULL.chain)
    asked = Searched(c["symbol"] for c in SPY_FULL.chain if c["expirationDate"][:10] == front)
    now = RTH_INSTANT
    lmp.record_feed_heartbeat(
        daemon_status(now, schwab_socket_open=True, held_symbols={"LEVELONE_OPTIONS": held})
    )
    found = lmp.held_option_symbols(asked, now, lmp.feed_now(now))
    assert asked.searches == 0  # was once for each of the 12,904 held
    assert found == list(asked)  # every one held, in the order asked
