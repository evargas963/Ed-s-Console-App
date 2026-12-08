"""The live quote path and the order-flow engine read the stream only -- no stand-ins.

2026-09-24 (operator rule: no fallbacks; full compliance). Measured facts these pin:
  * Schwab LEVELONE_EQUITIES sends changed fields only (4,039 captured messages: 11% carried
    bid+ask+last together) -- so the plane holds each field's latest value with its own age.
  * NET_CHANGE_PERCENT arrives with every LAST_PRICE; CHANGE_PERCENT is never sent.
"""

from __future__ import annotations

import live_market_plane as lmp
from calc.order_flow import FlowInput, extract_canonical_book
from option_contract import StreamedTop
from tests.feed_live_helper import quote_on_the_bus


def test_plane_extended_change_percent_is_schwab_net_change_percent():
    quote_on_the_bus(
        {"key": "NCPX", "LAST_PRICE": 101.0, "NET_CHANGE": 1.0, "NET_CHANGE_PERCENT": 1.0}, 100.0
    )
    row = lmp.get_quote("NCPX")
    assert row.NET_CHANGE_PERCENT == 1.0 and row.NET_CHANGE == 1.0
    assert row.REGULAR_MARKET_CHANGE_PERCENT is None  # the day's change: its own field, not sent
    quote_on_the_bus({"key": "NCPX", "BID_PRICE": 100.9}, 105.0)
    assert lmp.get_quote("NCPX").NET_CHANGE_PERCENT == 1.0  # unchanged field stands


def test_a_quote_an_earlier_test_recorded_is_not_held_for_the_next():
    """Every test starts with no quote held, as the program starts with none.

    The test above, run before this one in the same process, recorded NCPX; nothing of it is
    held here (each run of one process found a quote of an earlier test's: mutmut's runs, one
    process for every test, failed on it).
    """
    assert lmp.get_quote("NCPX") == lmp.NO_QUOTE


def test_the_regular_session_percent_is_its_own_field_absent_until_schwab_sends_it():
    """SPY's values as Schwab sent them on 2026-09-28.

    Pre-market, NET_CHANGE_PERCENT only (extended hours included); in the session,
    REGULAR_MARKET_CHANGE_PERCENT with every trade.
    """
    lmp.record_from_level_one_equity(
        "ZZREG",
        {"key": "ZZREG", "LAST_PRICE": 767.5294, "NET_CHANGE_PERCENT": -0.495313},
        received_ts=100.0,
    )
    row = lmp.get_quote("ZZREG")
    assert (row.REGULAR_MARKET_CHANGE_PERCENT, row.NET_CHANGE_PERCENT) == (None, -0.495313)
    lmp.record_from_level_one_equity(
        "ZZREG",
        {
            "key": "ZZREG",
            "LAST_PRICE": 764.0,
            "NET_CHANGE_PERCENT": -0.928243,
            "REGULAR_MARKET_CHANGE_PERCENT": -0.928243,
        },
        received_ts=105.0,
    )
    row = lmp.get_quote("ZZREG")
    assert (row.REGULAR_MARKET_CHANGE_PERCENT, row.NET_CHANGE_PERCENT) == (-0.928243, -0.928243)


def test_mark_is_the_streamed_mark_only():
    top = StreamedTop(MARK=10.05, BID_SIZE=5)
    assert extract_canonical_book(FlowInput(newest_book=None, top_of_book=top)).MARK == 10.05
    assert extract_canonical_book(FlowInput(newest_book=None)).MARK is None, (
        "no top of book: no mark"
    )
