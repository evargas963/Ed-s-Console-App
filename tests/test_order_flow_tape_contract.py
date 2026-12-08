"""The engine's tape must preserve a missing trade size as missing, not coerce it to zero.

The same missing-vs-zero contract as the live tape state, proved at the print seam. Each trade is a
LEVELONE message as Schwab sent it, taken through the live state (state.push_level_one: the one
reader of LAST_PRICE, LAST_SIZE and TRADE_TIME_MILLIS) in receive order.

Real data: Schwab's LEVELONE_EQUITIES messages of 2026-10-05 14:00:00-14:00:03 CT as the daemon
received them (real_stream_mix_2026_10_05_1400ct.json): RKLB's three prints with no LAST_SIZE then
one with, $SPX's four prints (an index: never a size), SPY's three; and NVDA's print of
2026-10-19 04:00:01 ET that Schwab sent with LAST_SIZE 0 (real_security_status_2026_10_19.json).
Each expected number is Lee and Ready worked out here from the prices, sizes and quotes Schwab
sent: RKLB's sized print 72.595 sits at the midpoint of 72.58 and 72.61, so the tick test signs it,
a downtick; NVDA's 217.6777 is above the midpoint of 217.33 and 217.79.
"""

from __future__ import annotations

import json
from pathlib import Path

import calc.l1_trade_observation as l1
from app.options.order_flow.state import OrderFlowState
from calc import order_flow as ofe
from stream_spine import MessageBus
from tests.feed_live_helper import apply_record, on_the_bus
from tests.shared_helpers import sent

EQ = "LEVELONE_EQUITIES"

_FX = Path(__file__).resolve().parent / "fixtures"
_MIX = [
    m
    for m in json.loads(
        (_FX / "real_stream_mix_2026_10_05_1400ct.json").read_text(encoding="utf-8")
    )["messages"]
    if m["service"] == "LEVELONE_EQUITIES"
]
_NVDA_ZERO = next(
    m
    for m in json.loads((_FX / "real_security_status_2026_10_19.json").read_text(encoding="utf-8"))[
        "messages"
    ]
    if m["key"] == "NVDA" and m["content"]["LAST_SIZE"] == 0
)


def _prints(key: str) -> list[tuple]:
    """(LAST_PRICE, LAST_SIZE or None, TRADE_TIME_MILLIS) of each message of `key` with a price."""
    return [
        (i["LAST_PRICE"], i.get("LAST_SIZE"), i["TRADE_TIME_MILLIS"])
        for i in (m["content"] for m in sent(_MIX, key))
        if "LAST_PRICE" in i
    ]


def _data(messages: list[dict]) -> ofe.FlowInput:
    """Return the engine's input: the tape a fresh live state recorded from `messages`, in order.

    Each message on a bus as the daemon puts it, and its record to the state as the console
    takes it (streaming._apply_quote).
    """
    bus, state = MessageBus(), OrderFlowState()
    state.current = bus.current
    for m in messages:
        apply_record(state, EQ, on_the_bus(bus, EQ, m["content"], m["ts_recv"]))
    (key,) = {m["content"]["key"] for m in messages}
    return ofe.FlowInput(newest_book=None, tape_prints=state.prints(key))  # LEVELONE: no book


def _tape(messages: list[dict]) -> list[l1.KeptPrint]:
    """Return the tape the engine reads from `messages` (OrderFlowEngine.compute's prints)."""
    return _data(messages).tape_prints


def test_cum_delta_proxy_skips_missing_print_size():
    prints = _prints("RKLB")
    assert [size for _p, size, _t in prints] == [None, None, None, 138]
    assert prints[3][0] < prints[2][0]  # a downtick: the sized print signs negative
    assert l1.compute_cum_delta_proxy(_tape(sent(_MIX, "RKLB"))) == -138
    # the window it covers is that one print's trade time: the unsized prints traded before it
    sized_s = prints[3][2] / 1000
    assert l1.cum_delta_window(_tape(sent(_MIX, "RKLB"))) == (sized_s, sized_s)


def test_a_print_with_no_trade_time_is_left_out_of_the_delta_as_out_of_its_window():
    """The cumulative delta sums the prints its window names: each with a size and a trade time.

    Operator 2026-11-24 ("Yes, leave it out"): a print with a size and no trade time counts in
    neither, so the number is always the prints the window served beside it covers, and the
    unsigned share served beside the delta is of those same prints. INDUCED:
    every print Schwab sent in the captures carries its time; RKLB's of 2026-10-05 14:00 CT are
    taken through the live state, and the last of them that counts in the delta (its sized one,
    -138) is given none.
    """
    tape = _tape(sent(_MIX, "RKLB"))
    full = l1.compute_cum_delta_proxy(tape)
    # the last print the delta counts: leaving it out of the tape changes the number
    i = max(
        k for k in range(len(tape)) if l1.compute_cum_delta_proxy(tape[:k] + tape[k + 1 :]) != full
    )
    without = tape[:i] + tape[i + 1 :]
    timeless = [*tape[:i], tape[i]._replace(TRADE_TIME_MILLIS=None), *tape[i + 1 :]]
    assert l1.compute_cum_delta_proxy(timeless) == l1.compute_cum_delta_proxy(without) != full
    assert l1.cum_delta_window(timeless) == l1.cum_delta_window(without)
    assert l1.unsigned_share(timeless) == l1.unsigned_share(without)


def test_cum_delta_proxy_returns_none_when_all_print_sizes_missing():
    prints = _prints("$SPX")
    assert len(prints) == 4 and all(size is None for _p, size, _t in prints)
    assert l1.compute_cum_delta_proxy(_tape(sent(_MIX, "$SPX"))) is None


def test_a_tape_of_zero_size_prints_sums_to_zero_and_serves_its_window():
    """A print Schwab sent with LAST_SIZE 0 sums to a cumulative delta of 0, not "no value".

    Operator 2026-10-01: "shouldn't be a dash should be 0". The window it sums is served beside
    it -- no clock resets it. NVDA traded 2026-10-19 at 04:00:01 ET, 03:00 AM CT.
    """
    t0 = _NVDA_ZERO["content"]["TRADE_TIME_MILLIS"]
    data = _data([_NVDA_ZERO])
    assert l1.compute_cum_delta_proxy(data.tape_prints) == 0.0
    flow = ofe.OrderFlowEngine().compute(data, now=t0 / 1000 + 61)
    assert flow["cum_delta_proxy"] == 0.0
    assert flow["cum_delta_window"] == "prints Mon 10/19 03:00 AM CT to Mon 10/19 03:00 AM CT"


def test_tape_pressure_skips_missing_print_size():
    """RKLB's one sized print, a downtick, is all the pressure: -138 / 138."""
    now = _prints("RKLB")[-1][2] / 1000
    assert l1.compute_tape_pressure(_tape(sent(_MIX, "RKLB")), 60.0, now * 1000) == -1.0


def test_an_old_tape_has_no_current_window_pressure():
    """Audit O-08: the 30s/2m/5m windows were anchored to the LAST print.

    So a tape whose last
    trade was an hour ago still reported "30-second" pressure as current. Windows end at now;
    prints outside them count for nothing. SPY's prints, judged at its last trade and an hour on.
    These three seconds of SPY's messages carry no bid or ask, so its prints are unsigned: the
    window holds them at its last trade (all of their size unsigned) and nothing an hour on.
    """
    tape = _tape(sent(_MIX, "SPY"))
    last = max(t for _p, _s, t in _prints("SPY"))
    hour = 3_600_000
    assert l1.unsigned_share(tape, last - 30_000) == 1.0
    assert l1.compute_tape_pressure(tape, 30.0, last) is None  # none signed
    assert l1.unsigned_share(tape, last + hour - 30_000) is None
    assert l1.compute_tape_pressure(tape, 30.0, last + hour) is None
    assert ofe.compute_cum_delta_slope(tape) is None  # none signed
