"""The matrix's Now cells at a strike: the quoted size, net, and the newest trade (build step 6).

On Schwab's own LEVELONE_OPTIONS messages (tests/fixtures/real_spy_739_option_quotes_2026_12_24
.json: SPY's 739 call and put of 2026-12-24, the 45 seconds from 10:00:00 ET, as received),
through the console's intake and the real code.
"""

from __future__ import annotations

import pytest

from app.options.order_flow.state import option_top, prints
from calc.l1_trade_observation import newest_signed, signed_walk
from calc.option_window import newest_trade, quoted_net
from option_contract import NO_TOP, StreamedTop, read_chain
from push import confluence
from stream_spine import verbatim_msg
from tests.feed_live_helper import pushed
from tests.shared_helpers import fixture_json

SENT = fixture_json("real_spy_739_option_quotes_2026_12_24.json")["messages"]
CALL, PUT = "SPY   261224C00739000", "SPY   261224P00739000"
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
        assert quoted_net(option_top(symbol)) == sizes[0] - sizes[1] == want
    # a size Schwab has not sent is not 0: the net is not known
    assert quoted_net(NO_TOP) is None
    assert quoted_net(StreamedTop(BID_SIZE=5.0)) is None
    assert quoted_net(StreamedTop(BID_SIZE=5.0, ASK_SIZE=0.0)) == 5.0


@pytest.mark.usefixtures("streamed")
def test_the_newest_trade_is_signed_as_the_one_walk_signs_it():
    """At every length of each tape, the tape's end gives what the whole walk gives last."""
    for symbol in (CALL, PUT):
        tape = prints(symbol)
        assert len(tape) > 30
        for n in range(len(tape) + 1):
            walked = list(signed_walk(tape[:n], None))
            assert newest_signed(tape[:n]) == (walked[-1] if walked else None)
    # the call's last trade, 2 contracts at 0.66 on a quote of 0.66 x 0.67: sold; the put's, 1
    # at 0.90 on 0.89 x 0.90: bought
    assert newest_signed(prints(CALL)) == (1798124443869, 2.0, -2.0)
    assert newest_signed(prints(PUT)) == (1798124443096, 1.0, 1.0)


@pytest.mark.usefixtures("streamed")
def test_a_strikes_newest_trade_is_the_one_schwab_timed_newest():
    """Of the call's and the put's: the call's, 773 ms after the put's."""
    trade = newest_trade((c, prints(c.symbol or "")) for c in CHAIN)
    assert trade is not None
    assert (trade.putCall, trade.LAST_SIZE, trade.TRADE_TIME_MILLIS, trade.signed_size) == (
        "CALL",
        2.0,
        1798124443869,
        -2.0,
    )
    only_put = newest_trade((c, prints(c.symbol or "")) for c in CHAIN if c.putCall == "PUT")
    assert only_put is not None and (only_put.putCall, only_put.signed_size) == ("PUT", 1.0)
    assert newest_trade((c, []) for c in CHAIN) is None


@pytest.mark.usefixtures("streamed")
def test_the_matrix_serves_both_at_each_strike_and_says_why_when_it_holds_none():
    """739 as streamed; 740, of which the stream holds nothing: "-" with its reason, never 0."""
    cells = confluence._option_quotes(CHAIN, [739.0, 740.0], NOW)
    assert cells[739.0] == {
        "quoted_net_legs": [670.0, 180.0],
        "quoted_net_legs_text": ["+670", "+180"],
        "quoted_net_reason": None,
        "traded_now_size": 2.0,
        "traded_now": -2.0,
        "traded_now_text": "-2",
        "traded_now_age_text": "3s",
        "traded_now_hover": (
            "call · Schwab's trade Thu 12/24 09:00 AM CT · "
            "sold: below the middle of the quote in force (est.)"
        ),
        "traded_now_reason": None,
    }
    assert cells[740.0] == {
        "quoted_net_legs": [None, None],
        "quoted_net_legs_text": [None, None],
        "quoted_net_reason": confluence.NO_QUOTED_SIZE,
        "traded_now_size": None,
        "traded_now": None,
        "traded_now_text": None,
        "traded_now_age_text": None,
        "traded_now_hover": None,
        "traded_now_reason": confluence.NO_TRADE_HELD,
    }
