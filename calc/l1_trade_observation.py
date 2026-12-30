"""ONE FAUCET: Schwab LEVELONE trade-observation identity and signed-flow math.

Vendor contract (authenticated LEVELONE_EQUITIES, probed in RTH):
  LAST_PRICE, LAST_SIZE, TRADE_TIME_MILLIS are NATIVE last-print fields.
  SEQUENCE is absent at L1. TIMESALE_EQUITY returns code 11 (UNAVAILABLE).
  No aggressor / buy-sell / trade-condition field exists on L1, book, or REST.

TRADE_TIME_MILLIS is a vendor event clock, not a unique trade id and not
receive order. Same vendor-ms + different price or size are distinct
observations. Schwab streams LEVELONE as Change (Streamer API §1.5): only the
fields that changed, so a new trade changes at least one of the three, and a
second trade identical in all three changes none and is not sent (its only
trace, TOTAL_VOLUME, also moves alone for trades that set no last price). Each
message that brings one of the three reaches the tape as its own item (the bus,
docs/DATA_FLOW.md D3); an adjacent identical (time, price, size) is a
restatement: a subscription's whole record restating the held trade
(docs/derived_register.md, "A print on the tape").

The receive time kept with a print (KeptPrint.ts_recv) distinguishes
received updates. It is not native trade identity.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, Final, NamedTuple, TypedDict

from numeric_contract import schwab_count, schwab_number, schwab_time_ms
from option_contract import NO_TOP, StreamedTop
from time_et import et_date

#: what the tape's pressure and cumulative delta are, shown on hover beside them
TAPE_NOTE = (
    "Estimated, not Schwab's: Schwab sends no buyer or seller side. Each last trade is signed by "
    "Lee and Ready (1991) against Schwab's bid and ask in force when it traded, the newest quote "
    "Schwab timed at or before the trade: above their midpoint counts "
    "as buying, below as selling, at it the tick test (above the trade before, buying; below, "
    "selling; unchanged, the last change's side). A trade with no such bid and ask, or at the "
    "midpoint before any price change, is unsigned; its share of the size is shown beside each "
    "value. On Nasdaq this method was right 81% of the time, the tick test alone 78% (Ellis, "
    "Michaely and O'Hara 2000); Finucane (2000) found the two about equal. Schwab's stream is "
    "not every trade. Pressure: signed size over the signed size in the window, -1 to +1."
)
VENDOR_TRADE_TIME: Final = "TRADE_TIME_MILLIS"
VENDOR_LAST_PRICE: Final = "LAST_PRICE"
VENDOR_LAST_SIZE: Final = "LAST_SIZE"
#: a stock print's venue: the market identifier code (ISO 10383) of where it traded
VENDOR_LAST_MIC: Final = "LAST_MIC_ID"
#: the codes of FINRA's facilities, where a trade made off the exchanges is reported (ISO
#: 10383): its Alternative Display Facility, the one Schwab has sent, and its three trade
#: reporting facilities
OFF_EXCHANGE_MICS: Final = frozenset({"XADF", "FINN", "FINC", "FINY"})
#: a print's three fields: a new value of any makes a new print
PRINT_FIELDS = frozenset({VENDOR_LAST_PRICE, VENDOR_LAST_SIZE, VENDOR_TRADE_TIME})


class SentPrint(TypedDict, total=False):
    """The last-print fields a LEVELONE message carries, by Schwab's name, each as read.

    Schwab streams LEVELONE as Change (Streamer API §1.5): a field the message does not carry is
    not in it; one sent as no number is None (AGENTS.md rule 2).
    """

    LAST_PRICE: float | None
    LAST_SIZE: float | None
    TRADE_TIME_MILLIS: int | None
    LAST_MIC_ID: str | None


def _time_millis(val: Any) -> int | None:
    """Return a Schwab time as sent, in whole milliseconds since the epoch (schwab_time_ms)."""
    v = schwab_time_ms(val)
    return int(v) if v is not None else None


def last_print(item: dict[str, Any]) -> SentPrint:
    """Read a LEVELONE message's last print; the one reader of its four fields.

    Each of LAST_PRICE, LAST_SIZE and TRADE_TIME_MILLIS (epoch ms) the message carries, by its
    Schwab name; one sent as no number is None. A stock's LAST_MIC_ID as sent; one sent as no
    text, or blank (Schwab names no venue), is None. A field the message does not carry is
    not in it.
    """
    sent: SentPrint = {}
    if VENDOR_LAST_PRICE in item:
        sent[VENDOR_LAST_PRICE] = schwab_number(item[VENDOR_LAST_PRICE])
    if VENDOR_LAST_SIZE in item:
        sent[VENDOR_LAST_SIZE] = schwab_count(item[VENDOR_LAST_SIZE])
    if VENDOR_TRADE_TIME in item:
        sent[VENDOR_TRADE_TIME] = _time_millis(item[VENDOR_TRADE_TIME])
    if VENDOR_LAST_MIC in item:
        venue = item[VENDOR_LAST_MIC]
        sent[VENDOR_LAST_MIC] = venue if isinstance(venue, str) and venue.strip() else None
    return sent


@dataclass(frozen=True)
class TradePrint:
    """A LEVELONE message's last print: its price, and its size and time (epoch ms) if sent.

    Each under Schwab's name, as last_print read it; a stock's venue too (None: not sent, as
    for every option contract, whose stream has no such field).
    """

    LAST_PRICE: float
    LAST_SIZE: float | None
    TRADE_TIME_MILLIS: int | None
    LAST_MIC_ID: str | None


def extract_vendor_print(item: dict[str, Any]) -> TradePrint | None:
    """Return a LEVELONE message's last print as a trade.

    A message with no LAST_PRICE is not a trade observation (None).
    """
    sent = last_print(item)
    price = sent.get(VENDOR_LAST_PRICE)
    if price is None:
        return None
    return TradePrint(
        LAST_PRICE=price,
        LAST_SIZE=sent.get(VENDOR_LAST_SIZE),
        TRADE_TIME_MILLIS=sent.get(VENDOR_TRADE_TIME),
        LAST_MIC_ID=sent.get(VENDOR_LAST_MIC),
    )


class KeptPrint(NamedTuple):
    """A print as the tape keeps it (app.options.order_flow.history.quoted), in receive order.

    The trade Schwab sent (a TradePrint's three values); when the daemon received the message
    that carried it; the bid and ask in force when it traded, with their sizes (quote_in_force);
    the record's streamed volume, volatility and delta then; and where the trade landed against
    that bid and ask (history.quoted's own words: a comparison, never a buy or a sell); and
    the venue Schwab's record named when a stock's trade came (None: none sent).
    """

    LAST_PRICE: float
    LAST_SIZE: float | None
    TRADE_TIME_MILLIS: int | None
    ts_recv: float
    BID_PRICE: float | None
    BID_SIZE: float | None
    ASK_PRICE: float | None
    ASK_SIZE: float | None
    TOTAL_VOLUME: float | None
    VOLATILITY: float | None
    DELTA: float | None
    landed: str
    LAST_MIC_ID: str | None


def is_adjacent_restatement(prev: KeptPrint | None, trade: TradePrint) -> bool:
    """Return whether `trade` restates `prev`, the print kept just before it (None: none kept).

    The same time, price and size: Schwab's last-print values, not a native trade id.
    """
    return prev is not None and (prev.TRADE_TIME_MILLIS, prev.LAST_PRICE, prev.LAST_SIZE) == (
        trade.TRADE_TIME_MILLIS,
        trade.LAST_PRICE,
        trade.LAST_SIZE,
    )


def quote_in_force(trade_ms: int | None, top: StreamedTop, before: StreamedTop) -> StreamedTop:
    """Return the quote in force when a trade was made: the newest Schwab timed at or before it.

    `top` and `before` are the quotes the record held when the trade came, its newest then and the
    one that one replaced (stream_spine.quotes_at_trade), each timed by Schwab's
    QUOTE_TIME_MILLIS; `trade_ms` is the trade's TRADE_TIME_MILLIS. Schwab's update carries a
    trade with the quote that followed it ("quotes may be recorded ahead of trades that triggered
    them", Lee and Ready 1991), so the newest quote is the trade's only when Schwab timed it no
    later than the trade. A quote Schwab timed on an earlier ET date than the trade is not in
    force either: the market closes between ET dates (no window Schwab's /markets sends crosses
    midnight ET), so the last quote before a close was replaced, unseen, before the first trade
    after it. NO_TOP when the trade has no time or neither quote qualifies: no quote in force is
    known, and a later one is never used.
    """
    if trade_ms is not None:
        day = et_date(trade_ms / 1000.0)
        for quote in (top, before):
            timed = quote.QUOTE_TIME_MILLIS
            if timed is None or timed > trade_ms:
                continue
            if et_date(timed / 1000.0) == day:
                return quote
    return NO_TOP


def tick_rule_sign(prev_price: float | None, price: float | None, last: int | None) -> int | None:
    """Return the tick test's sign of a print: +1 above the price before, -1 below it.

    At an unchanged price (a zero tick) the sign of the last price change, `last` (Lee and Ready
    1991, Journal of Finance 46(2)); None while no change has been seen, or without a price to
    compare (Schwab sent none). An estimate, not Schwab's: no aggressor field exists.
    """
    if price is None or prev_price is None:
        return None
    if price > prev_price:
        return 1
    if price < prev_price:
        return -1
    return last


def trade_sign(price: float | None, bid: float | None, ask: float | None, tick: int | None):
    """Return Lee and Ready's sign of a print against the bid and ask in force when it traded.

    They are the ones kept with the print (quote_in_force). +1 above their midpoint, -1 below it,
    at it the tick test's sign `tick` (Lee and Ready 1991, Journal of Finance 46(2)). None
    without a price, a bid or an ask: no quote, no sign.
    """
    if price is None or bid is None or ask is None:
        return None
    mid = (bid + ask) / 2.0
    if price > mid:
        return 1
    if price < mid:
        return -1
    return tick


#: a print of the walk: (its trade time in ms, its size, its signed size or None)
type _Walked = tuple[float, float, float | None]


def signed_walk(
    prints: list[KeptPrint], cutoff_ms: float | None, end_ms: float | None = None
) -> Iterator[_Walked]:
    """Walk the prints by Lee and Ready (trade_sign): the one walk of the aggressor's side.

    Its sign is the side that crossed the spread, the one a tape's cumulative delta and
    pressure are defined on, for a stock's tape and an option's alike. It is not whose
    position the trade was for: in options the side that crossed is often the market maker,
    and the matrix's dealer readings read the customer's side, another value with its own
    one producer (calc.option_window.customer_side; docs/SOURCES.md grauer-2026, which
    names the two apart as trade classification and demand classification).

    The prints are walked in the order received (the tape's own; tests/
    test_l1_trade_observation_v1.py). Each print with a size and a trade time, traded at or
    after `cutoff_ms` and at or before `end_ms` (every one when None), as (trade time in ms,
    size, signed size or None). A print timed before `cutoff_ms` still sets the price and the
    last change the tick test of the next one reads. In a window that ends at `end_ms`, a print
    Schwab timed after it, or gave no trade time, is not read at all: it cannot be shown to
    have traded by that instant, so it sets neither a size nor a sign, and the window says the
    same whatever trades after. The tape keeps the print; with no `end_ms` it sets the tick
    test's price as received.
    """
    for t, size, signed, _price in _priced_walk(prints, cutoff_ms, end_ms):
        yield t, size, signed


def _priced_walk(
    prints: list[KeptPrint], cutoff_ms: float | None, end_ms: float | None
) -> Iterator[tuple[float, float, float | None, float]]:
    """Walk the prints as signed_walk says, each with Schwab's price of it: the walk itself."""
    prev_price: float | None = None
    last: int | None = None
    for p in prints:
        t, size = p.TRADE_TIME_MILLIS, p.LAST_SIZE
        if end_ms is not None and (t is None or t > end_ms):
            continue
        tick = tick_rule_sign(prev_price, p.LAST_PRICE, last)
        sign = trade_sign(p.LAST_PRICE, p.BID_PRICE, p.ASK_PRICE, tick)
        if t is not None and size is not None and (cutoff_ms is None or t >= cutoff_ms):
            yield t, size, None if sign is None else sign * float(size), p.LAST_PRICE
        if tick is not None:
            last = tick
        prev_price = p.LAST_PRICE


#: the prints of a window at one price: how many traded there, and the size bought less the
#: size sold by those of them with a side (None when none of them has one)
type TradedAt = tuple[int, float | None]


def _net(signs: list[float | None]) -> TradedAt:
    """Return (how many prints, their signed sizes summed; None when none is signed)."""
    signed = [s for s in signs if s is not None]
    return len(signs), sum(signed) if signed else None


def net_at_price(
    prints: list[KeptPrint], window: tuple[float, float], level: float, reach: float
) -> tuple[TradedAt, TradedAt]:
    """Return the trades of a window at `level` exactly, and those near it and not at it.

    `window`: its length in seconds and the instant it ends, epoch ms. The whole tape is
    signed first, by the one walk (signed_walk: a print before the window still sets the
    tick test of the next), and its signed prints are then grouped by Schwab's own price of
    each: LAST_PRICE equal to `level`, or within `reach` of it and not equal (740.029 is near
    740, never at it). A print traded near a level is no trade at it.
    """
    window_sec, now_ms = window
    walk = list(_priced_walk(prints, window_start_ms(now_ms, window_sec), now_ms))
    at = [signed for _t, _size, signed, price in walk if price == level]
    near = [
        signed
        for _t, _size, signed, price in walk
        if price != level and abs(price - level) <= reach
    ]
    return _net(at), _net(near)


def unsigned_share(
    prints: list[KeptPrint], cutoff_ms: float | None = None, end_ms: float | None = None
) -> float | None:
    """Return the share of the size traded from `cutoff_ms` to `end_ms` left unsigned.

    By signed_walk, whose window it is: 0 to 1; None when no size traded in it.
    """
    walk = list(signed_walk(prints, cutoff_ms, end_ms))
    total = sum(size for _x, size, _signed in walk)
    if total <= 0:
        return None
    return sum(size for _x, size, signed in walk if signed is None) / total


def iter_signed_cum_points(
    prints: list[KeptPrint], cutoff_ms: float | None
) -> list[tuple[float, float]]:
    """Return (trade time in seconds, cumulative signed size) at each print of the walk.

    It is for the slope of the cumulative delta: the prints traded at or after `cutoff_ms`, every
    one when None (signed_walk), each of which has a trade time.
    """
    points: list[tuple[float, float]] = []
    cum = 0.0
    for t, _size, signed in signed_walk(prints, cutoff_ms):
        if signed is not None:
            cum += signed
        points.append((t / 1000.0, cum))
    return points


def compute_cum_delta_proxy(prints: list[KeptPrint]) -> float | None:
    """Sum the signed size over every print with a size and a trade time (a size of 0 adds 0).

    None when no print was signed: nothing classified is no value, never 0. The prints it sums
    are cum_delta_window's (signed_walk).
    """
    walk = list(signed_walk(prints, None))
    if all(signed is None for _x, _size, signed in walk):
        return None
    return sum(signed for _x, _size, signed in walk if signed is not None)


def cum_delta_window(prints: list[KeptPrint]) -> tuple[float | None, float | None]:
    """(first, last) Schwab trade time, epoch seconds, of the prints compute_cum_delta_proxy sums.

    Those are the prints with a size and a trade time: the window the cumulative delta covers.
    It is
    what the tape holds -- no clock resets it -- so it is served beside the number.
    """
    times = [
        p.TRADE_TIME_MILLIS / 1000.0
        for p in prints
        if p.LAST_SIZE is not None and p.TRADE_TIME_MILLIS is not None
    ]
    return (min(times), max(times)) if times else (None, None)


def window_start_ms(now_ms: float, window_sec: float) -> float:
    """Return the first millisecond of the window of `window_sec` that ends at `now_ms`."""
    return now_ms - int(window_sec * 1000)


def net_signed_size(prints: list[KeptPrint], window_sec: float, now_ms: float) -> float | None:
    """Return the size bought less the size sold by the signed prints traded in the window.

    The window is the `window_sec` before `now_ms` (window_start_ms, signed_walk): positive,
    buyers took more than sellers. None when no signed print traded in it.
    """
    signed = [
        s
        for _x, _size, s in signed_walk(prints, window_start_ms(now_ms, window_sec), now_ms)
        if s is not None
    ]
    return sum(signed) if signed else None


def by_venue(prints: list[KeptPrint]) -> tuple[list[KeptPrint], list[KeptPrint]]:
    """Return a stock's prints made on an exchange, and those made off the exchanges.

    By Schwab's LAST_MIC_ID of each: one of OFF_EXCHANGE_MICS is off the exchanges, any other
    code an exchange. A print whose venue Schwab has not sent is in neither: it cannot be
    shown to have traded against a displayed quote, or away from one.
    """
    off = [p for p in prints if p.LAST_MIC_ID in OFF_EXCHANGE_MICS]
    lit = [
        p for p in prints if p.LAST_MIC_ID is not None and p.LAST_MIC_ID not in OFF_EXCHANGE_MICS
    ]
    return lit, off


def net_at_the_quote(prints: list[KeptPrint], window_sec: float, now_ms: float) -> float | None:
    """Return the size traded at or above the ask less that at or below the bid, in the window.

    The window is net_signed_size's. The bid and ask are those in force when each print
    traded (quote_in_force). A print between them is on neither side: an off-exchange trade
    inside the spread is often a midpoint match, and which side began it cannot be told from
    its price; so is one whose quote is locked or crossed (no bid under its ask). None when no
    print of the window traded at or through its quote.
    """
    start = window_start_ms(now_ms, window_sec)
    sided: list[float] = []
    for p in prints:
        t, size, bid, ask = p.TRADE_TIME_MILLIS, p.LAST_SIZE, p.BID_PRICE, p.ASK_PRICE
        if t is None or size is None or bid is None or ask is None or bid >= ask:
            continue
        price = p.LAST_PRICE
        if start <= t <= now_ms and not bid < price < ask:
            sided.append(size if price >= ask else -size)
    return sum(sided) if sided else None


def compute_tape_pressure(
    prints: list[KeptPrint], window_sec: float, now_ms: float
) -> float | None:
    """Return the signed size over the size of the signed prints traded in the window.

    The window is the `window_sec` before `now_ms` (window_start_ms, signed_walk); None when no
    signed print traded in it. The unsigned prints' share is unsigned_share's, served beside it.
    """
    walk = [
        (size, signed)
        for _x, size, signed in signed_walk(prints, window_start_ms(now_ms, window_sec), now_ms)
        if signed is not None
    ]
    total_sz = sum(size for size, _signed in walk)
    if total_sz <= 0:
        return None
    return sum(signed for _size, signed in walk) / total_sz
