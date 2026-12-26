"""The matrix's Now cells at a strike: the quoted size, net, and the newest trade (build step 6).

On Schwab's own LEVELONE_OPTIONS messages (tests/fixtures/real_spy_739_option_quotes_2026_12_24
.json: SPY's 739 call and put of 2026-12-24, the 45 seconds from 10:00:00 ET, as received),
through the console's intake and the real code.
"""

from __future__ import annotations

import pytest

from app.options.order_flow.state import option_top, prints
from calc.option_window import book_in_force, newest_trade, quoted_net
from option_contract import NO_TOP, StreamedTop, read_chain
from push import confluence
from stream_spine import read_book, verbatim_msg
from tests.feed_live_helper import pushed
from tests.shared_helpers import fixture_json

SENT = fixture_json("real_spy_739_option_quotes_2026_12_24.json")["messages"]
CALL, PUT = "SPY   261224C00739000", "SPY   261224P00739000"
#: each contract's newest OPTIONS_BOOK before those quotes, as Schwab sent it: timed 374
#: seconds before the capture's last quote, Schwab by then sending another ticker's books
BOOKS = fixture_json("real_spy_739_option_books_2026_12_24.json")["books"]
#: INDUCED: the two contracts as a chain lists them (the capture is of the stream alone)
CHAIN = read_chain(
    [
        {
            "symbol": symbol,
            "putCall": side,
            "strikePrice": 739.0,
            "expirationDate": "2026-12-24T21:00:00.000+00:00",
        }
        for symbol, side in ((CALL, "CALL"), (PUT, "PUT"))
    ]
)
#: two seconds after the last message came
NOW = SENT[-1]["ts_recv"] + 2.0


@pytest.fixture
def streamed():
    """Every message of the capture, taken as the console takes the stream."""
    for m in SENT:
        pushed(
            f"optquote.{m['key']}",
            verbatim_msg(
                key=m["key"],
                content=m["content"],
                src="schwab_options_l1",
                ts_recv=m["ts_recv"],
                timestamp=m["timestamp"],
            ),
        )


def _last_sent(symbol: str, field: str) -> float:
    """Return the newest value Schwab sent of `field` for `symbol` in the capture."""
    return [m["content"][field] for m in SENT if m["key"] == symbol and field in m["content"]][-1]


@pytest.mark.usefixtures("streamed")
def test_the_quoted_size_net_is_schwabs_bid_size_less_its_ask_size():
    """Each contract's own: the call 736 less 66, the put 239 less 59, the last Schwab sent."""
    for symbol, want in ((CALL, 670.0), (PUT, 180.0)):
        sizes = _last_sent(symbol, "BID_SIZE"), _last_sent(symbol, "ASK_SIZE")
        assert quoted_net(option_top(symbol), None) == sizes[0] - sizes[1] == want
    # a size Schwab has not sent is not 0: the net is not known
    assert quoted_net(NO_TOP, None) is None
    assert quoted_net(StreamedTop(BID_SIZE=5.0), None) is None
    assert quoted_net(StreamedTop(BID_SIZE=5.0, ASK_SIZE=0.0), None) == 5.0


@pytest.mark.usefixtures("streamed")
def test_the_quoted_size_net_is_the_whole_markets_while_the_option_book_is_in_force():
    """Every exchange's size at the best prices, from the book; the one quote's without it.

    The call's book: 2,752 contracts bid at 0.71 over 15 exchanges and 2,566 offered at 0.72;
    the put's: 128 bid and 2,386 offered. Each expected net is the book's own first level a
    side, read from the message as sent. INDUCED: a quote timed with the book (the capture's
    quotes are of 374 seconds later, when the real book is no longer in force and the one
    quote's sizes stand).
    """
    for symbol, want in ((CALL, 2752.0 - 2566.0), (PUT, 128.0 - 2386.0)):
        sent = BOOKS[symbol]
        book = read_book(sent, "OPTIONS_BOOK")
        assert book is not None
        first = sent["BIDS"][0]["TOTAL_VOLUME"] - sent["ASKS"][0]["TOTAL_VOLUME"]
        beside = StreamedTop(BID_SIZE=1.0, ASK_SIZE=9.0, QUOTE_TIME_MILLIS=sent["BOOK_TIME"])
        assert book_in_force(beside, book) is book
        assert quoted_net(beside, book) == first == want
        # ten seconds on the book still stands; a millisecond more and it does not
        later = StreamedTop(QUOTE_TIME_MILLIS=sent["BOOK_TIME"] + 10_000.0)
        assert book_in_force(later, book) is book
        late = StreamedTop(QUOTE_TIME_MILLIS=sent["BOOK_TIME"] + 10_001.0)
        assert book_in_force(late, book) is None
        # the capture's own quote, 374 seconds after the book: the one quote's sizes
        top = option_top(symbol)
        assert book_in_force(top, book) is None
        one = _last_sent(symbol, "BID_SIZE") - _last_sent(symbol, "ASK_SIZE")
        assert quoted_net(top, book_in_force(top, book)) == one
    # no book held is no book in force; a book or a quote with no time is compared with none
    assert book_in_force(NO_TOP, None) is None
    book = read_book(BOOKS[CALL], "OPTIONS_BOOK")
    assert book_in_force(NO_TOP, book) is book


@pytest.mark.usefixtures("streamed")
def test_a_strikes_newest_trade_is_the_one_schwab_timed_newest():
    """Of the call's and the put's: the call's, 773 ms after the put's."""
    tapes = list(zip(CHAIN, (prints(CALL), prints(PUT)), strict=True))
    trade = newest_trade(tapes)
    assert trade is not None
    assert (trade.putCall, trade.LAST_SIZE, trade.TRADE_TIME_MILLIS, trade.signed_size) == (
        "CALL",
        2.0,
        1798124443869,
        -2.0,
    )
    only_put = newest_trade(tapes[1:])
    assert only_put is not None and (only_put.putCall, only_put.signed_size) == ("PUT", 1.0)
    assert newest_trade((c, []) for c in CHAIN) is None


@pytest.mark.usefixtures("streamed")
def test_the_matrix_serves_both_at_each_strike_and_says_why_when_it_holds_none():
    """739 as streamed; 740, of which the stream holds nothing: "-" with its reason, never 0."""
    cells = confluence._option_quotes(CHAIN, [739.0, 740.0], NOW)
    assert cells[739.0] == {
        "quoted_net_legs": [670.0, 180.0],
        "quoted_net_legs_text": ["+670", "+180"],
        "quoted_net_hover": (
            "call: one exchange's size a side (Schwab's quote): no option book in force · "
            "put: one exchange's size a side (Schwab's quote): no option book in force"
        ),
        "quoted_net_reason": None,
        "traded_now_size": 2.0,
        "traded_now": -2.0,
        "traded_now_text": "-2",
        "traded_now_age_text": "3s",
        "traded_now_hover": (
            "call · Schwab's trade Thu 12/24 09:00 AM CT · "
            "a customer sold: the trade's size and price against the quote in force (est.)"
        ),
        "traded_now_aged": False,
        "traded_now_reason": None,
    }
    assert cells[740.0] == {
        "quoted_net_legs": [None, None],
        "quoted_net_legs_text": [None, None],
        "quoted_net_hover": None,
        "quoted_net_reason": confluence.NO_QUOTED_SIZE,
        "traded_now_size": None,
        "traded_now": None,
        "traded_now_text": None,
        "traded_now_age_text": None,
        "traded_now_hover": None,
        "traded_now_aged": None,
        "traded_now_reason": confluence.NO_TRADE_HELD,
    }
    # past the operator's 30 seconds (2026-12-26) by Schwab's time of it, the trade is aged: the
    # page draws it amber and unshaded; half a second inside the limit it is not
    limit = 1798124443.869 + confluence.TRADE_AGED_SEC
    inside = confluence._option_quotes(CHAIN, [739.0], limit - 0.5)[739.0]
    past = confluence._option_quotes(CHAIN, [739.0], limit + 0.5)[739.0]
    assert (inside["traded_now_aged"], past["traded_now_aged"]) == (False, True)
