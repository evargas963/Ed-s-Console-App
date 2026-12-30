"""The quote per ticker, from Schwab's streamed LEVEL_ONE_EQUITY rows.

The rows are taken by `record_from_level_one_equity`: each field the last value Schwab sent, at
any hour, and whether the symbol's values are live now (`live_state`): the feed delivers it and
its market trades.
"""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, TypedDict

from calc.forming_bar import Built, BuiltMinute, next_built
from calc.l1_trade_observation import (
    VENDOR_LAST_PRICE,
    VENDOR_LAST_SIZE,
    VENDOR_TRADE_TIME,
    SentPrint,
    last_print,
)
from instrument_identity import display_symbol, is_future, ticker_storage_key
from numeric_contract import schwab_count, schwab_number, schwab_time_ms
from state.level_store import listing_ticker
from time_et import (
    CLOSED,
    ET,
    SESSION_WORDS,
    UNKNOWN,
    option_close_product,
    options_open,
    record_trade,
    session_label,
)

if TYPE_CHECKING:
    from stream_spine import ServiceAge, WriterStatus

#: the services the capture daemon streams the option rule's contracts on
#: (capture.Daemon.pick_options): live until the last option market closes (time_et.options_open)
OPTION_SERVICES = ("LEVELONE_OPTIONS", "OPTIONS_BOOK")
#: the services the capture daemon streams each index future on
#: (instrument_identity.INDEX_FUTURES), whatever the watchlist holds: a future trades by its own
#: hours, which Schwab says in its SECURITY_STATUS (not_trading)
FUTURES_SERVICES = ("LEVELONE_FUTURES", "CHART_FUTURES")
#: each Schwab stream service in words, as every sentence the page shows names it: a service's
#: own name stays on the data side (operator, message 71)
SERVICE_WORDS = {
    "LEVELONE_EQUITIES": "stock quotes",
    "CHART_EQUITY": "1-minute bars",
    "NYSE_BOOK": "NYSE book",
    "NASDAQ_BOOK": "Nasdaq book",
    "LEVELONE_OPTIONS": "option quotes",
    "OPTIONS_BOOK": "options book",
    "NEWS_HEADLINE": "news headlines",
    "LEVELONE_FUTURES": "futures quotes",
    "CHART_FUTURES": "futures 1-minute bars",
}
#: the words of a value's state, served to the page: updating now; its feed down; its market not
#: trading
LIVE, OFFLINE, NOT_LIVE = "LIVE", "OFFLINE", "NOT LIVE"


@dataclass(frozen=True)
class QuoteRow:
    """A symbol's LEVELONE_EQUITIES row, or a future's LEVELONE_FUTURES one (quote_service).

    Each field the last value Schwab sent for it: a future's record sends the fields of this row
    under the same names, less the regular session's three, which stay None, and its percent
    change, which is FUTURE_CHANGE_PERCENT, a stock's NET_CHANGE_PERCENT (measured on /ES, /NQ
    and /RTY, 2026-12-25 to 12-30).
    Each field carries Schwab's own name (Streamer API §3.1) and its value as sent, the times in
    milliseconds since the epoch; None until Schwab sends one, and when the one it sent is not a
    number (rule 2). `ticker` is the symbol's storage key; `ts_recv` the daemon's receive time of
    the row's newest message (epoch s).
    """

    ticker: str = ""
    LAST_PRICE: float | None = None
    BID_PRICE: float | None = None
    ASK_PRICE: float | None = None
    MARK: float | None = None
    BID_SIZE: float | None = None
    ASK_SIZE: float | None = None
    LAST_SIZE: float | None = None
    TOTAL_VOLUME: float | None = None
    OPEN_PRICE: float | None = None
    HIGH_PRICE: float | None = None
    LOW_PRICE: float | None = None
    REGULAR_MARKET_LAST_PRICE: float | None = None
    REGULAR_MARKET_CHANGE_PERCENT: float | None = None
    NET_CHANGE_PERCENT: float | None = None
    FUTURE_CHANGE_PERCENT: float | None = None
    NET_CHANGE: float | None = None
    QUOTE_TIME_MILLIS: float | None = None
    TRADE_TIME_MILLIS: float | None = None
    REGULAR_MARKET_TRADE_MILLIS: float | None = None
    SECURITY_STATUS: str | None = None
    ts_recv: float | None = None


#: a symbol no message of its quote service has reached: every field unknown
NO_QUOTE = QuoteRow()


_lock = threading.RLock()
# ticker UPPER -> its row
_by_ticker: dict[str, QuoteRow] = {}
# ticker UPPER -> its minutes built from its rows (calc.forming_bar), written with each row
_built: dict[str, Built] = {}


#: Schwab LEVELONE_EQUITIES sends only the fields that CHANGED since the last message for a
#: symbol. Measured on 4,039 real captured messages (stream_quotes_raw): only 11%
#: carried bid, ask and last together; 17% were ask-only, 15% bid-only, 23% none of the three.
#: So a field absent from a message is UNCHANGED, not missing -- the current value of each
#: field is the last one Schwab sent, and its age is the age of THAT message. The bus's current
#: record of the symbol holds exactly that (stream_spine.MessageBus, `field_ts`), and the plane
#: reads it whole (record_from_level_one_equity).
_PRICE_FIELDS = (
    "BID_PRICE",
    "ASK_PRICE",
    "MARK",
    "OPEN_PRICE",
    "HIGH_PRICE",
    "LOW_PRICE",
    "REGULAR_MARKET_LAST_PRICE",
)
_COUNT_FIELDS = ("BID_SIZE", "ASK_SIZE", "TOTAL_VOLUME")
_CLOCK_FIELDS = ("QUOTE_TIME_MILLIS", "REGULAR_MARKET_TRADE_MILLIS")
#: signed values (any finite number): Schwab's own change of the LAST_PRICE vs the prior close.
#: Measured: NET_CHANGE_PERCENT arrives with every LAST_PRICE; REGULAR_MARKET_CHANGE_PERCENT
#: with every LAST_PRICE in the regular session (SPY 113/113, MU 112/112, PCG 17/17)
#: and outside it only on a full refresh; CHANGE_PERCENT never.
_SIGNED_FIELDS = (
    "NET_CHANGE",
    "NET_CHANGE_PERCENT",
    "FUTURE_CHANGE_PERCENT",
    "REGULAR_MARKET_CHANGE_PERCENT",
)
#: text as sent: Schwab's SECURITY_STATUS (field 32: "Normal, Halted, Closed"), the symbol's own
#: trading status (measured: $SPX Closed outside regular hours, stocks Closed 20:00-04:00 ET, SPY
#: Normal on a Saturday)
_TEXT_FIELDS = ("SECURITY_STATUS",)
#: Schwab's EXCHANGE_NAME (field 25) for an index: its value is calculated, never a trade
#: (measured 2026-12-07: $VIX, $SPX and $NDX "Index", EXCHANGE_ID "0"; SPY and IWM "NYSE Arca",
#: QQQ, META and TSLA "NASDAQ")
INDEX_EXCHANGE = "Index"


def _read_stream_field(name: str, raw: Any) -> float | str | None:
    """Each field as Schwab sent it (AGENTS.md rule 2); a reported 0 is 0."""
    if name in _TEXT_FIELDS:
        return raw if isinstance(raw, str) and raw else None
    if name in _COUNT_FIELDS:
        return schwab_count(raw)
    if name in _CLOCK_FIELDS:
        return schwab_time_ms(raw)
    return schwab_number(raw)


def _sent(item: dict[str, Any]) -> dict[str, float | str | None]:
    """Return each field a LEVELONE_EQUITIES message sent, by Schwab's name, as read.

    The plane's own fields, and the last trade's three from their one reader (last_print); one
    sent as no number is None. A field the message does not carry is not in it.
    """
    own = _PRICE_FIELDS + _COUNT_FIELDS + _CLOCK_FIELDS + _SIGNED_FIELDS + _TEXT_FIELDS
    sent = {name: _read_stream_field(name, item[name]) for name in own if name in item}
    printed: SentPrint = last_print(item)
    if VENDOR_LAST_PRICE in printed:
        sent[VENDOR_LAST_PRICE] = printed[VENDOR_LAST_PRICE]
    if VENDOR_LAST_SIZE in printed:
        sent[VENDOR_LAST_SIZE] = printed[VENDOR_LAST_SIZE]
    if VENDOR_TRADE_TIME in printed:
        sent[VENDOR_TRADE_TIME] = printed[VENDOR_TRADE_TIME]
    return sent


def quote_service(ticker: str) -> str:
    """Return the Schwab service `ticker`'s price row is streamed on: a future's, or a stock's.

    A future is named as Schwab names one, with a leading "/" (instrument_identity.is_future).
    """
    return "LEVELONE_FUTURES" if is_future(ticker) else "LEVELONE_EQUITIES"


def record_from_level_one_equity(ticker: str, item: dict[str, Any], *, received_ts: float) -> bool:
    """Publish a symbol's price row from one version of its Schwab LEVELONE_EQUITIES record.

    Returns True when a plane row was (re)published (_record). A stock's last trade, on the
    exchange Schwab names, is a stock trade; an index's value is no trade.
    """
    stock = item.get("EXCHANGE_NAME") not in (None, INDEX_EXCHANGE)
    return _record(ticker, item, received_ts, stock_trade=stock)


def record_from_level_one_future(future: str, item: dict[str, Any], *, received_ts: float) -> bool:
    """Publish a future's price row from one version of its Schwab LEVELONE_FUTURES record.

    Returns True when a plane row was (re)published (_record). A future's trade is no stock
    trade (a future trades from 6 PM ET, its EXCHANGE_NAME "XCME").
    """
    return _record(future, item, received_ts, stock_trade=False)


def _record(ticker: str, item: dict[str, Any], received_ts: float, *, stock_trade: bool) -> bool:
    """Publish a symbol's price row from one version of its LEVELONE record; True when published.

    `item` is the record whole: each field Schwab has sent of the symbol, the last one sent
    (stream_spine.MessageBus merges each message's fields into it, since Schwab sends changes
    only). A field that is not a number (-999, text, NaN) is not held; a 0 is 0. Spot is
    LAST_PRICE only (MARK never stands in; None until Schwab sends one), and its age is the age
    of the last LAST_PRICE message, never of the bid/ask tick arriving now.

    `received_ts`: the capture daemon's own receive time for this version -- what every
    freshness check judges. `stock_trade`: the record's last trade is a stock's, which is told
    to the session's clock: the day's first one starts its pre-market (session_label).
    """
    t = ticker_storage_key(ticker)  # the plane's key
    if not t:
        return False
    sent = _sent(item)
    if not sent:  # no field the plane reads, an empty message's none among them
        return False
    held = {name: v for name, v in sent.items() if v is not None}
    out = _plane_row(t, held, float(received_ts))
    traded = out.TRADE_TIME_MILLIS
    with _lock:
        _by_ticker[t] = out
        built = next_built(_built.get(t), out.LAST_PRICE, traded)
        if built is not None:
            _built[t] = built
    if stock_trade and traded is not None:
        record_trade(datetime.fromtimestamp(traded / 1000.0, ET))
    for fn in _row_listeners:
        fn(t)
    return True


def _plane_row(t: str, snapshot: dict[str, float | str], rts: float) -> QuoteRow:
    """Return the plane's row of `t`: each field the last one Schwab sent (`snapshot`)."""

    def number(name: str) -> float | None:
        """Return a number field's value (a price, a count, a clock); None when not held."""
        v = snapshot.get(name)
        return v if isinstance(v, float | int) else None

    status = snapshot.get("SECURITY_STATUS")
    return QuoteRow(
        ticker=t,
        LAST_PRICE=number(VENDOR_LAST_PRICE),
        BID_PRICE=number("BID_PRICE"),
        ASK_PRICE=number("ASK_PRICE"),
        MARK=number("MARK"),
        BID_SIZE=number("BID_SIZE"),
        ASK_SIZE=number("ASK_SIZE"),
        LAST_SIZE=number(VENDOR_LAST_SIZE),
        TOTAL_VOLUME=number("TOTAL_VOLUME"),
        OPEN_PRICE=number("OPEN_PRICE"),
        HIGH_PRICE=number("HIGH_PRICE"),
        LOW_PRICE=number("LOW_PRICE"),
        # the regular session's last trade: it stands from that session's close, while LAST_PRICE
        # goes on with the extended hours' trades (today's daily candle closes on it)
        REGULAR_MARKET_LAST_PRICE=number("REGULAR_MARKET_LAST_PRICE"),
        # the day's change, Schwab's own (0 hops): REGULAR_MARKET_CHANGE_PERCENT is the regular
        # session's vs the prior close; Schwab sets it to 0 at the open and holds the session's
        # last value until the next open (recorded 2026-12-03/04: SPY +0.04331 from Thursday's
        # close through Friday's 07:40 ET refresh, 0 at 09:29:58 ET). NET_CHANGE_PERCENT is the
        # last price's, extended hours included, against a CLOSE_PRICE Schwab moves to the day's
        # close after it: an index, which trades no extended hours, reads 0 from then on
        REGULAR_MARKET_CHANGE_PERCENT=number("REGULAR_MARKET_CHANGE_PERCENT"),
        NET_CHANGE_PERCENT=number("NET_CHANGE_PERCENT"),
        # a future's own (Schwab sends it no NET_CHANGE_PERCENT)
        FUTURE_CHANGE_PERCENT=number("FUTURE_CHANGE_PERCENT"),
        NET_CHANGE=number("NET_CHANGE"),
        QUOTE_TIME_MILLIS=number("QUOTE_TIME_MILLIS"),  # TRADE_TIME_MILLIS never stands in
        # the exchange time of the last trade: the clock a LAST_PRICE tick belongs to (candles)
        TRADE_TIME_MILLIS=number(VENDOR_TRADE_TIME),
        # the time of the regular session's last trade: REGULAR_MARKET_LAST_PRICE's own
        REGULAR_MARKET_TRADE_MILLIS=number("REGULAR_MARKET_TRADE_MILLIS"),
        SECURITY_STATUS=status if isinstance(status, str) else None,
        ts_recv=rts,
    )


#: callables told the ticker of every published row, in the process that owns this plane: the
#: capture daemon's browser push (live_ui).
_row_listeners: list[Callable[[str], object]] = []


def add_row_listener(fn: Callable[[str], object]) -> None:
    """Tell `fn` the ticker of every published row from now on (each listener added once)."""
    _row_listeners.append(fn)


def remove_row_listener(fn: Callable[[str], object]) -> None:
    """Stop telling `fn`, a listener added (add_row_listener)."""
    _row_listeners.remove(fn)


def get_quote(ticker: str) -> QuoteRow:
    """Return the ticker's row (NO_QUOTE: no message of its quote service has reached it)."""
    t = ticker_storage_key(ticker)  # the plane's key, the same as the write's
    with _lock:
        return _by_ticker.get(t, NO_QUOTE)


def built_minutes(ticker: str) -> tuple[BuiltMinute, ...]:
    """Return the minutes built from the ticker's rows, oldest first (calc.forming_bar)."""
    t = ticker_storage_key(ticker)
    with _lock:
        return _built[t].built_minutes if t in _built else ()


#: The daemon sends its status every second; the daemon, and everything it streams, is live
#: only while the latest one was stamped within this of the time judged. The one liveness limit.
FEED_HEARTBEAT_MAX_AGE_SEC: float = 3.0


class SignInLine(TypedDict):
    """The header's Schwab sign-in (capture.sign_in_line): its cell, its alert, why, its class."""

    word: str
    line: str
    why: str
    cls: str


class LeftOutLine(TypedDict):
    """The header's count of what the program left out (live_ui.left_out_line): line, why, class."""

    line: str
    why: str
    cls: str


class DaemonStatus(TypedDict):
    """The daemon's status at `ts` (capture's status), what the console is told every second.

    The header's clock, day and session (its code and its word); the Schwab socket and why it is
    down; the watchlist;
    the chain sweep's round, its start and why it waits; the symbols held per service; each
    service's age (HealthRegistry.report); the Recorder's state; the sign-in; and the console's
    counts of what it failed to apply.
    """

    status_ts: float
    market_session: str
    market_session_text: str
    schwab_socket_open: bool
    schwab_down: str | None
    watchlist: list[str]
    chain_round_sec: float | None
    chains_began: float | None
    chains_waiting: str | None
    held_symbols: dict[str, list[str]]
    health: dict[str, ServiceAge]
    writer: WriterStatus | None
    sign_in: SignInLine | None
    apply_failures: int
    tick_failures: int


class Beat(DaemonStatus):
    """One heartbeat as live_ui sends it: the status with this server's own page counts.

    `page_socket` holds the pages, the rows sent and the frames refused; `left_out` is None when
    nothing was left out.
    """

    page_socket: dict[str, int]
    left_out: LeftOutLine | None


@dataclass(frozen=True)
class _Beat:
    """One daemon status (its heartbeat): its stamp, the status and the symbols it holds.

    `held_symbols` is per Schwab service.
    """

    status_ts: float
    beat: Beat
    held_symbols: dict[str, frozenset[str]]


#: The daemon's statuses, oldest first, written by record_feed_heartbeat only: the newest, and
#: every one still in force at a time within the live limit before it (feed_now).
_beats: deque[_Beat] = deque()


def record_feed_heartbeat(msg: Beat) -> None:
    """Apply one daemon heartbeat (capture.Daemon.status, live_ui's beat).

    It is judged by the time the daemon stamped it (`status_ts`), never by when it arrived: a
    status that waited is as old as it is (docs/DATA_FLOW.md §2 D5). A status goes once the next
    one is stamped at or before the live limit before the newest: every time within the live limit
    of the newest still finds the status in force at it, and a time judged earlier is that late,
    not live.
    """
    held = {
        svc: frozenset(ticker_storage_key(s) for s in syms)
        for svc, syms in msg["held_symbols"].items()
    }
    beat = _Beat(float(msg["status_ts"]), msg, held)
    with _lock:
        _beats.append(beat)
        while (
            len(_beats) > 1 and _beats[1].status_ts <= beat.status_ts - FEED_HEARTBEAT_MAX_AGE_SEC
        ):
            _beats.popleft()


def last_beat() -> Beat | None:
    """Return the latest status the daemon sent, current or not; None until one arrives.

    What it reported stands while a beat is late or missing (its watchlist, its last round of
    chains); whether it is live is daemon_status's.
    """
    with _lock:
        return _beats[-1].beat if _beats else None


def watchlist() -> list[str] | None:
    """Return the watchlist: the tickers the capture daemon asks Schwab for.

    The list the daemon's latest heartbeat carries (each carries one, DaemonStatus); a late or
    missing heartbeat keeps the last beat's. None until the daemon's first heartbeat.
    """
    st = last_beat()
    return None if st is None else list(st["watchlist"])


@dataclass(frozen=True)
class FeedNow:
    """One read of the daemon's heartbeat at a time.

    `beat` is None when the beat in force is not current. `held_symbols` is the symbols on the
    beat in force: they stand when it is too old. With no beat in force, neither.
    """

    beat: Beat | None
    held_symbols: dict[str, frozenset[str]]


def feed_now(now: float) -> FeedNow:
    """Read the daemon's heartbeat in force at `now`, once.

    The beat in force is the latest stamped at or before `now`, as an as-of join takes a series'
    value at a time (docs/SOURCES.md as-of-join): a beat stamped after `now` is a later moment, and
    the one before it still answers for `now`. Current only when it is not older than
    FEED_HEARTBEAT_MAX_AGE_SEC. A beat that is too old is not live, and the symbols it named still
    stand.
    """
    with _lock:
        beat = max(
            (b for b in reversed(_beats) if b.status_ts <= now),
            key=lambda b: b.status_ts,
            default=None,
        )
    if beat is None:
        return FeedNow(None, {})
    current = now - beat.status_ts < FEED_HEARTBEAT_MAX_AGE_SEC
    return FeedNow(beat.beat if current else None, dict(beat.held_symbols))


def feed_up(feed: FeedNow) -> bool:
    """Whether `feed` is a current heartbeat reporting the Schwab socket open."""
    return feed.beat is not None and feed.beat["schwab_socket_open"]


def daemon_status(now: float) -> Beat | None:
    """Return the daemon's latest status while its heartbeat is current at `now`, else None."""
    return feed_now(now).beat


#: why an option is not live, by whether its own market is open (time_et.options_open); None: no
#: chain held lists it, so its market is not known
_OPTION_HOURS_WHY: dict[bool | None, str | None] = {
    True: None,
    False: "outside Schwab's option market hours",
    None: "no chain held lists this contract",
}


def option_market(symbol: str) -> str | None:
    """Return contract `symbol`'s option market (EQO, IND): its chain's ticker's.

    The ticker is the one whose chain Schwab listed it in (level_store.listing_ticker), its market
    time_et.option_close_product's; None while no chain held lists it.
    """
    tk = listing_ticker(symbol)
    return None if tk is None else option_close_product(tk)


def not_trading(symbol: str, service: str, now: float, market: str | None) -> str | None:
    """Why `symbol`'s values on Schwab `service` are not live at `now`, or None in a valid session.

    A stock's, an index's or an option's session is time_et.session_label's. Why: no valid
    session, that /markets answer not held, for an option its own option market (`market`,
    option_market) not known or closed (time_et.options_open), or for a stock, an index or a
    future Schwab's own SECURITY_STATUS for it Closed or Halted. A future trades outside the
    stock market's hours, and its status is all Schwab says of its own (recorded 2026-12-28: /ES
    Closed at 4:00 PM CT, Auction at 4:45, Normal at 5:00; Closed from Friday's close to Sunday).
    """
    at = datetime.fromtimestamp(now, ET)
    if service not in FUTURES_SERVICES:
        session = session_label(at)
        if session == UNKNOWN:
            return "the market session is unknown"
        if session == CLOSED:
            return "outside Schwab's market hours"
    if service in OPTION_SERVICES:
        return _OPTION_HOURS_WHY[None if market is None else options_open(at, market)]
    t = ticker_storage_key(symbol)
    status = get_quote(t).SECURITY_STATUS
    return f"Schwab marks {display_symbol(t)} {status}" if status in ("Closed", "Halted") else None


def live_state(symbol: str, service: str, now: float) -> tuple[str, str | None]:
    """Apply THE live rule, for every streamed value.

    Return `symbol`'s state on Schwab `service` at `now` and why it is not live
    (docs/DATA_FLOW.md §2 D5). LIVE while it is updating: the daemon's heartbeat current
    (feed_now) reporting the Schwab socket open, the symbol held on that service, and a valid
    session (not_trading). OFFLINE while the feed itself is down; NOT LIVE while the feed is
    up and this symbol is not held or no session is valid. The last values stand either way.

    Not "did a value arrive recently": Schwab sends a field only when it CHANGES (measured: 11%
    of 4,039 messages carried bid+ask+last together), so a quiet symbol's unchanged value is its
    current value; judging by arrival age blanks quiet names on a healthy feed.
    """
    market = option_market(symbol) if service in OPTION_SERVICES else None
    return _judge(feed_now(now), symbol, service, now, market)


def held_option_symbols(
    listed: Collection[str], now: float, feed: FeedNow | None = None
) -> list[str]:
    """Every contract of a ticker's chain (`listed`) on the daemon's latest LEVELONE_OPTIONS beat.

    A missing or too-old beat keeps that set; it does not say the feed is live.
    `feed` is one read of that heartbeat; omitted, this call reads it.
    """
    if feed is None:
        feed = feed_now(now)
    opts = feed.held_symbols.get("LEVELONE_OPTIONS")
    if not opts:
        return []
    # each of `listed` looked up in the beat's set, never the beat's thousands in `listed`, which
    # a caller may pass as a list
    return [sym for sym in listed if sym in opts]


def live_symbols(
    feed: FeedNow, ticker: str, symbols: Iterable[str], service: str, now: float
) -> set[str]:
    """Return `ticker`'s option contracts (`symbols`) live on Schwab `service` at `now`.

    By the live rule, on one read of the heartbeat (`feed`), each in its chain's option market
    (time_et.option_close_product of `ticker`).
    """
    market = option_close_product(ticker)
    return {s for s in symbols if _judge(feed, s, service, now, market)[0] == LIVE}


def _judge(
    feed: FeedNow, symbol: str, service: str, now: float, market: str | None
) -> tuple[str, str | None]:
    if not feed_up(feed):
        # the session as the header says it (time_et.SESSION_WORDS), one word for one state
        session = SESSION_WORDS[session_label(datetime.fromtimestamp(now, ET))]
        return OFFLINE, f"Schwab's {SERVICE_WORDS[service]} feed down during {session}"
    t, held = ticker_storage_key(symbol), feed.held_symbols.get(service)
    if not t or held is None or t not in held:  # the heartbeat says Schwab delivers it, or not
        return NOT_LIVE, f"{display_symbol(t)} is not streamed on Schwab's {SERVICE_WORDS[service]}"
    why = not_trading(symbol, service, now, market)
    return (LIVE, None) if why is None else (NOT_LIVE, why)


def feed_live_for(symbol: str, service: str, now: float) -> bool:
    """Whether `symbol` on Schwab `service` is live at `now` (live_state)."""
    return live_state(symbol, service, now)[0] == LIVE


def outage(symbol: str, service: str, now: float) -> str | None:
    """Why `symbol` on Schwab `service` is not live at `now`, or None when it is (live_state)."""
    return live_state(symbol, service, now)[1]
