"""The `option_book` panel: Options Level II of one expiry, its summary and the options lean.

Read from State: one expiry of the published chain with each contract's newest values, as the
chain screens show them (push.chain.expiry_asked), each contract's newest OPTIONS_BOOK (the
order-flow state), the daemon's heartbeat and the live price. Computed once by calc.option_book;
every text is formatted here. Sent again on each streamed quote or book of the ticker or its
contracts (server.FLOW_PANELS, OPTION_PANELS) and on each publication of its levels
(server.LEVELS_PANELS). The Options Level II subview asks it at the selected expiry, the Trade
Desk's Options Positioning card at the front one.
"""

from __future__ import annotations

from typing import Literal, TypedDict

import live_market_plane as lmp
from app.options.order_flow.state import newest_book
from calc.option_book import (
    NEEDLE_SWING_DEG,
    ZONE_EDGES,
    ZONES,
    BookRow,
    BookSummary,
    Lean,
    Leg,
    Split,
    book_rows,
    leg,
    scales,
    summary,
)
from calc.order_flow import STATE_WORDS, Book, book_age_sec
from calc.terrain_engine import nearest_strike
from numeric_contract import count_text, share_text, signed_text, strike_text
from push.answers import NotAvailable, not_available
from push.asked import PanelAsk
from push.chain import expiry_asked
from push.spot import resolve_spot
from push.strike_rows import MARK_LABELS, Mark, WindowView, window, window_asked
from push.verdict import LevelsVerdict, state_said
from time_et import age_text, ct_label, expiration_text, when_age

#: Schwab's service for an option contract's book
OPTIONS_BOOK = "OPTIONS_BOOK"
#: the lean's dial at the needle's angles: a lean of -1, each edge between two zones, and +1
ZONE_BOUNDS_DEG = [b * NEEDLE_SWING_DEG for b in (-1.0, *ZONE_EDGES, 1.0)]


class ServedLeg(TypedDict):
    """One contract's cells as the page draws them (_served_leg).

    Its resting bid and ask and its volume today, each with its text (None: not known); whether
    its book is live by the one live rule (None: no book held), and the book's time with its age.
    """

    symbol: str
    resting_bid: float | None
    resting_ask: float | None
    TOTAL_VOLUME: float | None
    resting_bid_text: str | None
    resting_ask_text: str | None
    TOTAL_VOLUME_text: str | None
    book_live: bool | None
    book_when_text: str | None


class ServedBookRow(TypedDict):
    """One row of the Book as the page draws it (_served_row).

    A strike with its text, whether the row is in the summary (`summed`: its call and its put
    both have a book), its mark when it is the row at the price, and its call's and its put's
    cells (None: none listed).
    """

    strikePrice: float
    strikePrice_text: str
    summed: bool
    marks: list[Mark]
    call: ServedLeg | None
    put: ServedLeg | None


class ServedSplit(TypedDict):
    """One summary bar as served (_served_split): its two totals and their shares, with texts."""

    left: float | None
    right: float | None
    left_share: float | None
    right_share: float | None
    left_text: str | None
    right_text: str | None
    left_share_text: str | None
    right_share_text: str | None


class ServedLean(TypedDict):
    """The options lean as served (_served_lean).

    Its value, its zone (`zone_index`: its place among `zones`) and the needle's angle, then its
    three readings, each with its text. None where the calculator has none.
    """

    lean_value: float | None
    lean_value_text: str | None
    zone: str | None
    zone_index: int | None
    needle_deg: float | None
    calls_reading: float | None
    calls_reading_text: str | None
    puts_reading: float | None
    puts_reading_text: str | None
    volume_reading: float | None
    volume_reading_text: str | None


class BarScales(TypedDict):
    """Each bar's full length: the rows' largest resting size and their largest volume."""

    resting: float | None
    max_volume: float | None


class ServedSummary(TypedDict):
    """The summary as served: which strikes it sums and leaves out, in words, and its three bars."""

    summed_text: str
    left_out_text: str | None
    calls_bar: ServedSplit
    puts_bar: ServedSplit
    volume_bar: ServedSplit


class OptionBookPanel(LevelsVerdict):
    """The `option_book` panel (option_book): Options Level II of one expiry.

    The expiry answered, the levels' verdict, the window's view, the rows with their bars'
    scales, the summary, the lean with its zones' names, and the books' state: how many
    contracts shown have one, whether they are live (or that none is held), why not, and the
    oldest one's time. The live price is not served here: the row at it carries its mark.
    """

    ticker: str
    available: Literal[True]
    expirationDate: str | None
    #: the expiry as the subview's context line names it (time_et.expiration_text)
    expirationDate_text: str | None
    view: WindowView
    rows: list[ServedBookRow]
    scales: BarScales
    book_summary: ServedSummary
    options_lean: ServedLean
    lean_zones: list[str]
    #: the dial's bounds at the needle's angles (ZONE_BOUNDS_DEG): its two ends and each zone's edge
    zone_bounds_deg: list[float]
    books_held_text: str
    book_state: str
    book_outage: str | None
    #: the oldest book's time, and its age apart
    book_oldest_text: str | None
    books_age_text: str | None
    #: the books' state and their oldest book's time as their mark says them (verdict.state_said)
    book_state_text: str


class NoOptionBook(LevelsVerdict):
    """The `option_book` panel's answer with no contract of the expiry to show: why.

    The expiry asked for (None with none asked and none listed) and the levels' verdict.
    """

    ticker: str
    available: Literal[False]
    expirationDate: str | None
    reason: str


def _book_when(book: Book | None, now: float) -> str | None:
    """Return a book's time, as Schwab sent BOOK_TIME, with its age; None with no time sent."""
    ms = None if book is None else book.BOOK_TIME
    return None if ms is None else when_age(ct_label(ms / 1000.0), book_age_sec(ms, now))


def _served_leg(
    cells: Leg | None, books: dict[str, Book], live: set[str], now: float
) -> ServedLeg | None:
    """Return one contract's cells as the page draws them; None where no contract is listed."""
    if cells is None:
        return None
    book = books.get(cells.symbol)
    return {
        "symbol": cells.symbol,
        "resting_bid": cells.resting_bid,
        "resting_ask": cells.resting_ask,
        "TOTAL_VOLUME": cells.TOTAL_VOLUME,
        "resting_bid_text": count_text(cells.resting_bid),
        "resting_ask_text": count_text(cells.resting_ask),
        "TOTAL_VOLUME_text": count_text(cells.TOTAL_VOLUME),
        "book_live": None if book is None else cells.symbol in live,
        "book_when_text": _book_when(book, now),
    }


def _served_row(
    row: BookRow, spot_strike: float | None, books: dict[str, Book], live: set[str], now: float
) -> ServedBookRow:
    """Return one row as the page draws it, the row at the price marked."""
    return {
        "strikePrice": row.strikePrice,
        "strikePrice_text": strike_text(row.strikePrice),
        "summed": row.summed,
        "marks": [{"kind": "spot", "label": MARK_LABELS["spot"]}]
        if row.strikePrice == spot_strike
        else [],
        "call": _served_leg(row.call, books, live, now),
        "put": _served_leg(row.put, books, live, now),
    }


def _served_split(s: Split) -> ServedSplit:
    """Return one summary bar: its two totals and their shares, with their texts."""
    return {
        "left": s.left,
        "right": s.right,
        "left_share": s.left_share,
        "right_share": s.right_share,
        "left_text": count_text(s.left),
        "right_text": count_text(s.right),
        "left_share_text": share_text(s.left_share),
        "right_share_text": share_text(s.right_share),
    }


def _served_lean(x: Lean) -> ServedLean:
    """Return the lean, its zone and the needle's angle, and its three readings, with texts."""
    return {
        "lean_value": x.lean_value,
        "lean_value_text": signed_text(x.lean_value, 2),
        "zone": x.zone,
        "zone_index": x.zone_index,
        "needle_deg": x.needle_deg,
        "calls_reading": x.calls_reading,
        "calls_reading_text": signed_text(x.calls_reading, 2),
        "puts_reading": x.puts_reading,
        "puts_reading_text": signed_text(x.puts_reading, 2),
        "volume_reading": x.volume_reading,
        "volume_reading_text": signed_text(x.volume_reading, 2),
    }


def _summed_text(s: BookSummary) -> str:
    """Return which strikes the summary sums, as the screen says it."""
    strikes = s.summed_strikes
    if not strikes:
        return "No strike shown has a Schwab book on both its call and its put"
    span = strike_text(strikes[0])
    if len(strikes) > 1:
        span += f"–{strike_text(strikes[-1])}"
    noun = "strike" if len(strikes) == 1 else "strikes"
    return f"{len(strikes)} {noun} {span}: those whose call and put both have a Schwab book"


def _left_out_text(s: BookSummary) -> str | None:
    """Return how many rows shown the summary leaves out, as the screen says it; None: none."""
    if not s.rows_left_out:
        return None
    rows = "row" if s.rows_left_out == 1 else "rows"
    return f"{s.rows_left_out} {rows} shown without a Schwab book on both sides: not summed"


def _book_state(
    books: dict[str, Book], live: set[str], now: float
) -> tuple[str, str | None, str | None, str | None]:
    """Return the shown books' state (LIVE while every one is), why not, the oldest's time, its age.

    The state of the first book that is not live by the one live rule, with its reason; the
    oldest BOOK_TIME of them, and its age apart, as every as-of mark draws an age (the page drops
    it while its push is down). With no book held, the word every screen says for that
    (calc.order_flow.STATE_WORDS), and no reason, time or age.
    """
    if not books:
        return STATE_WORDS["no_book"], None, None, None
    stopped = next((s for s in books if s not in live), None)
    label, outage = (
        (lmp.LIVE, None) if stopped is None else lmp.live_state(stopped, OPTIONS_BOOK, now)
    )
    times = [b.BOOK_TIME for b in books.values() if b.BOOK_TIME is not None]
    oldest = min(times, default=None)
    age = book_age_sec(oldest, now)  # the one book age (calc.order_flow)
    if oldest is None or age is None:
        return label, outage, None, None
    return label, outage, f"oldest book {ct_label(oldest / 1000.0)}", age_text(age)


def option_book(
    ticker: str, now: float, params: PanelAsk
) -> OptionBookPanel | NoOptionBook | NotAvailable:
    """Return Options Level II of `ticker` at `now` in the window and expiry `params` ask for.

    One row per strike of the window (push.strike_rows.window: the scope's strikes around the
    listed strike nearest the live price, or the operator's pan), each with its call's and put's
    resting bid and ask (Schwab's newest OPTIONS_BOOK, every level summed) and volume today; the
    summary of the rows whose call and put both have a book; and the options lean of it. A window
    that cannot be read is answered with why; so is an expiry with no contract to show, with the
    expiry asked for and the levels' verdict.
    """
    win = window_asked(params)
    if isinstance(win, str):
        return not_available(ticker, win)
    asked = expiry_asked(ticker, now, params)
    expiration = asked.expirationDate
    if asked.reason is not None:
        return {
            "ticker": ticker,
            "available": False,
            "expirationDate": expiration,
            **asked.levels_verdict,
            "reason": asked.reason,
        }
    spot, _src, _ts = resolve_spot(ticker, now=now)  # the one live price
    # each contract the ladder places (a strike, a side): the chain panel logs any other
    placed = [
        (c.strikePrice, c.putCall, c.symbol, c.TOTAL_VOLUME)
        for c in asked.asked_contracts
        if c.strikePrice is not None and c.putCall is not None and c.symbol
    ]
    strikes = sorted({p[0] for p in placed})
    spot_strike = nearest_strike(strikes, spot)
    lo, hi, view = window(strikes, spot_strike, *win)
    shown = set(strikes[lo : hi + 1])
    books: dict[str, Book] = {}
    listed: list[tuple[float, str, Leg]] = []
    for strike, side, symbol, volume in placed:
        if strike in shown:
            book = newest_book(symbol, OPTIONS_BOOK)
            if book is not None:
                books[symbol] = book
            listed.append((strike, side, leg(symbol, book, volume)))
    live = lmp.live_symbols(lmp.feed_now(now), ticker, books, OPTIONS_BOOK, now)
    rows = book_rows(listed)
    held = summary(rows)
    scale = scales(rows)
    state, outage, oldest, age = _book_state(books, live, now)
    return {
        "ticker": ticker,
        "available": True,
        "expirationDate": expiration,
        "expirationDate_text": None if expiration is None else expiration_text(expiration),
        **asked.levels_verdict,
        "view": view,
        "rows": [_served_row(r, spot_strike, books, live, now) for r in rows],
        "scales": {"resting": scale.resting, "max_volume": scale.max_volume},
        "book_summary": {
            "summed_text": _summed_text(held),
            "left_out_text": _left_out_text(held),
            "calls_bar": _served_split(held.calls_bar),
            "puts_bar": _served_split(held.puts_bar),
            "volume_bar": _served_split(held.volume_bar),
        },
        "options_lean": _served_lean(held.options_lean),
        "lean_zones": list(ZONES),
        "zone_bounds_deg": ZONE_BOUNDS_DEG,
        "books_held_text": (
            f"{count_text(len(books))} of {count_text(len(listed))} contracts shown have a "
            "Schwab book"
        ),
        "book_state": state,
        "book_outage": outage,
        "book_oldest_text": oldest,
        "books_age_text": age,
        "book_state_text": state_said(state, oldest),
    }
