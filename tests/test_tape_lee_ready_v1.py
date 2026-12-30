"""Each trade is a print, signed by Lee and Ready against the bid and ask in force when it traded.

Schwab's LEVELONE stream sends only the fields that changed (Streamer API §1.5, Change), so a trade
at the last trade's price arrives with a new TRADE_TIME_MILLIS and LAST_SIZE and no LAST_PRICE. The
daemon's bus merges each message into the symbol's current record (stream_spine.MessageBus), and
the console takes that record (streaming._ingest_pushed); the tape (state.push_level_one) keeps
each new (time, price, size) as a print, stamped with the receive time of the message that made it.

Schwab sends no buyer or seller side (docs/schwab/schwab_support_emails_2026_10_12.txt). The tape
signs each print by Lee and Ready (1991): above the midpoint of the bid and ask in force when it
traded, +1; below, -1; at it, the tick test (the price before; unchanged, the last change's sign).
The quote in force is the newest Schwab timed (QUOTE_TIME_MILLIS) at or before the trade
(TRADE_TIME_MILLIS): an update carries a trade with the quote that followed it, so its own quote
is the trade's only when timed no later than it; otherwise it is the quote the update replaced. A
print with no such bid and ask, or at the midpoint before any price change, is unsigned, and its
share of the size is served beside each value.

Real data: SPY's LEVELONE_EQUITIES messages of 2026-11-13 10:00:00-10:02:00 ET as the daemon
recorded them (tests/fixtures/real_spy_levelone_2026_11_13_1000et.json), 113 messages, 4 of them
trades at an unchanged price, through the daemon's bus and the console's intake
(streaming._ingest_pushed) as production takes them. The expected prints, quotes and signs are
worked out here by merging the messages' fields in order.
"""

from __future__ import annotations

import json
from pathlib import Path

import app.options.order_flow.state as state
import app.options.order_flow.streaming as ofs
import calc.l1_trade_observation as l1
from app.options.order_flow import history
from calc import order_flow as ofe
from numeric_contract import dollars_text
from option_contract import NO_GREEKS, NO_TOP
from push.confluence import hitting, off_exchange
from stream_spine import SERVICE_TOPIC, MessageBus, held_key, verbatim_msg

_MSGS = json.loads(
    (Path(__file__).parent / "fixtures" / "real_spy_levelone_2026_11_13_1000et.json").read_text(
        encoding="utf-8"
    )
)["messages"]
_FIELDS = ("TRADE_TIME_MILLIS", "LAST_PRICE", "LAST_SIZE", "BID_PRICE", "ASK_PRICE")
#: the quote's fields: a message that changes one replaces the quote the record held
_QUOTE = ("BID_PRICE", "ASK_PRICE", "BID_SIZE", "ASK_SIZE", "QUOTE_TIME_MILLIS")
#: a print with no quote in force: no bid and no ask
_NO_QUOTE = (None, None)


def _walked() -> list[dict]:
    """Each new print, worked out here by merging the messages' fields in order.

    Its size, price and tick test; `in_force`, the (bid, ask) of the newest quote Schwab timed at
    or before the trade: the update's own when its QUOTE_TIME_MILLIS is not after the trade's
    TRADE_TIME_MILLIS, else the quote the update replaced when that one's is not, else _NO_QUOTE;
    `same`, the (bid, ask) of the print's own update; and `later`, whether Schwab timed that
    update's quote after the trade.
    """
    held: dict[str, float] = {}
    before: dict[str, float] = {}
    out, last_triple, prev, last_tick = [], None, None, None
    for m in _MSGS:
        item = m["content"]
        if any(f in item and f in held and item[f] != held[f] for f in _QUOTE):
            before = {f: held[f] for f in _QUOTE if f in held}
        held.update({f: item[f] for f in (*_FIELDS, *_QUOTE, "LAST_MIC_ID") if f in item})
        if "LAST_PRICE" not in held:
            continue
        triple = (held["TRADE_TIME_MILLIS"], held["LAST_PRICE"], held.get("LAST_SIZE"))
        if triple == last_triple:
            continue
        last_triple = triple
        price = held["LAST_PRICE"]
        if prev is None:
            tick = None
        elif price == prev:
            tick = last_tick
        else:
            tick = 1 if price > prev else -1
        in_force = _NO_QUOTE
        for quote in (held, before):
            if "QUOTE_TIME_MILLIS" in quote and quote["QUOTE_TIME_MILLIS"] <= triple[0]:
                in_force = (quote.get("BID_PRICE"), quote.get("ASK_PRICE"))
                break
        out.append(
            {
                "size": triple[2],
                "price": price,
                "at": triple[0],
                "venue": held.get("LAST_MIC_ID"),
                "tick": tick,
                "in_force": in_force,
                "same": (held["BID_PRICE"], held["ASK_PRICE"]),
                "later": held["QUOTE_TIME_MILLIS"] > triple[0],
            }
        )
        if tick is not None:
            last_tick = tick
        prev = price
    return out


def _signed(walked: list[dict], quote: str) -> list[tuple[float, float | None]]:
    """(size, signed size or None) of each print with a size, signed against its `quote`.

    Lee and Ready: above the quote's midpoint +1, below -1, at it the tick test; no bid or no
    ask, no sign. A print with no size adds nothing.
    """
    out = []
    for w in walked:
        bid, ask = w[quote]
        if bid is None or ask is None:
            sign = None
        else:
            mid = (bid + ask) / 2.0
            sign = 1 if w["price"] > mid else -1 if w["price"] < mid else w["tick"]
        if w["size"] is not None:
            out.append((w["size"], None if sign is None else sign * w["size"]))
    return out


def _opposite(signed: float | None, other: float | None) -> bool:
    """Return whether one print's two signed sizes differ in sign; each print here is signed."""
    assert signed is not None and other is not None, (signed, other)
    return signed * other < 0


def _expected() -> list[tuple[float, float | None]]:
    """(size, signed size or None) of each new print, signed against the quote in force."""
    return _signed(_walked(), "in_force")


def _expected_prints() -> list[tuple[float, float, float | None, int]]:
    """(receive time, price, size, trade time) of each new print, merging fields as sent."""
    held: dict[str, object] = {}
    out, last = [], None
    for m in _MSGS:
        held.update({f: m["content"][f] for f in _FIELDS if f in m["content"]})
        if "LAST_PRICE" not in held:
            continue
        triple = (held["TRADE_TIME_MILLIS"], held["LAST_PRICE"], held.get("LAST_SIZE"))
        if triple != last:
            out.append((m["ts_recv"], triple[1], triple[2], triple[0]))
            last = triple
    return out


def _tape() -> list:
    """SPY's captured messages through the bus and the console's intake: the tape it keeps."""
    state.clear_all_live_state()
    _kind, src = SERVICE_TOPIC["LEVELONE_EQUITIES"]
    bus = MessageBus()
    state.bind_bus(bus.current)
    key = held_key("LEVELONE_EQUITIES", "SPY")
    try:
        for m in _MSGS:
            bus.publish(
                "quote.SPY",
                verbatim_msg(key="SPY", src=src, content=m["content"], ts_recv=m["ts_recv"]),
            )
            ofs._ingest_pushed("quote.SPY", bus.current[key][1])
        return state.prints("SPY")
    finally:
        state.clear_all_live_state()


def test_every_trade_is_a_print_received_when_its_message_was():
    prints = _tape()
    want = _expected_prints()
    got = [(p.ts_recv, p.LAST_PRICE, p.LAST_SIZE, p.TRADE_TIME_MILLIS) for p in prints]
    assert got == want[-state.MAX_TAPE_PRINTS :]
    unchanged = [
        m["ts_recv"]
        for m in _MSGS
        if "TRADE_TIME_MILLIS" in m["content"] and "LAST_PRICE" not in m["content"]
    ]
    assert len(unchanged) == 4
    # each trade at an unchanged price is a print, stamped with its own message's receive time
    assert set(unchanged) <= {ts for ts, _p, _s, _t in got}


def test_each_print_is_signed_against_the_quote_its_record_held():
    """The quote kept with a print is the one in force when it traded, never a later one.

    Of the 113 prints, 105 arrived in an update whose own quote Schwab timed after the trade.
    104 of them are read against the quote that update replaced, and the first has none before
    it: no bid and no ask, and it is unsigned. For 102 the bid or the ask in force is not the
    update's own. Read against their own update's quote instead, 54 of the 111 prints with a size
    would take the opposite sign.
    """
    prints = _tape()
    walked = _walked()
    want = _expected()
    assert len(prints) <= state.MAX_TAPE_PRINTS  # the tape kept every print of the two minutes
    got = [(size, signed) for _x, size, signed in l1.signed_walk(prints, None)]
    assert got == want
    # the quote carried on each print is Schwab's quote in force when it traded
    assert [(p.BID_PRICE, p.ASK_PRICE) for p in prints] == [w["in_force"] for w in walked]
    assert sum(w["later"] for w in walked) == 105
    assert [w["in_force"] for w in walked].count(_NO_QUOTE) == 1 and walked[0]["size"] is None
    assert sum(w["in_force"] != w["same"] for w in walked) == 102
    # both sides occur in two minutes of SPY: the method is not one-sided
    assert {s > 0 for _sz, s in want if s} == {True, False}
    later = _signed(walked, "same")
    assert sum(_opposite(a[1], b[1]) for a, b in zip(want, later, strict=True)) == 54


def test_the_cumulative_delta_and_its_unsigned_share_are_served():
    content = _tape()
    want = _expected()
    signed = [s for _sz, s in want if s is not None]
    total = sum(sz for sz, _s in want)
    unsigned = sum(sz for sz, s in want if s is None)
    out = ofe.OrderFlowEngine().compute(
        ofe.FlowInput(newest_book=None, tape_prints=content), now=_MSGS[-1]["ts_recv"]
    )
    assert out["cum_delta_proxy"] == sum(signed)
    assert out["cum_delta_unsigned"] == unsigned / total
    # the size bought less the size sold in a window that holds every print is that same sum,
    # and a minute that begins after the last of them holds no signed print: not known, never 0
    newest = max(p.TRADE_TIME_MILLIS for p in content if p.TRADE_TIME_MILLIS is not None)
    assert l1.net_signed_size(content, 3600.0, newest) == sum(signed)
    assert l1.net_signed_size(content, 60.0, newest + 3_600_000.0) is None


def _lit_signed() -> list[tuple[float, float]]:
    """(trade time, signed size) of each signed print made on an exchange, worked out here.

    The capture's prints whose LAST_MIC_ID, merged as sent, is an exchange's (not XADF, FINRA's
    facility for trades made off the exchanges: ISO 10383), signed by Lee and Ready against
    the quote in force, the tick test read on the exchange prints alone.
    """
    out, prev, last_tick = [], None, None
    for w in _walked():
        if w["venue"] in (None, "XADF"):
            continue
        price, (bid, ask) = w["price"], w["in_force"]
        tick = None if prev is None else last_tick if price == prev else 1 if price > prev else -1
        if bid is not None and ask is not None:
            mid = (bid + ask) / 2.0
            sign = 1 if price > mid else -1 if price < mid else tick
            if sign is not None and w["size"] is not None:
                out.append((w["at"], sign * w["size"]))
        if tick is not None:
            last_tick = tick
        prev = price
    return out


def test_every_stock_print_is_kept_with_the_venue_schwab_named():
    """SPY's tape: each print's LAST_MIC_ID is the capture's own, merged as sent; 11 venues."""
    content = _tape()
    want = [w["venue"] for w in _walked()]
    assert [p.LAST_MIC_ID for p in content] == want[-state.MAX_TAPE_PRINTS :]
    assert len(set(want)) == 11 and "XADF" in want and None not in want
    lit, off = l1.by_venue(content)
    assert [p.LAST_MIC_ID for p in off] == [v for v in want if v == "XADF"]
    assert len(lit) + len(off) == len(content)
    # INDUCED: a print whose venue Schwab has not sent is on no list, never taken for either
    assert l1.by_venue([content[0]._replace(LAST_MIC_ID=None)]) == ([], [])
    # INDUCED (Schwab has sent XADF alone of them): each FINRA facility's code is off the
    # exchanges, its three trade reporting facilities' too (ISO 10383), never an exchange's
    reported = [content[0]._replace(LAST_MIC_ID=mic) for mic in ("FINN", "FINC", "FINY", "XADF")]
    assert l1.by_venue(reported) == ([], reported)


def test_a_trade_schwab_sent_with_a_blank_venue_is_on_neither_list():
    """SPY's trade of 2026-12-23 3:10:29 PM CT as recorded: Schwab named no venue (a blank).

    The message is the Recorder's row, whole (stream_quotes_raw; 14 such of SPY's and 34 of
    QQQ's are in the record on 2026-12-30). A blank names no venue, so the trade is neither
    an exchange's nor an off-exchange one.
    """
    sent = {
        "LAST_PRICE": 734.89,
        "TOTAL_VOLUME": 30663773,
        "LAST_SIZE": 1,
        "LAST_ID": "G",
        "QUOTE_TIME_MILLIS": 1798060229541,
        "TRADE_TIME_MILLIS": 1798060229462,
        "LAST_MIC_ID": " ",
    }
    assert l1.last_print(sent) == {
        "LAST_PRICE": 734.89,
        "LAST_SIZE": 1.0,
        "TRADE_TIME_MILLIS": 1798060229462,
        "LAST_MIC_ID": None,
    }
    trade = l1.extract_vendor_print(sent)
    assert trade is not None and trade.LAST_MIC_ID is None and trade.LAST_PRICE == 734.89
    blank = _tape()[0]._replace(LAST_MIC_ID=trade.LAST_MIC_ID)
    assert l1.by_venue([blank]) == ([], [])


def test_the_price_line_says_who_is_taking_the_book_and_at_how_many_dollars_a_minute():
    """SPY's tape: the last minute's signed sizes on the exchanges, at $700 a share.

    A trade made off the exchanges takes nothing from a displayed book, so it is no part of
    who is hitting the book (docs/SOURCES.md finra-off-exchange-facilities, iso-10383-mic).
    """
    content = _tape()
    newest = max(p.TRADE_TIME_MILLIS for p in content if p.TRADE_TIME_MILLIS is not None)
    last_minute = [signed for at, signed in _lit_signed() if at >= newest - 60_000]
    whole = [
        signed
        for t, _size, signed in l1.signed_walk(content, None)
        if signed is not None and t >= newest - 60_000
    ]
    # the capture tells the two apart: the minute's off-exchange prints move the whole tape's net
    assert sum(whole) != sum(last_minute)
    net = sum(last_minute)
    assert len(last_minute) > 1 and net != 0  # the minute holds signed trades, and they net
    dollars, said = hitting(content, 700.0, newest)
    assert dollars == net * 700.0  # a window of one minute: dollars a minute
    who = "buyers" if net > 0 else "sellers"
    assert said == f"{who} hitting the book at {dollars_text(abs(net) * 700.0)} a minute (est.)"
    # no live price, or no signed trade in the minute: not known, never $0
    assert hitting(content, None, newest) == (None, None)
    assert hitting(content, 700.0, newest + 3_600_000.0) == (None, None)
    # INDUCED: one quoted print of the tape, traded once at its ask and once at its bid for the
    # same size: the two net to nothing, said as even
    quoted = next(p for p in content if p.BID_PRICE is not None and p.ASK_PRICE is not None)
    lit = quoted._replace(LAST_MIC_ID="XNAS", LAST_SIZE=100.0)
    pair = [
        lit._replace(LAST_PRICE=quoted.ASK_PRICE, TRADE_TIME_MILLIS=1),
        lit._replace(LAST_PRICE=quoted.BID_PRICE, TRADE_TIME_MILLIS=2),
    ]
    assert hitting(pair, 700.0, 2.0) == (0.0, "buyers and sellers even at the book (est.)")
    # INDUCED: the same pair made off the exchanges hits no book, and is even on its own line
    away = [p._replace(LAST_MIC_ID="XADF") for p in pair]
    assert hitting(away, 700.0, 2.0) == (None, None)
    assert off_exchange(away, 700.0, 2.0) == (0.0, "off-exchange buyers and sellers even (est.)")
    assert off_exchange(pair, 700.0, 2.0) == (None, None)


def test_off_exchange_trades_are_sided_only_at_or_through_the_quote():
    """SPY's tape: the last minute's off-exchange prints, sided here by the quote in force.

    At or above the ask counts as bought, at or below the bid as sold; one between them is on
    neither side, nor is one with no quote in force or a quote with no bid under its ask.
    """
    content = _tape()
    newest = max(p.TRADE_TIME_MILLIS for p in content if p.TRADE_TIME_MILLIS is not None)
    sided, inside = [], 0
    for w in _walked():
        bid, ask = w["in_force"]
        if w["venue"] != "XADF" or w["at"] < newest - 60_000 or w["size"] is None:
            continue
        if bid is None or ask is None or bid >= ask:
            continue
        if bid < w["price"] < ask:
            inside += 1
        else:
            sided.append(w["size"] if w["price"] >= ask else -w["size"])
    assert len(sided) > 1 and inside > 0 and sum(sided) != 0  # the minute holds each kind
    dollars, said = off_exchange(content, 700.0, newest)
    assert dollars is not None and dollars == sum(sided) * 700.0
    who = "buyers" if dollars > 0 else "sellers"
    assert said == f"off-exchange {who} at {dollars_text(abs(dollars))} a minute (est.)"
    assert off_exchange(content, None, newest) == (None, None)
    assert off_exchange(content, 700.0, newest + 3_600_000.0) == (None, None)
    # INDUCED: a locked quote (bid equal to ask) gives no side to a trade at it
    locked = content[0]._replace(LAST_MIC_ID="XADF", BID_PRICE=700.0, ASK_PRICE=700.0)
    locked = locked._replace(LAST_PRICE=700.0, LAST_SIZE=10.0, TRADE_TIME_MILLIS=5)
    assert l1.net_at_the_quote([locked], 60.0, 5.0) is None


def test_a_print_with_no_quote_is_unsigned_and_nothing_signed_is_no_value():
    """No bid and ask, no sign; a tape of only unsigned prints has no cumulative delta, never 0."""
    prints = [
        history.quoted(l1.TradePrint(price, size, ms, None), 0.0, NO_TOP, NO_GREEKS)
        for price, size, ms in ((754.38, 100, 1), (754.40, 50, 2))
    ]
    assert l1.compute_cum_delta_proxy(prints) is None
    assert l1.unsigned_share(prints) == 1.0
    assert l1.compute_tape_pressure(prints, 60.0, 2.0) is None


def test_lee_ready_signs_by_the_midpoint_and_the_tick_test_only_at_it():
    assert l1.trade_sign(754.38, 754.32, 754.37, None) == 1  # above the ask
    assert l1.trade_sign(754.33, 754.32, 754.37, 1) == -1  # below the midpoint 754.345
    assert l1.trade_sign(754.345, 754.32, 754.37, -1) == -1  # at it: the tick test
    assert l1.trade_sign(754.345, 754.32, 754.37, None) is None
    assert l1.trade_sign(754.345, None, 754.37, 1) is None
