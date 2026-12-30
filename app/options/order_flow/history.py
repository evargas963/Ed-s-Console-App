"""The recent books and imbalance readout values, and the option tape's rows.

The recent books (the book heatmap) and the imbalance readout's one-second values (the Liquidity
card), in the console's memory: fed by the console's intake as the daemon pushes each record
(app.options.order_flow.streaming), never read from the database (docs/DATA_FLOW.md §2 D6).
The options tape is drawn from the live state's prints (state.push_level_one keeps each once).
The database keeps the whole history.
"""

from __future__ import annotations

import itertools
import logging
import threading
from collections import defaultdict, deque
from collections.abc import Mapping
from typing import Literal, TypedDict

from calc.l1_trade_observation import KeptPrint, TradePrint
from calc.order_flow import OF_LEAN_KEPT_SEC, Book, Readout
from instrument_identity import ticker_storage_key
from live_market_plane import SERVICE_WORDS
from numeric_contract import (
    count_text,
    dollars_text,
    greek_text,
    iv_text,
    price_text,
    strike_text,
)
from option_contract import OptionContract, StreamedGreeks, StreamedTop
from push.answers import NotAvailable, not_available
from time_et import ct_clock, ct_label, ct_ticks, expiration_text

log = logging.getLogger(__name__)

#: how long a venue's books are kept (the heatmap route's longest window)
BOOKS_KEPT_SEC = 240 * 60

#: one side of a kept book: each level's (price, TOTAL_VOLUME), as Schwab sent them
Side = tuple[tuple[float, float], ...]
#: a kept book: (Schwab's BOOK_TIME in seconds, bid levels, ask levels)
KeptBook = tuple[float, Side, Side]


class Cell(TypedDict):
    """One cell of the book heatmap: its time bucket, price, each side's size, the side shown."""

    bucket: int
    level_price: float
    #: the book level's price as the screen shows it (numeric_contract.price_text): the price the
    #: cell's sizes rest at, which a readout of the cell names
    level_price_text: str
    BIDS_TOTAL_VOLUME: float | None
    ASKS_TOTAL_VOLUME: float | None
    #: each side's size as the screen shows it (numeric_contract.count_text)
    BIDS_TOTAL_VOLUME_text: str | None
    ASKS_TOTAL_VOLUME_text: str | None
    dominant_side: str


#: where a print landed against the bid and ask in force when it traded (quoted): at one of them,
#: between them, below the bid, above the ask; NO_QUOTE when no quote in force is known
AT_BID, AT_ASK, INSIDE_SPREAD = "at_bid", "at_ask", "inside_spread"
BELOW_BID, ABOVE_ASK, NO_QUOTE = "outside_spread_low", "outside_spread_high", "unknown"
#: each of them as the tape's "vs Market" column says it (tape_row); no words where it is not known
LANDED_TEXT: dict[str, str | None] = {
    AT_BID: "at bid",
    AT_ASK: "at ask",
    INSIDE_SPREAD: "inside",
    BELOW_BID: "below bid",
    ABOVE_ASK: "above ask",
    NO_QUOTE: None,
}


class TapeRow(TypedDict):
    """One kept print as Options Time & Sales shows it (tape_row).

    Schwab's trade time and that time in CT, the contract, the trade and what it was kept with
    (the quote in force, the day's volume, the volatility and delta), where it landed
    (`landed`), the contract's terms and open interest, its premium, and each as the
    screen shows it: where it landed in the "vs Market" column's words (LANDED_TEXT).
    """

    TRADE_TIME_MILLIS: int | None
    TRADE_TIME_MILLIS_text: str | None
    key: str
    BID_PRICE: float | None
    BID_SIZE: float | None
    ASK_PRICE: float | None
    ASK_SIZE: float | None
    LAST_PRICE: float
    LAST_SIZE: float | None
    TOTAL_VOLUME: float | None
    VOLATILITY: float | None
    DELTA: float | None
    landed: str
    expirationDate: str | None
    #: the expiry as the tape labels it (time_et.expiration_text); None without one
    expirationDate_text: str | None
    putCall: str | None
    strikePrice: float | None
    openInterest: float | None
    premium: float | None
    strikePrice_text: str | None
    BID_PRICE_text: str | None
    ASK_PRICE_text: str | None
    LAST_PRICE_text: str | None
    DELTA_text: str | None
    premium_text: str | None
    BID_SIZE_text: str | None
    ASK_SIZE_text: str | None
    LAST_SIZE_text: str | None
    TOTAL_VOLUME_text: str | None
    openInterest_text: str | None
    VOLATILITY_text: str | None
    landed_text: str | None


class BookHeatmap(TypedDict):
    """The heatmap of one venue's recent books (book_heatmap_for_ticker)."""

    ticker: str
    venue: str
    available: Literal[True]
    since_ts: float
    until_ts: float
    since_ts_text: str
    until_ts_text: str
    n_buckets: int
    bucket_sec: float
    #: each time bucket's start, by the cells' `bucket`: its time, as the screen shows it, and as
    #: the chart's time axis marks it (time_et.ct_ticks)
    bucket_ts: list[float]
    bucket_ct: list[str]
    bucket_ticks: list[list[str]]
    display_lo: float
    display_hi: float
    max_size: float
    rows_scanned: int
    #: the grid's caption, whole: how many books, the window in Schwab's book times, and that no
    #: cell is interpolated
    window_said: str
    cells: list[Cell]
    method: str


def quoted(
    trade: TradePrint, received: float, top: StreamedTop, streamed: StreamedGreeks
) -> KeptPrint:
    """Return `trade` as the tape keeps it.

    With `received`, when the daemon received the message that carried it; the quote in force
    when it traded (`top`: calc.l1_trade_observation.quote_in_force, never the quote that
    followed the trade); the record's streamed volume, volatility and delta (`streamed`); and
    `landed`: only where the trade landed against that bid and ask (no aggressor side); NO_QUOTE
    when no quote in force is known, or it is crossed (its bid above its ask: no one place
    lies between them, and a price can be under the bid and over the ask at once).
    """
    bid, ask = top.BID_PRICE, top.ASK_PRICE
    landed = NO_QUOTE
    if bid is not None and ask is not None and bid <= ask:
        if bid >= trade.LAST_PRICE:
            landed = AT_BID if bid == trade.LAST_PRICE else BELOW_BID
        elif ask <= trade.LAST_PRICE:
            landed = AT_ASK if ask == trade.LAST_PRICE else ABOVE_ASK
        else:
            landed = INSIDE_SPREAD
    return KeptPrint(
        LAST_PRICE=trade.LAST_PRICE,
        LAST_SIZE=trade.LAST_SIZE,
        TRADE_TIME_MILLIS=trade.TRADE_TIME_MILLIS,
        ts_recv=received,
        BID_PRICE=bid,
        BID_SIZE=top.BID_SIZE,
        ASK_PRICE=ask,
        ASK_SIZE=top.ASK_SIZE,
        TOTAL_VOLUME=streamed.TOTAL_VOLUME.sent_value,
        VOLATILITY=streamed.VOLATILITY.sent_value,
        DELTA=streamed.DELTA.sent_value,
        landed=landed,
        LAST_MIC_ID=trade.LAST_MIC_ID,
    )


def tape_row(symbol: str, kept: KeptPrint, contract: OptionContract) -> TapeRow:
    """Return a print the live state kept of contract `symbol` as Options Time & Sales shows it.

    With its contract's terms: expiry, side, strike and open interest are the chain record's
    (option_contract.read_contract, the one reader of them); premium = LAST_PRICE x LAST_SIZE x
    that record's multiplier, unknown without a size or a multiplier. Each Schwab value is served
    under Schwab's name, its text under that name and `_text`. Its time is Schwab's
    TRADE_TIME_MILLIS as sent (None: the message carried none), and `TRADE_TIME_MILLIS_text`
    that time as the screen shows it (time_et.ct_clock); the receive time is not served.
    """
    size, mult, ms = kept.LAST_SIZE, contract.multiplier, kept.TRADE_TIME_MILLIS
    premium = None if size is None or mult is None else kept.LAST_PRICE * size * mult
    return {
        "TRADE_TIME_MILLIS": ms,
        "TRADE_TIME_MILLIS_text": None if ms is None else ct_clock(ms / 1000),
        "key": symbol,
        "BID_PRICE": kept.BID_PRICE,
        "BID_SIZE": kept.BID_SIZE,
        "ASK_PRICE": kept.ASK_PRICE,
        "ASK_SIZE": kept.ASK_SIZE,
        "LAST_PRICE": kept.LAST_PRICE,
        "LAST_SIZE": size,
        "TOTAL_VOLUME": kept.TOTAL_VOLUME,
        "VOLATILITY": kept.VOLATILITY,
        "DELTA": kept.DELTA,
        "landed": kept.landed,
        "expirationDate": (x := contract.expirationDate),
        "expirationDate_text": None if x is None else expiration_text(x),
        "putCall": contract.putCall,
        "strikePrice": contract.strikePrice,
        "openInterest": contract.openInterest,
        "premium": premium,
        # the strike, the prices, the premium, the sizes, the day's volume, open interest, IV and
        # delta as the screen shows them
        "strikePrice_text": strike_text(contract.strikePrice),
        "BID_PRICE_text": price_text(kept.BID_PRICE),
        "ASK_PRICE_text": price_text(kept.ASK_PRICE),
        "LAST_PRICE_text": price_text(kept.LAST_PRICE),
        "DELTA_text": greek_text(kept.DELTA),
        "premium_text": dollars_text(premium),
        "BID_SIZE_text": count_text(kept.BID_SIZE),
        "ASK_SIZE_text": count_text(kept.ASK_SIZE),
        "LAST_SIZE_text": count_text(size),
        "TOTAL_VOLUME_text": count_text(kept.TOTAL_VOLUME),
        "openInterest_text": count_text(contract.openInterest),
        "VOLATILITY_text": iv_text(kept.VOLATILITY),
        "landed_text": LANDED_TEXT[kept.landed],
    }


#: The default price window drops this share of displayed size at each end: one thin resting order
#: far from the touch would otherwise stretch the axis. It sets the default view only: every cell
#: is served, and the chart rescales past it.
DISPLAY_TAIL_SHARE = 0.01


def _display_window(cells: list[Cell]) -> tuple[float, float]:
    """Return (lo, hi), the price window of displayed size, trimmed at each end.

    It holds all but DISPLAY_TAIL_SHARE of displayed size at each end, by one rule at both
    (_window_edge), so a wall at the top price is kept as one at the bottom is. When every size
    is at one price, lo equals hi; the chart's library pads a one-price range (Lightweight Charts
    widens it by five of its price steps each side).
    """
    totals: dict[float, float] = {}
    for c in cells:
        totals[c["level_price"]] = totals.get(c["level_price"], 0.0) + sum(
            v for v in (c["BIDS_TOTAL_VOLUME"], c["ASKS_TOTAL_VOLUME"]) if v is not None
        )
    prices = sorted(totals)
    whole = sum(totals.values())
    if not whole:
        return prices[0], prices[-1]
    return _window_edge(prices, totals, whole), _window_edge(prices[::-1], totals, whole)


def _window_edge(prices: list[float], totals: dict[float, float], whole: float) -> float:
    """Return the first of `prices`, in their order, whose running size reaches the tail share.

    DISPLAY_TAIL_SHARE of `whole`, the sum of every price's: one end of the window, from the
    bottom or from the top. The running size over every price is `whole`, so one price reaches it.
    """
    running = itertools.accumulate(totals[px] for px in prices)
    return next(px for px, cum in zip(prices, running) if cum / whole >= DISPLAY_TAIL_SHARE)


class RecentBooks:
    """Per (ticker, venue): its books for BOOKS_KEPT_SEC, one per second.

    The newest in that second, each as (Schwab's BOOK_TIME in seconds, bid levels, ask levels):
    a book is placed at the time Schwab gives it, not when it arrived. A book with no level
    (after the close Schwab keeps sending empty ones) is not kept, so the window ends at the
    last real one. A book with no BOOK_TIME, or one older than the newest kept (neither seen on
    NYSE_BOOK or NASDAQ_BOOK), has no place on this time axis: it is logged and not kept.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._books: dict[tuple[str, str], deque[KeptBook]] = {}

    def record(self, ticker: str, venue: str, book: Book) -> None:
        sym = ticker_storage_key(ticker)  # a book is read only for a symbol (State's push_book)
        bids, asks = tuple(book.pairs("BIDS")), tuple(book.pairs("ASKS"))
        if not bids and not asks:
            return
        with self._lock:
            held = self._books.setdefault((sym, venue), deque())
            if book.BOOK_TIME is None or (held and held[-1][0] > book.BOOK_TIME / 1000.0):
                log.warning(
                    "%s %s book not placed on the heatmap: BOOK_TIME %s, newest kept %s",
                    sym,
                    venue,
                    book.BOOK_TIME,
                    held[-1][0] if held else None,
                )
                return
            kept = (book.BOOK_TIME / 1000.0, bids, asks)
            if held and int(held[-1][0]) == int(kept[0]):
                held[-1] = kept
            else:
                held.append(kept)
            while held[0][0] < kept[0] - BOOKS_KEPT_SEC:
                held.popleft()

    def window(self, ticker: str, venue: str, minutes: float) -> list[KeptBook]:
        """Return the books of the `minutes` ending at the newest one, oldest first."""
        key = (ticker_storage_key(ticker), venue)
        with self._lock:
            held = list(self._books[key]) if key in self._books else []
        return [b for b in held if b[0] >= held[-1][0] - minutes * 60.0] if held else []

    def clear(self) -> None:
        """Drop every ticker's books (state.clear_all_live_state, the console's stop)."""
        with self._lock:
            self._books.clear()


class RecentLean:
    """Per ticker: the imbalance readout of both books and their composite, one per second.

    The readout is engine.book_readout's, computed once as each book arrives, one per second
    (the newest in that second), as (the newest BOOK_TIME of its books, readout): the Liquidity
    card's newest readout, and its zone hold and lean series. Kept for engine.OF_LEAN_KEPT_SEC
    before the newest, and the one before that, which still stands then. Owner: the console's
    intake (streaming._ingest_pushed); while it receives no book, the last readout stands and the
    live rule marks it not live. It is per ticker over both venues, where RecentBooks is per
    venue.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # every ticker's series, empty until its first readout
        self._points: defaultdict[str, deque[tuple[float, Mapping[str, Readout]]]] = defaultdict(
            deque
        )

    def record(self, ticker: str, sent: float | None, readout: Mapping[str, Readout]) -> None:
        """Keep `readout`, of books Schwab timed `sent` at the newest (BOOK_TIME, in seconds).

        One with no time of Schwab's is not kept, and logged: its second is not known.
        """
        sym = ticker_storage_key(ticker)
        if not sym:
            return
        if sent is None:
            log.warning("%s book readout with no time of Schwab's not kept", sym)
            return
        point = (float(sent), readout)
        with self._lock:
            held = self._points[sym]
            if held and int(held[-1][0]) == int(point[0]):
                held[-1] = point
            else:
                held.append(point)
            while len(held) > 1 and held[1][0] <= point[0] - OF_LEAN_KEPT_SEC:
                held.popleft()

    def points(self, ticker: str) -> list[tuple[float, Mapping[str, Readout]]]:
        """Return the ticker's kept values, oldest first."""
        with self._lock:
            return list(self._points[ticker_storage_key(ticker)])

    def clear(self) -> None:
        """Drop every ticker's values (state.clear_all_live_state, the console's stop)."""
        with self._lock:
            self._points.clear()


#: the recent books and imbalance values, fed by the console's intake
BOOKS = RecentBooks()
LEAN = RecentLean()


def _dominant(bid: float | None, ask: float | None) -> str:
    """Return the displayed side at a price and bucket (the cell's colour).

    The one Schwab sent, or the larger of the two.
    """
    match bid, ask:
        case _, None:
            return "BID"
        case None, _:
            return "ASK"
        case _:
            return "BID" if bid > ask else "ASK" if ask > bid else "EVEN"


def _heatmap_cells(
    rows: list[KeptBook], t0: float, bucket_sec: float, n_buckets: int
) -> list[Cell]:
    """Return the books `rows` binned into time buckets x price, by bucket then price.

    A cell is the LAST observed size at that price within the bucket, each side as sent.
    """
    # each cell's [bid size, ask size]
    cells: dict[tuple[int, float], list[float | None]] = {}
    for ts_recv, bids, asks in rows:
        bucket = min(n_buckets - 1, int((ts_recv - t0) / bucket_sec))
        for side, levels in enumerate((bids, asks)):
            for px, vol in levels:
                # a side Schwab sent no level for at this price stays absent, never 0
                cells.setdefault((bucket, px), [None, None])[side] = vol
    return sorted(
        (
            {
                "bucket": k[0],
                "level_price": k[1],
                "level_price_text": price_text(k[1]),
                "BIDS_TOTAL_VOLUME": bid,
                "ASKS_TOTAL_VOLUME": ask,
                "BIDS_TOTAL_VOLUME_text": count_text(bid),
                "ASKS_TOTAL_VOLUME_text": count_text(ask),
                "dominant_side": _dominant(bid, ask),
            }
            for k, (bid, ask) in cells.items()
        ),
        key=lambda c: (c["bucket"], c["level_price"]),
    )


def book_heatmap_for_ticker(
    ticker: str, venue: str, *, minutes: float = 60.0, books: RecentBooks = BOOKS
) -> BookHeatmap | NotAvailable:
    """Return the book-depth heatmap for one Schwab book of a ticker, `venue`.

    `venue` is NYSE_BOOK or NASDAQ_BOOK; the two are never merged. Its recent books binned into
    a time x price grid, a cell the LAST observed size at that price within the bucket -- never
    a sum (a book is a full snapshot, so an unchanged resting level comes again with every other
    change). Every time is Schwab's BOOK_TIME (seconds): the window ends at the newest book's,
    never the wall clock, so outside market hours the last real session shows with its own
    time. No interpolated cell. With no book to draw: that there is none, and why
    (push.answers.not_available).
    """
    sym = ticker_storage_key(ticker)
    if not sym:
        return not_available(ticker, "empty ticker")
    rows = books.window(sym, venue, minutes)
    if not rows:
        return not_available(
            sym, f"no {SERVICE_WORDS[venue]} with a price level since the console started"
        )

    t0 = rows[0][0]
    span = rows[-1][0] - t0  # binning floors at 1s below; no invented span
    n_buckets = 90
    bucket_sec = max(1.0, span / n_buckets)
    cell_list = _heatmap_cells(rows, t0, bucket_sec, n_buckets)
    display_lo, display_hi = _display_window(cell_list)
    starts = [t0 + i * bucket_sec for i in range(n_buckets)]
    return {
        "ticker": sym,
        "venue": venue,
        "available": True,
        "since_ts": t0,
        "until_ts": rows[-1][0],
        # the window as the screen shows it
        "since_ts_text": ct_label(t0),
        "until_ts_text": ct_label(rows[-1][0]),
        "n_buckets": n_buckets,
        "bucket_sec": bucket_sec,
        "bucket_ts": starts,
        "bucket_ct": [ct_label(t) for t in starts],
        "bucket_ticks": [ct_ticks(t) for t in starts],
        # the default price window, and the largest displayed size (the colour scale's top)
        "display_lo": display_lo,
        "display_hi": display_hi,
        "max_size": max(
            v
            for c in cell_list
            for v in (c["BIDS_TOTAL_VOLUME"], c["ASKS_TOTAL_VOLUME"])
            if v is not None
        ),
        "rows_scanned": len(rows),
        "window_said": (
            f"{count_text(len(rows))} books · {ct_label(t0)} – {ct_label(rows[-1][0])}, "
            "Schwab's book times — every cell is a captured book tick; nothing is interpolated "
            "between ticks."
        ),
        "cells": cell_list,
        "method": (
            "the venue's books in the console's memory, one per second, in the window "
            "ending at the newest, binned into time columns by the book's bid and ask prices; "
            "a cell is the last size seen at that price within the column, never summed across "
            "repeated observations of the same resting size."
        ),
    }
