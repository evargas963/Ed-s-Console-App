"""The `confluence` panel: the Confluence matrix of one expiry, its key levels and its summary.

Read from State: the published levels (state.level_store), the price-level snapshot
(state.price_level_store), the hold counts (push.liquidity.held_counts), the 1-minute bars
(state.bar_store), each option contract's look-back record (app.options.order_flow.state) and the
live price.
"""

from __future__ import annotations

import logging
import math
import multiprocessing
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from multiprocessing.connection import Connection
from typing import Any, Concatenate, Literal, NotRequired, TypedDict

import live_market_plane as lmp
from app.options.order_flow.state import (
    funds_held,
    funds_lacking,
    look_back,
    newest_book,
    option_top,
    prints,
    quote_steps,
    streamed_values,
    traded_today,
)
from calc.confluence_composite import (
    LOOK_REASON,
    SIDE_ESTIMATE,
    SIDES,
    Distance,
    MapScale,
    Matrix,
    ShownRow,
    StrikeLookBack,
    at_price,
    build_matrix,
    distance,
    implied_move,
    map_scale,
    near_price,
    out_of_the_money,
    pressure,
    side_volatility,
    window_rows,
)
from calc.dealer_position import (
    SIDE_TRUST,
    TRUST_WORDS,
    Valuation,
    charm_change,
    gamma_at_spot_change,
    moved_rows,
    on_no_side,
    part_changes,
    trusted_changes,
    vanna_change,
)
from calc.expected_move import (
    SESSION_SHUT,
    DayMove,
    Straddle,
    day_move,
    priced_elsewhere,
    straddle,
)
from calc.l1_trade_observation import KeptPrint, by_venue, net_at_the_quote, net_signed_size
from calc.leveraged_funds import (
    FUNDS,
    NO_FUND_FOLLOWS,
    fund_check,
    fund_marks,
    funds_trust_words,
    rebalance,
    trusted_trade,
)
from calc.liquidity_value_engine import regular_open, visits
from calc.math_exposure_core import schwab_iv_to_sigma
from calc.math_levels import expiry_gamma, unpriced_note
from calc.matrix_report import (
    ACT_FROM_DAYS,
    CallSheet,
    DayMark,
    Grade,
    LastRow,
    NextExpiryCall,
    StrikeCall,
    fund_trust,
    strike_grades,
)
from calc.micro_structure import Candle
from calc.obligations import (
    CLOSING_MINUTES,
    DRIFT_UNKNOWN,
    GAMMA_SIDES,
    NEAR_CLOSED,
    NEAR_MINUTES,
    NO_CLOSE_AHEAD,
    NO_IMPLIED_MOVE,
    NO_PRICE,
    NO_SMILE,
    TRADE_AGED_SEC,
    Ahead,
    ByTheClose,
    HoldScore,
    Horizon,
    IntoClose,
    Modelled,
    Moves,
    ObligationCells,
    PathMark,
    RealizedMove,
    Shares,
    Squeeze,
    StrikeRead,
    Summary,
    Target,
    TouchScore,
    absorption,
    amplifier_reach,
    closing_dollars,
    days_to_close,
    delta_decay,
    drift_parts,
    drift_to_close,
    funds_ahead,
    funds_out,
    funds_still_due,
    hedging_offset,
    horizon,
    into_close,
    left_out_by_close,
    modelled,
    net_push,
    obligation_cells,
    path_marks,
    push_parts,
    realized_move,
    realized_volatility,
    session_bars,
    session_days,
    session_prices,
    shares_due,
    squeeze,
    story,
    strike_read,
    strikes_out_said,
    summary,
    unwind_by_time,
    unwind_settling,
    unwind_share_by_time,
    usual_day_volume,
    usual_variance_shares,
)
from calc.obligations import peaks as obligation_peaks
from calc.option_book import leg, strike_resting
from calc.option_window import (
    book_in_force,
    newest_trade,
    option_flow,
    quoted_net,
    strike_look_back,
)
from calc.order_flow import BOOK_VENUES, Book, book_age_sec, resting_dollars
from calc.quote_flow import (
    FlowPush,
    QuoteFlow,
    flow_push,
    flow_trust_words,
    from_middle,
    mid_move,
    pressure_said,
    quote_flow,
    refill_now,
    refill_said,
    response_note,
    usual_move,
)
from calc.read_model import MODEL_VERSION, local_volatility
from calc.terrain_engine import (
    OPTION_LEVELS,
    SAME_DAY_LEVELS,
    TerrainSnapshot,
    charm_left_out,
    dex_left_out,
    expiry_book,
    front_expiry,
    gex_left_out,
    nearest_strike,
    vanna_left_out,
)
from calc.terrain_read import REGIME_NEGATIVE_GAMMA, regime_from_signed_gamma
from instrument_identity import INDEX_FUTURE_OF
from live_price_rows import price_row
from numeric_contract import (
    count_text,
    dollars_text,
    fixed_text,
    price_text,
    signed_count_text,
    signed_text,
)
from option_contract import OptionContract, StreamedTop
from push.answers import NotAvailable, not_available
from push.asked import PanelAsk
from push.bars import traded_since
from push.level_read import Beside, Reads, read_lines
from push.liquidity import held_counts, level_hold_text
from push.option_book import OPTIONS_BOOK
from push.spot import resolve_spot
from push.strike_rows import WindowView, centre_asked, expiry_chosen, left_out_said, window
from push.verdict import LevelsVerdict, terrain_staleness
from state import bar_store, futures_store, matrix_record_store
from state.level_store import PublishedLevels, published_levels
from state.price_level_store import canonical_price_level_snapshot
from time_et import (
    age_text,
    ct_dated,
    ct_label,
    et_date,
    expiration_day,
    expiration_text,
    minutes_seconds_text,
    option_close_product,
    sessions,
    time_left_text,
    time_to_expiry_years,
    when_age,
)

log = logging.getLogger("ed_server")

#: the look-back windows the page offers (decision 11): minutes, or since the regular open; each
#: column of the look-back follows the one chosen
LOOKBACKS = {
    "1": "1 min",
    "3": "3 min",
    "5": "5 min",
    "15": "15 min",
    "30": "30 min",
    "60": "60 min",
    "open": "since the open",
}
#: the window the matrix opens on (decision 11)
DEFAULT_LOOKBACK = "5"
#: the look-back the matrix's first view asks for (static/js/ed-confluence.js, load): the calls
#: recorded are the ones that view shows
FIRST_VIEW_LOOKBACK = "open"


def _window_start(choice: str, now: datetime) -> int | str:
    """Return the look-back's first whole minute (minutes since the epoch), or why there is none.

    `choice` minutes before the minute `now` is in, so a window covers at least that long, as a
    bar does; "open": the minute the regular session opened, today's as Schwab's /markets sent
    it, and before it has begun why not (calc.liquidity_value_engine.regular_open).
    """
    minute = int(now.timestamp() // 60)
    if choice != "open":
        return minute - int(choice)
    hours = regular_open(sessions(), now)
    return hours if isinstance(hours, str) else int(hours[0].timestamp() // 60)


def _looks(
    contracts: list[OptionContract], now: datetime, start: int | None
) -> dict[float, StrikeLookBack] | None:
    """Each strike's readings over the look-back from minute `start`; None: no window."""
    if start is None:
        return None
    by_strike: dict[float, list[OptionContract]] = {}
    for c in contracts:
        if c.strikePrice is not None and c.symbol:
            by_strike.setdefault(float(c.strikePrice), []).append(c)
    held = look_back([c.symbol for c in contracts if c.symbol], et_date(now).isoformat(), start)
    return {s: strike_look_back(cs, held) for s, cs in by_strike.items()}


def _expiry_order(item: tuple[str, float | None]) -> tuple[int, float, str]:
    """Known days-to-expiration first, then the date. A missing count sorts last."""
    dte = item[1]
    if isinstance(dte, (int, float)):
        return (0, float(dte), item[0])
    return (1, 0.0, item[0])


class ListedExpiry(TypedDict):
    """One expiry the chain lists: Schwab's expirationDate, and its days to expiration."""

    expirationDate: str
    daysToExpiration: float | None


def _confluence_expiries(snap: TerrainSnapshot) -> list[ListedExpiry]:
    """Each listed expiry of the chain with its days to expiration, as the terrain says them.

    Schwab's daysToExpiration of its contracts (terrain_engine's daysToExpiration): None where the
    expiry's contracts were sent different counts, never one of them picked.
    """
    found = {exp: snap.daysToExpiration[exp] for exp in snap.expiries}
    return [
        {"expirationDate": exp, "daysToExpiration": dte}
        for exp, dte in sorted(found.items(), key=_expiry_order)
    ]


#: The matrix's key levels: only those institutions have a mechanical reason to trade at
#: (docs/derived_register.md "Confluence key levels"). From the chain, where options dealers'
#: hedging turns and concentrates (Gamma Flip, Gamma Call, Gamma Put, Gamma Total) and the pin
#: of the expiry settling today (OI Pin); the first four's same-day copies only on the chosen
#: expiry's own day, where the pinning evidence is. From the session, the execution desks'
#: benchmarks: VWAP and the prior close.
_KEY_OPTION_IDS = ("gamma_flip", "call_wall", "put_wall", "absolute_gamma_strike")
KEY_OPTION_LEVELS = tuple(
    level for level in OPTION_LEVELS if level[0] in (*_KEY_OPTION_IDS, "pin_candidate")
)
KEY_SAME_DAY_LEVELS = tuple(level for level in SAME_DAY_LEVELS if level[0] in _KEY_OPTION_IDS)
KEY_SESSION_LEVELS = ("VWAP", "PDC")
#: the one key level with a measured hold rate (calc.liquidity_value_engine.HOLD_LEVELS); VWAP
#: moves during the session and is not measured, and the option levels get no rate (decision 34)
HOLD_MEASURED = "PDC"
NO_HOLD_RECORD = "hold rate: no record yet"
#: an answer with no matrix places no level


class Level(Distance):
    """A key level at its own price: its lane, name, tag and hover, and its distance from it."""

    lane: str
    abbrev: str
    key_level_price: float
    price_text: str
    title: str
    text: str
    hover: str


class BookCells(TypedDict):
    """What rests on Schwab's option books at one strike of the expiry (_option_books)."""

    #: the contracts resting to buy and to sell, the call's and the put's books together
    option_book_bid: float | None
    option_book_ask: float | None
    #: why both are "-"; None when known
    option_book_reason: str | None
    #: what is summed, and the oldest book's time as Schwab sent it with its age
    option_book_hover: str | None


NO_OPTION_BOOK = "Schwab has sent no book for a contract listed at this strike"


def _option_books(
    contracts: list[OptionContract], strikes: list[float], now: float
) -> dict[float, BookCells]:
    """Return what rests on the option books at each of `strikes`, from the expiry's `contracts`.

    Each contract's newest OPTIONS_BOOK as the console holds it, every level summed
    (calc.option_book.leg), the strike's contracts together (strike_resting): unknown while one
    of them has no book. The hover carries the oldest of the strike's books' times.
    """
    held: dict[float, list[tuple[str, Book | None]]] = {k: [] for k in strikes}
    for c in contracts:
        if c.symbol and c.strikePrice in held:
            held[c.strikePrice].append((c.symbol, newest_book(c.symbol, OPTIONS_BOOK)))
    resting = strike_resting(
        [(k, leg(symbol, book, None)) for k, books in held.items() for symbol, book in books]
    )
    out: dict[float, BookCells] = {}
    for k, books in held.items():
        bid, ask = resting[k] if books else (None, None)
        times = [b.BOOK_TIME for _s, b in books if b is not None and b.BOOK_TIME is not None]
        oldest = min(times) if times else None
        when = (
            None
            if oldest is None
            else when_age(ct_label(oldest / 1000.0), book_age_sec(oldest, now))
        )
        said = "every level of the call's and the put's book at this strike, summed"
        out[k] = {
            "option_book_bid": bid,
            "option_book_ask": ask,
            "option_book_reason": None if bid is not None else NO_OPTION_BOOK,
            "option_book_hover": None
            if bid is None
            else said
            if when is None
            else f"{said} · Schwab's oldest book {when}",
        }
    return out


class QuoteCells(TypedDict):
    """What LEVELONE_OPTIONS last sent of one strike of the expiry (_option_quotes)."""

    #: the contracts quoted to buy less those quoted to sell at the best prices, (call, put):
    #: every exchange's from the contract's option book in force, else its one quote's
    #: BID_SIZE less ASK_SIZE; a side None with no book and either size not sent
    quoted_net_legs: list[float | None]
    quoted_net_legs_text: list[str | None]
    #: what each side's net counts, in words, for the hover; None when neither is known
    quoted_net_hover: str | None
    #: why both sides are "-"; None when one is known
    quoted_net_reason: str | None
    #: the trade Schwab timed newest among the strike's contracts: its size, the size as bought
    #: (+) or sold (-), est. (None: the side is not known), and both as the cell writes them
    traded_now_size: float | None
    traded_now: float | None
    traded_now_text: str | None
    #: Schwab's time of that trade as the cell writes its age, and the hover: the contract's
    #: side, the time, and how the trade was signed
    traded_now_age_text: str | None
    traded_now_hover: str | None
    #: whether that trade is older than TRADE_AGED_SEC: the page draws it amber and unshaded;
    #: None with no trade
    traded_now_aged: bool | None
    #: why the cell is "-"; None when a trade is held
    traded_now_reason: str | None


NO_QUOTED_SIZE = (
    "Schwab has sent no book and no bid size or no ask size for a contract listed at this strike"
)
#: what a side's quoted size net counts, by whether its option book is in force
QUOTED_NET_SAID = {
    True: "every exchange's size at the best bid less at the best ask (Schwab's option book)",
    False: "one exchange's size a side (Schwab's quote): no option book in force",
}
NO_TRADE_HELD = "the stream holds no trade of a contract listed at this strike"
#: how a trade's side is said in its hover, by the sign of its signed size
TRADE_SIDE_SAID = {
    1: "a customer bought: the trade's size and price against the quote in force (est.)",
    -1: "a customer sold: the trade's size and price against the quote in force (est.)",
    None: "side not known: on the middle of a quote with equal sizes, or no quote in force",
}


def _option_quotes(
    contracts: list[OptionContract], strikes: list[float], now: float
) -> dict[float, QuoteCells]:
    """Return what the option stream last sent at each of `strikes`, from the expiry's `contracts`.

    Each side's quoted size, net (calc.option_window.quoted_net: the whole market's from the
    contract's option book in force, else its one quote's, the hover saying which), and the
    trade Schwab timed newest among the strike's
    contracts, read as the customer's side (calc.option_window.newest_trade).
    """
    held: dict[float, list[OptionContract]] = {k: [] for k in strikes}
    for c in contracts:
        if c.symbol and c.strikePrice in held:
            held[c.strikePrice].append(c)
    out: dict[float, QuoteCells] = {}
    for k, listed in held.items():
        tops = {c.putCall: option_top(c.symbol) for c in listed if c.symbol}
        books = {
            c.putCall: book_in_force(tops[c.putCall], newest_book(c.symbol, OPTIONS_BOOK))
            for c in listed
            if c.symbol
        }
        legs = [quoted_net(tops[side], books[side]) if side in tops else None for side in SIDES]
        said = [
            f"{side.lower()}: {QUOTED_NET_SAID[books[side] is not None]}"
            for side, net in zip(SIDES, legs, strict=True)
            if net is not None
        ]
        trade = newest_trade((c, prints(c.symbol)) for c in listed if c.symbol)
        signed = None if trade is None else trade.signed_size
        side = None if not signed else (1 if signed > 0 else -1)
        when = None if trade is None else ct_label(trade.TRADE_TIME_MILLIS / 1000.0)
        out[k] = {
            "quoted_net_legs": legs,
            "quoted_net_legs_text": [signed_count_text(v) for v in legs],
            "quoted_net_hover": " · ".join(said) if said else None,
            "quoted_net_reason": NO_QUOTED_SIZE if all(v is None for v in legs) else None,
            "traded_now_size": None if trade is None else trade.LAST_SIZE,
            "traded_now": signed,
            "traded_now_text": None
            if trade is None
            else count_text(trade.LAST_SIZE)
            if signed is None
            else signed_count_text(signed),
            "traded_now_age_text": None
            if trade is None
            else age_text(now - trade.TRADE_TIME_MILLIS / 1000.0),
            "traded_now_hover": None
            if trade is None
            else " · ".join(
                said
                for said in (
                    None if trade.putCall is None else trade.putCall.lower(),
                    f"Schwab's trade {when}",
                    TRADE_SIDE_SAID[side],
                )
                if said is not None
            ),
            "traded_now_aged": None
            if trade is None
            else now - trade.TRADE_TIME_MILLIS / 1000.0 > TRADE_AGED_SEC,
            "traded_now_reason": NO_TRADE_HELD if trade is None else None,
        }
    return out


class WholeBookCells(TypedDict):
    """A strike's net gamma exposure over every expiry of the chain (_whole_book)."""

    #: the levels' own per-strike number (TerrainSnapshot.per_strike, on the open interest); in
    #: dollars per 1% move; None when the levels hold no row for the strike or its value
    net_gex_all: float | None
    net_gex_all_text: str | None
    net_gex_all_reason: str | None


NO_WHOLE_BOOK_GAMMA = "the levels hold no net gamma over every expiry at this strike"


def _whole_book(snap: TerrainSnapshot, strikes: list[float]) -> dict[float, WholeBookCells]:
    """Return each of `strikes`' net gamma exposure over every expiry, as the levels computed it."""
    held = {row.strikePrice: row.value for row in snap.per_strike["gex"]}
    return {
        k: {
            "net_gex_all": held.get(k),
            "net_gex_all_text": dollars_text(held.get(k)),
            "net_gex_all_reason": NO_WHOLE_BOOK_GAMMA if held.get(k) is None else None,
        }
        for k in strikes
    }


class ScoredCells(
    ObligationCells, HoldScore, TouchScore, PathMark, BookCells, QuoteCells, WholeBookCells
):
    """A strike's obligation, option-book and option-quote cells with its Hold and touch scores."""


class PositionCells(TypedDict):
    """A shown row's dealer-position bar and its grade, as the first view draws them (_position)."""

    #: the contracts bought less sold as a bar from its cell's middle: where it starts and how
    #: wide it is, 0 to 100, against the largest size among the rows shown; None when not known
    bought_sold_from_pct: float | None
    bought_sold_width_pct: float | None
    #: the same with the unknown contracts' estimated side added (est.): its bar's outline, its
    #: number, and what it rests on, or why it is "-"
    bought_sold_est_from_pct: float | None
    bought_sold_est_width_pct: float | None
    bought_sold_est_text: str | None
    bought_sold_est_reason: str
    #: the row's grade from the whole record of marked sessions, and why it is "-"
    record_grade_text: str
    record_grade_tone: str
    record_grade_reason: str


def _position(rows: list[ShownRow], grades: Mapping[float, Grade]) -> list[PositionCells]:
    """Return each shown row's dealer-position bar (calc.quote_flow.from_middle) and its grade.

    `grades`: each row's strike's grade from the record of marked sessions
    (calc.matrix_report.strike_grades); a strike with none is a dash that says why.
    """
    sizes = [
        abs(v)
        for row in rows
        for v in (row["bought_sold"], row["bought_sold_est"])
        if v is not None
    ]
    peak = max(sizes) if sizes else None
    out: list[PositionCells] = []
    for row in rows:
        net, est = row["bought_sold"], row["bought_sold_est"]
        start, width = (None, None) if net is None else from_middle(net, peak)
        est_start, est_width = (None, None) if est is None else from_middle(est, peak)
        grade = grades[row["strikePrice"]]
        out.append(
            {
                "bought_sold_from_pct": start,
                "bought_sold_width_pct": width,
                "bought_sold_est_from_pct": est_start,
                "bought_sold_est_width_pct": est_width,
                "bought_sold_est_text": signed_count_text(est),
                "bought_sold_est_reason": SIDE_ESTIMATE if est is not None else LOOK_REASON,
                "record_grade_text": grade.record_grade_text,
                "record_grade_tone": grade.record_grade_tone,
                "record_grade_reason": grade.record_grade_reason,
            }
        )
    return out


class TaggedRow(ShownRow, ScoredCells, PositionCells):
    """A shown row with its obligations and the key levels nearest its strike tagged on it."""

    tags: list[Level]


class Tags(TypedDict):
    """The shown rows with their tags, and the key levels above and below them."""

    rows: list[TaggedRow]
    levels_above: list[Level]
    levels_below: list[Level]


class MatrixUnavailable(NotAvailable):
    """The panel's answer when no matrix is held: why, no levels, and the expiry it was asked."""

    levels_above: list[Level]
    levels_below: list[Level]
    expirationDate: NotRequired[str]


def _unavailable(tk: str, reason: str) -> MatrixUnavailable:
    """Return the panel's answer when no matrix is held for `tk`, saying why."""
    return {**not_available(tk, reason), "levels_above": [], "levels_below": []}


class Marker(TypedDict):
    """A key level before it is placed: its tag, name, lane, price and hold rate's words."""

    short: str
    title: str
    lane: str
    key_level_price: float
    hold_text: str | None


def _hold_rate(tk: str, now: datetime) -> str | None:
    """Return the prior close's hold rate at 15 and 30 minutes, as the Liquidity page words it.

    None while the counts are not counted (push.liquidity.held_counts).
    """
    held = held_counts(tk, now)
    if held is None:
        return None
    return f"hold rate: {level_hold_text(held.counts_by_level[HOLD_MEASURED])}"


def _confluence_markers(
    live: TerrainSnapshot, tk: str, now: datetime, expiry_day: bool
) -> list[Marker]:
    """Return the key levels of this priced snapshot and of the session's published levels.

    Each with its hold rate's words (`hold_text`). `expiry_day`: the chosen expiry settles
    today, so the same-day levels are its own.
    """
    markers: list[Marker] = []
    snap = canonical_price_level_snapshot(tk, now)
    if snap is not None:
        for lid, value in snap.levels.items():
            if lid in KEY_SESSION_LEVELS:
                row = value.to_contract_dict()
                markers.append(
                    {
                        "short": row["short"],
                        "title": row["label"],
                        "lane": "session",
                        "key_level_price": row["key_level_price"],
                        "hold_text": _hold_rate(tk, now) if lid == HOLD_MEASURED else None,
                    }
                )
    named = [(label, live.level(gid)) for gid, label in KEY_OPTION_LEVELS]
    if expiry_day:
        named += [("0DTE " + label, live.same_day[gid]) for gid, label in KEY_SAME_DAY_LEVELS]
    markers.extend(
        {
            "short": label,
            "title": label,
            "lane": "options",
            "key_level_price": price,
            "hold_text": None,
        }
        for label, price in named
        if price is not None
    )
    return markers


def _screen_levels(
    markers: list[Marker], spot: float | None, sigma_root_t: float | None
) -> list[Level]:
    """Each level at its own price, with its distance from the live price.

    The page does not move a level onto a strike: its tag says its own price (`text`), and its
    hover its name and hold rate.
    """
    levels: list[Level] = []
    for marker in markers:
        price = marker["key_level_price"]
        shown = price_text(price)
        hold = marker["hold_text"] or NO_HOLD_RECORD
        levels.append(
            {
                "lane": marker["lane"],
                "abbrev": marker["short"],
                "key_level_price": float(price),
                "price_text": shown,
                "title": marker["title"],
                "text": f"{marker['short']} {shown}",
                "hover": f"{marker['title']} {shown} · {hold}",
                **distance(float(price), spot, sigma_root_t),
            }
        )
    return levels


class AtThePrice(TypedDict):
    """What rests on Schwab's stock books at the price, in dollars (_at_the_price)."""

    book_bid_dollars: float | None
    book_ask_dollars: float | None
    #: the dollars a minute taken from the book: positive, buyers take the offers (_hitting)
    book_hit_dollars: float | None
    #: the same in words; None when not known
    book_hit_text: str | None
    #: the dollars a minute traded off the exchanges at or through the quote: positive, at
    #: the ask or above it (off_exchange)
    off_exchange_dollars: float | None
    #: the same in words; None when not known
    off_exchange_text: str | None
    #: both sides in words with the book's time and age; None with no book, `book_reason` why
    book_text: str | None
    book_reason: str | None
    #: the age of Schwab's older book, as the screen says it ("4s"); None with no time sent
    book_age_text: str | None
    #: why the book points no way among the readings (_book_vote); None when it does
    book_vote_reason: str | None
    #: the venue the reading is of when Schwab has sent one venue's book alone ("Nasdaq book
    #: alone"); None with both venues' held or none
    book_alone_text: str | None


#: the seconds of Schwab's stock trades the price line's "hitting the book" is read over
HIT_WINDOW_SEC = 60.0


def hitting(
    tape: list[KeptPrint], spot: float | None, now_ms: float
) -> tuple[float | None, str | None]:
    """Return (the dollars a minute taken from a ticker's book, its words); each None unknown.

    `tape`: the ticker's stock trades as the console keeps them. Of those Schwab's LAST_MIC_ID
    places on an exchange (calc.l1_trade_observation.by_venue: a trade made off the exchanges
    takes nothing from a displayed book), the size bought less the size sold in the
    HIT_WINDOW_SEC before `now_ms`, each signed against the quote it traded at
    (net_signed_size), at the live price `spot` (est.): positive, buyers are taking the offers.
    """
    net = net_signed_size(by_venue(tape)[0], HIT_WINDOW_SEC, now_ms)
    if net is None or spot is None:
        return None, None
    dollars = net * spot * 60.0 / HIT_WINDOW_SEC
    if dollars == 0:
        return dollars, "buyers and sellers even at the book (est.)"
    who = "buyers" if dollars > 0 else "sellers"
    return dollars, f"{who} hitting the book at {dollars_text(abs(dollars))} a minute (est.)"


def off_exchange(
    tape: list[KeptPrint], spot: float | None, now_ms: float
) -> tuple[float | None, str | None]:
    """Return (the dollars a minute traded off the exchanges at or through the quote, its words).

    Of the ticker's stock trades Schwab's LAST_MIC_ID places off the exchanges (by_venue), the
    size traded at or above the ask less that at or below the bid in the HIT_WINDOW_SEC before
    `now_ms` (calc.l1_trade_observation.net_at_the_quote), at the live price `spot` (est.).
    One inside the spread is on neither side. Each None when not known.
    """
    net = net_at_the_quote(by_venue(tape)[1], HIT_WINDOW_SEC, now_ms)
    if net is None or spot is None:
        return None, None
    dollars = net * spot * 60.0 / HIT_WINDOW_SEC
    if dollars == 0:
        return dollars, "off-exchange buyers and sellers even (est.)"
    who = "buyers" if dollars > 0 else "sellers"
    return dollars, f"off-exchange {who} at {dollars_text(abs(dollars))} a minute (est.)"


#: why a held book points no way among the readings (_book_vote)
BOOK_NO_TIME = "Schwab sent no time with a book: its age is not known"
BOOK_NOT_LIVE = "the book is not live, its last one stands"
BOOK_PARTIAL = "a quote may be counted in both books (sent without its time): a part sum"


def _book_vote(
    why: str | None, age: float | None, down: Sequence[str], partial: bool
) -> str | None:
    """Return why a ticker's stock book points no way among the readings; None when it does.

    A book votes only when it has both sides (`why`, resting_dollars), Schwab timed it (`age`),
    each venue's book it reads is live by the one live rule (`down`: live_market_plane.outage's
    words for each that is not; a book that stopped stands, and says nothing of now) and no
    quote may be counted twice (`partial`): its freshness and its coverage both known (operator
    2026-12-26).
    """
    checks = (
        (why is not None, why),
        (age is None, BOOK_NO_TIME),
        (bool(down), f"{BOOK_NOT_LIVE}: {'; '.join(down)}"),
        (partial, BOOK_PARTIAL),
    )
    return next((said for failed, said in checks if failed), None)


#: what one venue's book alone is said with, on the book reading's hover
BOOK_ALONE_WHY = "Schwab has sent no other venue's book of this ticker since the console started"


def _book_alone(books: Mapping[str, Book | None]) -> str | None:
    """Return the venue a book reading is of when one venue's alone is held; else None."""
    held = [lmp.SERVICE_WORDS[venue] for venue, book in books.items() if book is not None]
    return f"{held[0]} alone" if len(held) == 1 and len(books) > 1 else None


def _at_the_price(tk: str, spot: float | None, now: datetime) -> AtThePrice:
    """Return what rests on the stock books Schwab sends of `tk`, and what is taken from them."""
    books = {v: newest_book(tk, v) for v in BOOK_VENUES}
    bid, ask, ms, why, partial = resting_dollars(books)
    alone = _book_alone(books)
    held = bid is not None and ask is not None
    age = None if ms is None else book_age_sec(ms, now.timestamp())
    when = None if ms is None else when_age(ct_label(ms / 1000.0), age)
    tape = prints(tk)
    hit, hit_text = hitting(tape, spot, now.timestamp() * 1000.0)
    away, away_text = off_exchange(tape, spot, now.timestamp() * 1000.0)
    said = " · ".join(
        part
        for part in (
            hit_text,
            away_text,
            f"{dollars_text(bid)} resting to buy · {dollars_text(ask)} resting to sell",
            None if when is None else f"Schwab's book {when}",
            None if alone is None else f"{alone}: {BOOK_ALONE_WHY}",
            BOOK_PARTIAL if partial else None,
        )
        if part is not None
    )
    return {
        "book_bid_dollars": bid,
        "book_ask_dollars": ask,
        "book_hit_dollars": hit,
        "book_hit_text": hit_text,
        "off_exchange_dollars": away,
        "off_exchange_text": away_text,
        "book_text": said if held else None,
        "book_reason": why,
        "book_age_text": None if age is None else age_text(age),
        "book_vote_reason": _book_vote(
            why,
            age,
            [
                s
                for v, book in books.items()
                if book is not None and (s := lmp.outage(tk, v, now.timestamp())) is not None
            ],
            partial,
        ),
        "book_alone_text": alone,
    }


class Regime(TypedDict):
    """The gamma regime on the Now panel's gauge, and the price's response beside it (_regime)."""

    #: the regime and the amplifier at the strike nearest the price: "Short gamma ×1.13"
    gamma_regime_text: str | None
    #: "neg" where the dealers add to a move, "pos" where they dampen one; None not known
    gamma_regime_tone: str | None
    gamma_regime_reason: str | None
    #: the amplifier at the strike nearest the price, the one the regime's words and the
    #: touch scores carry (calc.obligations.touch_scores); None with none
    amplifier: float | None
    #: whether the price's response agrees with the regime, in words; None when not known
    price_response_note: str | None


#: why the Now panel names no gamma regime
GAMMA_UNKNOWN = "the gamma at the price is not known"


def _regime(short_gamma: bool | None, here: ObligationCells | None, flow: QuoteFlow) -> Regime:
    """Return the Now panel's gamma regime, with the amplifier at the price.

    `short_gamma`: the dealers' side now (_dealers_short_gamma); `here`: the cells of the strike
    nearest the live price, None with no price.
    """
    moves = None if here is None else here["amplifier_text"]
    return {
        "gamma_regime_text": None
        if short_gamma is None
        else GAMMA_SIDES[short_gamma]
        if moves is None
        else f"{GAMMA_SIDES[short_gamma]} {moves}",
        "gamma_regime_tone": None if short_gamma is None else "neg" if short_gamma else "pos",
        "gamma_regime_reason": GAMMA_UNKNOWN if short_gamma is None else None,
        "amplifier": None if here is None else here["amplifier"],
        "price_response_note": response_note(flow["price_response"], short_gamma),
    }


class NearWindow(TypedDict):
    """The near window a call's odds run over, and the pressure on the stock now, in words."""

    #: the window's length in seconds (calc.obligations.Horizon.near_seconds), the instant
    #: it ends, epoch seconds; each None with no regular session open. Its name: "15 min",
    #: and inside a session's last NEAR_MINUTES "To close, 4m 38s"
    near_seconds: float | None
    near_end_ts: float | None
    near_window_text: str
    #: the change of the quote's middle over the last minute (calc.quote_flow.mid_move), and
    #: who is pressing with whether the price answers (calc.quote_flow.pressure_said)
    flow_mid_move: float | None
    pressure_said: str
    #: of the shares removed from the best ask over the last minute, traded or cancelled,
    #: the share added back, and the same at the best bid (calc.quote_flow.refill_now): 1 or
    #: more, the side was refilled whole; each None with none removed or no quote change
    #: sent; and both in words (refill_said), said once on the READ strip
    ask_refill: float | None
    bid_refill: float | None
    refill_said: str
    #: the adjustment the push makes, as the Direction card's line and its hover say it
    #: (_push_line): a push with its points, none expected, or not available, each its own
    flow_push_line: str
    flow_push_note: str | None


#: the three states of the order flow's adjustment on the card, never one for another
PUSH_UNAVAILABLE = "adjustment unavailable"
PUSH_NONE = "no continuation expected: no adjustment"
#: a push is calculated and the model said no odds for it to adjust
PUSH_NO_RUN = "the model has no odds to adjust"
#: said on the hover beside a push: what it is run against, and the assumption it rests on
PUSH_PROVISIONAL = (
    "Provisional: the prior that a flow does not repeat is held with a variance of 1 / 2,340 "
    "(one session's 10-second pairs), and what a flow leaves unexplained is taken as all "
    "of it with the weight of 180 pairs; today's measure is trusted by its error after "
    "both, so a short clean run is trusted little and earns its weight by lasting."
)


def _push_line(pushed: FlowPush, window: str, leans: Ahead) -> tuple[str, str | None]:
    """Return (the card's line of the order flow's push, its note on the hover).

    Each state in its own words: no push could be calculated; one was and no flow is
    expected to repeat, so the forecast is not moved; a push, with the points it puts on the
    odds of up at the window's end (the model less the same draws without it,
    calc.obligations.family_points), or that the model said no odds. The note, with a push
    the model ran with, says the forecast reads it, its points by the close, and the
    provisional prior.
    """
    push = pushed["flow_push"]
    if push is None:
        return PUSH_UNAVAILABLE, None
    if not push:
        return PUSH_NONE, None
    near, close = leans["lean_near_parts"], leans["lean_parts"]
    points, error = near["flow_points"], near["flow_points_error"]
    by_close, close_error = close["flow_points"], close["flow_points_error"]
    if points is None or error is None or by_close is None or close_error is None:
        return f"push {pushed['flow_push_text']} · {PUSH_NO_RUN}", None
    return (
        f"push {pushed['flow_push_text']} in the forecast "
        f"({window} direction {signed_text(points, 1)} ±{fixed_text(error, 1)} pts)",
        "The model's forecast above reads this push over the window: the points are the "
        f"model less the same draws without it, to the close {signed_text(by_close, 1)} "
        f"±{fixed_text(close_error, 1)} points, each ± its standard error. {PUSH_PROVISIONAL}",
    )


def _near_window(span: Horizon, now: datetime) -> tuple[float | None, str]:
    """Return (the instant the near window ends, its name).

    With no regular session open there is no window and no instant; its name is the whole
    window's: the cells then shown are the last session's call of it.
    """
    left = span.near_seconds
    if left is None or left >= NEAR_MINUTES * 60.0:
        return None if left is None else now.timestamp() + left, f"{NEAR_MINUTES} min"
    return now.timestamp() + left, f"To close, {minutes_seconds_text(left)}"


class Obligations(
    Summary,
    AtThePrice,
    Ahead,
    Target,
    RealizedMove,
    DayMove,
    Shares,
    IntoClose,
    QuoteFlow,
    FlowPush,
    NearWindow,
    Regime,
    Squeeze,
):
    """The matrix's headline: the obligations, the book at the price, Now, Ahead and the close."""

    agree: list[Agrees]
    #: the road in one line: how far the price runs each way before a strike stands in it, and
    #: which way the close pushes (calc.obligations.story); None with no live price or no read
    story_text: str | None


def _obligations(
    stored: Matrix,
    worded: Iterable[float],
    spot: float | None,
    traded: tuple[list[Candle], float],
    close: ByTheClose,
    now: datetime,
    vanna: Mapping[float, float],
) -> tuple[dict[float, StrikeRead], dict[float, ObligationCells]]:
    """Return (every strike's read, the obligation cells of the strikes `worded`) at the live price.

    The read is numbers alone, what the headline, the story and the model take of every strike
    of the expiry (calc.obligations.strike_read); a strike's cells, its words with them, are
    built only where a page reads them (calc.obligations.obligation_cells). What the market
    traded for a move at each strike, from `traded` (_traded_bars: the 1-minute bars as the
    bar store holds them, and the dollars a point of one unit of their volume); the dealers'
    trade from the matrix's own gamma there, and its vanna with what the day's trades add to it
    (`vanna`, calc.dealer_position.vanna_change); `close`: what they must trade by the close,
    over every open expiry (_by_the_close).
    """
    candles, size = traded
    absorbed = absorption(session_bars(candles, sessions(), now), stored.strikes, size)
    greeks = {
        # a strike no trade of the day moved is in no change: its vanna stands
        k: (r.gamma_here, r.vanna + vanna[k] if r.vanna is not None and k in vanna else r.vanna)
        for k, r in stored.readings.items()
    }
    return (
        {k: strike_read(greeks[k], absorbed.per_move.get(k)) for k in stored.strikes},
        {k: obligation_cells(k, spot, greeks[k], absorbed, close) for k in worded},
    )


def _dealers_short_gamma(
    published: PublishedLevels, chain: list[OptionContract], changes: Mapping[str, float]
) -> bool | None:
    """Return whether the dealers are short gamma now, over every expiry of the chain (est.).

    The levels' net gamma at their price, with what the day's trades add to it (`changes`,
    calc.dealer_position), by the levels' own rule of its sign. None while either is not known.
    """
    net, spot = published.snap.net_gex_at_spot, published.snap.computed_spot
    if net is None or spot is None:
        return None
    regime = regime_from_signed_gamma(net + gamma_at_spot_change(chain, changes, spot))
    return None if regime is None else regime == REGIME_NEGATIVE_GAMMA


def _settling(listed: list[ListedExpiry], span: Horizon) -> list[str]:
    """Return the listed expiries that settle on the day of the Horizon's close; [] with none."""
    closing = None if span.horizon_close is None else et_date(span.horizon_close)
    days = (e["expirationDate"] for e in listed)
    return [e for e in days if expiration_day(e) == closing]


def _by_the_close(
    published: PublishedLevels,
    listed: list[ListedExpiry],
    spot: float | None,
    span: Horizon,
    moved: tuple[Mapping[str, float], Valuation],
) -> ByTheClose:
    """Return what the dealers must trade by the next close, over every open expiry of the chain.

    `span`: the levels' Horizon. The expiries that settle on its close's day unwind their whole
    hedge at the live price (expiry_unwind); every later one decays by its charm over its days;
    one that settled before it (today's, read after its close) owes nothing more. The dealers'
    side of each contract is its open interest with what the day's trades added (`moved`: those
    changes, calc.dealer_position, and what they are priced at). With no close ahead nothing is
    owed by one, and both reasons say so.
    """
    if span.horizon_close is None or span.horizon_days is None:
        return ByTheClose({}, NO_CLOSE_AHEAD, {}, NO_CLOSE_AHEAD)
    closing = et_date(span.horizon_close)
    days = {e["expirationDate"]: expiration_day(e["expirationDate"]) for e in listed}
    later = [e for e, day in days.items() if day > closing]
    changes, at = moved
    charms: list[Mapping[float, float | None]] = [
        {k: bucket["net_charm"] for k, bucket in published.snap.charm_by_expiry[e].items()}
        for e in later
    ]
    charms.append(
        charm_change((c for e in later for c in published.priced_by_expiry[e]), changes, at)
    )
    decay, decay_reason = delta_decay(charms, spot, span.horizon_days)
    books = [published.priced_by_expiry[e] for e in _settling(listed, span)]
    unwind, unwind_reason = unwind_settling(books, spot, changes)
    timed = MODEL.run(unwind_by_time, books, spot, changes, span.horizon_days)
    return ByTheClose(decay, decay_reason, unwind, unwind_reason, timed)


def _traded_today(tk: str, now: datetime) -> bool:
    """Whether `tk`'s regular session has traded since today's open as Schwab's /markets sent it.

    By its last regular trade's time (traded_since). Before it, Schwab's change on the day is the
    last session's: Friday's all weekend and on Monday until its first regular trade.
    """
    hours = regular_open(sessions(), now)
    return not isinstance(hours, str) and traded_since(lmp.get_quote(tk), hours[0].timestamp())


def _funds_rebalance(
    tk: str, change: float | None, traded: bool, now: datetime
) -> tuple[float | None, str | None]:
    """Return the leveraged funds' trade by today's close for `tk`, or why there is none.

    Each listed fund as Schwab sent it today, at Schwab's regular-session change on the day for
    `tk` (`change`: the funds follow the session's return, not a pre-market move) once it is
    today's (`traded`, _traded_today), while today's regular session has time left. A ticker
    checked and found with no fund of its own says so (NO_FUND_FOLLOWS); one in neither list
    has funds not checked, and rebalance says that: not known, never a trade of nothing.
    """
    none_follows = NO_FUND_FOLLOWS.get(tk)
    if none_follows is not None:
        return None, none_follows
    left = days_to_close(sessions(), now)
    listed = FUNDS.get(tk)
    if listed is None:  # no fund was asked of Schwab for it: none is held
        return rebalance(None, (), change, traded, left)
    day = et_date(now)
    return rebalance(
        listed, funds_held(listed, day), change, traded, left, funds_lacking(listed, day)
    )


def fund_record(tk: str, day: DayMark, before: DayMark | None, now: datetime) -> None:
    """Keep in a session's mark `day` what it records of `tk`'s leveraged funds.

    Only with every listed fund held as Schwab sent it today. `fund_check`: the funds of
    `before`, the session before when no session lies between (else None), against today's
    shares and close (calc.leveraged_funds.fund_check). `fund_marks`,
    `REGULAR_MARKET_CHANGE_PERCENT`: today's funds and Schwab's regular-session change on
    the day, for the next morning's check.
    """
    listed = FUNDS.get(tk)
    if listed is None:
        return
    held = funds_held(listed, et_date(now))
    if len(held) != len(listed):
        return
    if before is not None and "fund_marks" in before and "REGULAR_MARKET_CHANGE_PERCENT" in before:
        check = fund_check(before["fund_marks"], before["REGULAR_MARKET_CHANGE_PERCENT"], held)
        if check is not None:
            day["fund_check"] = check
    moved = price_row(tk, now.timestamp())["REGULAR_MARKET_CHANGE_PERCENT"]
    if moved is not None:
        day["fund_marks"] = fund_marks(held)
        day["REGULAR_MARKET_CHANGE_PERCENT"] = moved


def _future_close(tk: str, now: datetime) -> tuple[str | None, float | None]:
    """Return `tk`'s index future and the dollars it normally trades in a session's last minutes.

    The future's own 1-minute bars as Schwab sent them (its contracts at each bar's close), over
    the stock's regular sessions, times the multiplier Schwab's stream sent for it (est.). The
    dollars are None while the bars or the multiplier are not held.
    """
    future = INDEX_FUTURE_OF.get(tk)
    if future is None:
        return None, None
    points = closing_dollars(bar_store.bars_1m(future, bar_store.BARS_KEPT), sessions(), now)
    multiplier = futures_store.multiplier(future)
    return future, None if points is None or multiplier is None else points * multiplier


def _scored(
    cells: tuple[Mapping[float, StrikeRead], Mapping[float, ObligationCells]],
    books: tuple[
        Mapping[float, BookCells], Mapping[float, QuoteCells], Mapping[float, WholeBookCells]
    ],
    spot: float | None,
    told: Modelled,
) -> dict[float, ScoredCells]:
    """Return each shown strike's cells with its scores and its option `books`: resting and quoted.

    `cells`: every strike's read, for where a move stalls or speeds up on its way (path_marks),
    and the cells of the strikes shown, which `books` hold too.

    The scores are the model's (`told`, calc.obligations.modelled). The Hold score is in
    dollars of stock (calc.obligations.hold_scores): the dollars to carry the live price
    `spot` through the strike against what must trade by the close. The touch score is the
    odds of the price touching the strike, read from the Read's paths, and of the strike
    holding once touched (calc.obligations.touch_scores).
    """
    scores, touches = told.hold_scores, told.touch_scores
    resting, quoted, whole = books
    reads, worded = cells
    marks = path_marks({k: amplifier_reach(row) for k, row in reads.items()}, spot)
    return {
        k: {
            **worded[k],
            **scores[k],
            **touches[k],
            **marks[k],
            **resting[k],
            **quoted[k],
            **whole[k],
        }
        for k in resting
    }


def _serve(jobs: Connection) -> None:
    """Answer each job the program hands over `jobs`, in the calculation's own process.

    Each is (the job, its arguments, whether it is a job on a ticker's list), answered (what
    it returned, None), or (None, what it raised) with its traceback logged here. A ticker's
    list is held here from one job to the next: the program sends it whole, or the items
    changed since, by their place (_Link.send_on). The program's end, however it ends, closes
    its end of the pipe: the read fails on it (EOFError) and the process ends with it, so none
    is left running, holding the .venv's interpreter (measured 2026-12-29 of a pool's process,
    which waited on).
    """
    held: dict[str, list[Any]] = {}
    while True:
        job, args, kwargs, on_list = jobs.recv()
        if on_list:
            ticker: str = args[0]
            sent: list[Any] | dict[int, Any] = args[1]
            if isinstance(sent, dict):
                sent = [sent.get(i, item) for i, item in enumerate(held[ticker])]
            held[ticker] = sent
            args = (ticker, sent, *args[2:])
        try:
            answer = (job(*args, **kwargs), None)
        except Exception as failed:  # the program's thread raises it (CalcProcess.run)
            log.exception("%s failed in its own process", job.__name__)
            answer = (None, failed)
        jobs.send(answer)


class CalcProcessEnded(RuntimeError):
    """A calculation's process ended before it answered a job, or was stopped."""


class _Link:
    """A calculation's process, started, and the program's end of the pipe to it."""

    def __init__(self) -> None:
        """Start the process, fresh (the `spawn` method on every system), on a pipe of its own."""
        context = multiprocessing.get_context("spawn")
        self.jobs, theirs = context.Pipe()
        self.process = context.Process(target=_serve, args=(theirs,), daemon=True)
        self.process.start()
        theirs.close()
        #: ticker -> the list its process holds (_serve), so it ends with that process
        self.held: dict[str, list[Any]] = {}

    def send_on(
        self,
        job: Callable[..., object],
        ticker: str,
        items: list[Any],
        args: tuple[object, ...],
        kwargs: Mapping[str, object],
    ) -> None:
        """Send `job` on `ticker`'s list `items`, which the process then holds (_serve).

        Sent are the items that are not the very ones it holds, by their place; `items` whole
        when it holds no list of the ticker, or one of another length.
        """
        before = self.held.get(ticker)
        sent: list[Any] | dict[int, Any] = items
        if before is not None and len(before) == len(items):
            pairs = enumerate(zip(items, before, strict=True))
            sent = {i: item for i, (item, was) in pairs if item is not was}
        self.jobs.send((job, (ticker, sent, *args), kwargs, True))
        self.held[ticker] = items

    def end(self) -> None:
        """End the process and wait until it has ended, then close its pipe.

        A child that ended stays in the system's table until its parent has waited for it
        (on Linux, a zombie: docs/SOURCES.md python-process-join). The pipe is closed last: a
        thread still reading it (the program's stop, beside a job) reads the process's end.
        """
        self.process.kill()
        self.process.join()
        self.jobs.close()


class CalcProcess:
    """A calculation's own process: one pure job a time, beside no thread of the program.

    The program has three: the matrix's (MODEL: calc.obligations.modelled, one Read simulated and
    every odds read from it, and the frame's array math), the levels' (server.LEVELS:
    calc.terrain_engine.compute_terrain, a ticker's chain priced) and the stored captures'
    (server.READS: db.last_capture_per_day, a start's read). The thread that asks writes
    the job to the process's pipe and reads its answer itself (docs/SOURCES.md python-pipe): the
    process starts at the first job or ahead of it (warm), loads the program's modules once
    (4.5 s measured), and ends with the program (_serve).

    Why a process: on a thread here array math lets go of the interpreter at every step and
    waits a turn behind each busy thread to take it back (measured 2026-12-29: the simulation
    0.23 s alone and 60 s beside two busy threads, 0.6 s in a process; at the open a matrix
    frame took 8 s, the model 85% of it, and a ticker's first frame 16 to 20 s). The levels':
    the pricing thread, the panels' lane and the loop that takes Schwab's stream each waited for
    the interpreter about half the time they could run (2:05 PM CT that day: the interpreter
    held 88% of the time), and compute_terrain was 74% of the pricing thread's work.

    Why one pipe and no pool: a pool hands a job on through two threads of its own, and each
    hand-over between threads waits that same turn (measured 2026-12-29 on SPY's captured day,
    beside one busy thread and beside three: a job that calculates nothing 236 and 689 ms
    through ProcessPoolExecutor, 31 and 62 ms over the pipe; a whole matrix frame 0.89 and
    2.80 s, and 0.45 and 0.94 s with its array math in the process too; 0.20 s alone).
    """

    def __init__(self) -> None:
        """Hold no process yet: it starts at the first job, or ahead of it (warm)."""
        self._turn = threading.Lock()
        self._link: _Link | None = None
        self._stopped = False

    def _started(self) -> _Link:
        if self._stopped:
            raise CalcProcessEnded("the calculation's process is stopped")
        if self._link is None:
            self._link = _Link()
        return self._link

    def warm(self) -> None:
        """Start the process ahead of the first job, so no job waits for its start."""
        with self._turn:
            self._started()

    def run[**P, T](self, job: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
        """Return `job` of these, run in the process; what it raised there is raised here.

        A process that ended before it answered (killed, out of memory, stopped) fails this
        job, by name: the panel says so in words (live_ui._frame), a pricing is logged and
        the next one prices (server._price_chain); it is waited for (_Link.end), and the next
        job starts a new process.
        """
        return self._answered(job.__name__, lambda link: link.jobs.send((job, args, kwargs, False)))

    def run_on[Item, **P, T](
        self,
        job: Callable[Concatenate[str, list[Item], P], T],
        ticker: str,
        items: list[Item],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> T:
        """Return `job` of `ticker` and its list `items`, run in the process as `run` runs one.

        The process holds each ticker's list from one job to the next, so only the items that
        are not the very ones of the job before are sent (measured 2026-12-30 in the session: a
        chain sent whole at every reprice was 8.5% of all the interpreter's time, few of its
        contracts changed). An item is never changed in place: a changed one is a new one.
        """
        return self._answered(
            job.__name__, lambda link: link.send_on(job, ticker, items, args, kwargs)
        )

    def _answered(self, name: str, send: Callable[[_Link], None]) -> Any:
        """Return the process's answer to the job `name` that `send` sends it (run, run_on)."""
        with self._turn:
            link = self._started()
            try:
                send(link)
                answer, failed = link.jobs.recv()
            except (EOFError, OSError) as ended:
                self._link = None
                link.end()
                raise CalcProcessEnded(f"the process of {name} ended before it answered") from ended
        if failed is not None:
            raise failed
        return answer

    def stop(self) -> None:
        """End the process at the program's stop: the job running ends, none waits or starts."""
        self._stopped = True
        link = self._link
        if link is not None:
            link.end()


#: the matrix's one process of the program (CalcProcess): its model and its array math
MODEL = CalcProcess()

#: a row's pairs (call, put) and amounts the page shades against the largest among the rows shown
LEG_PEAKS = ("oi_legs", "volume_legs", "vol_oi_legs", "quoted_net_legs", "bought_sold_legs")
ROW_PEAKS = ("traded_now", "skew_change", "net_gex", "net_gex_all", "flow")


def _shown_peaks(rows: list[TaggedRow]) -> dict[str, float | None]:
    """Return the largest size among the rows shown of each pair and amount the page shades.

    A pair's two sides share one scale, so a call's cell and a put's read against each other;
    None where no row holds a value.
    """
    out: dict[str, float | None] = {}
    for key in LEG_PEAKS:
        pairs = [row[key] for row in rows]
        sizes = [abs(v) for pair in pairs if pair is not None for v in pair if v is not None]
        out[key] = max(sizes) if sizes else None
    for key in ROW_PEAKS:
        sizes = [abs(v) for row in rows if (v := row[key]) is not None]
        out[key] = max(sizes) if sizes else None
    return out


#: the future whose traded dollars stand for an index's (the operator's order of 2026-12-30,
#: docs/decisions.md, in place of SPY's of 2026-12-24; est.): an index trades nothing, Schwab
#: sends its bars with VOLUME 0, and its options' dealers hedge in the future on it
TRADED_AS = {"$SPX": "/ES"}


def _traded_bars(tk: str) -> tuple[list[Candle], str | None, float]:
    """Return the 1-minute bars `tk`'s traded volume is read from, whose, and their size.

    Whose: None for its own. Their size: the dollars a point of one unit of their volume, 1
    for a share, a future's multiplier as Schwab's stream sent it; until it has, no bar is
    read, for its contracts' dollars are not known.
    """
    stood = TRADED_AS.get(tk)
    if stood is None:
        return bar_store.bars_1m(tk, bar_store.BARS_KEPT), None, 1.0
    size = futures_store.multiplier(stood)
    if size is None:
        return [], stood, 1.0
    return bar_store.bars_1m(stood, bar_store.BARS_KEPT), stood, size


def _usual_volume(
    traded: tuple[list[Candle], str | None, float], spot: float | None, now: datetime
) -> float | None:
    """Return the usual day volume in the ticker's own shares (calc.obligations.usual_day_volume).

    `traded`: _traded_bars. Bars that stand for an index's are in the future's contracts: their
    dollars, at the future's newest close and its size, over the index's price `spot` (est.).
    """
    candles, stood, size = traded
    usual = usual_day_volume(candles, sessions(), now)
    if stood is None or usual is None:
        return usual
    return usual * size * candles[-1].CLOSE_PRICE / spot if spot else None


NO_STOCK_OPEN = "Schwab has sent no opening price of the stock yet today"


def _straddle_sent(
    by_expiry: Mapping[str | None, Sequence[OptionContract]],
    price: float | None,
    today: date,
    read: Callable[[StreamedTop], float | None],
) -> tuple[Straddle, tuple[float | None, float | None]] | str:
    """Return the straddle at the money at `price` and what `read` gives of its call and put.

    The chain's straddle of the expiry settling next (calc.expected_move.straddle) and a field
    of each side as LEVELONE_OPTIONS holds it, None for one it has sent nothing of; why not,
    with no price or no straddle.
    """
    if not price:
        return NO_STOCK_OPEN
    at = straddle(by_expiry, price, today)
    if isinstance(at, str):
        return at
    sent = streamed_values(at.symbol)
    call, put = (read(sent[s].top_of_book) if s in sent else None for s in at.symbol)
    return at, (call, put)


def _day_move(
    tk: str, published: PublishedLevels, realized: float | None, spot: float | None, now: datetime
) -> DayMove:
    """Return the day's move against the one the options priced at the open (day_move).

    The opening straddle is at the money at the OPEN_PRICE Schwab's stream sent of the stock,
    its call's and put's own OPEN_PRICE; the straddle now is at the money at the live price
    `spot`, its call's and put's MARK. Schwab sends an OPEN_PRICE of 0 before the open.
    """
    today, chain = et_date(now), published.chain_by_expiry
    opened = lmp.get_quote(tk).OPEN_PRICE
    return day_move(
        realized,
        _straddle_sent(chain, opened, today, lambda top: top.OPEN_PRICE),
        NO_PRICE if spot is None else _straddle_sent(chain, spot, today, lambda top: top.MARK),
    )


#: the minutes of a calendar day: a Horizon's days are calendar days
MINUTES_A_DAY = 24.0 * 60.0


def _smile(
    contracts: list[OptionContract], spot: float | None, years: float | None
) -> tuple[list[float], list[float]]:
    """Return the expiry's smile over `years`: its strikes, and the move priced at each.

    The strikes with a local volatility, and at each the standard deviation the log price
    would have over `years` there, a share of the price.

    A strike's implied volatility is its out-of-the-money side's, read as every volatility of
    the matrix is: Schwab's VOLATILITY of a contract with a bid (side_volatility), the put's
    under `spot`, the call's over it, both averaged at it (out_of_the_money; docs/SOURCES.md
    figlewski-implied-density, cboe-vix-methodology), a percent made a sigma
    (schwab_iv_to_sigma: 0 or less gives none). A strike with none is no strike of the smile.
    The local volatility is calc.read_model.local_volatility's. Empty with no price or no time.
    """
    if spot is None or not years:
        return [], []
    sides = side_volatility(contracts)
    sigmas = {k: schwab_iv_to_sigma(out_of_the_money(legs, k, spot)) for k, legs in sides.items()}
    implied = {k: sigma for k, sigma in sigmas.items() if sigma is not None}
    strikes = sorted(implied)
    kept, local = local_volatility(strikes, [implied[k] for k in strikes], spot)
    return kept, [v * math.sqrt(years) for v in local]


def _session_open(bars: list[Candle], now: datetime) -> list[float]:
    """Return the price at each minute's end of the regular session open at `now`.

    calc.obligations.session_prices of the ticker's own `bars`; empty with no bar of it, or
    once it has closed: a finished session says nothing of the next one's variance.
    """
    held = session_prices(bars, sessions(), now)
    return [] if held is None or now >= held[1] else held[0]


def _session_move(atm_iv_pct: float | None, span: Horizon) -> float | None:
    """Return the move `atm_iv_pct` implies over the whole session of `span`'s close, a share."""
    shut = span.horizon_close
    whole = None if shut is None else session_days(sessions(), shut)
    return implied_move(atm_iv_pct, None if whole is None else whole / 365.0)


def _moves(
    atm_iv_pct: float | None,
    spot: float | None,
    push: tuple[tuple[float, float] | None, str | None],
    day_volume: float | None,
    span: Horizon,
    shape: tuple[list[OptionContract], list[float]],
    offset: float,
    elsewhere: str | None,
) -> Moves:
    """Return what the price can do over the levels' Horizon `span` (calc.obligations.Moves).

    The move the at-the-money volatility `atm_iv_pct` implies over its days and over its close's
    whole session, each a share of the price; the drift of `push`, what must trade by the
    close in its two parts (the dealers' hedging, the leveraged funds' trade:
    calc.obligations.push_parts; None, with why, while the model has no push), against the
    stock's usual day volume `day_volume` (calc.obligations.drift_parts), and the drift of
    each part alone, which a run without a family reads, the hedging's at the rate of all of
    it that trades (`offset`: calc.obligations.hedging_offset), the funds' what is still to
    make of their trade (calc.obligations.funds_ahead); the smile of `shape`'s contracts
    (the expiry's, _smile) over the same days and the open session's prices by the minute
    (_session_open), which the model's Bayes level is read from. With no move to
    the close, why: no close is ahead, or one is and the volatility gives none; the smile then
    has none either. Nor has it one where the expiry's options are priced on another price
    (`elsewhere`, calc.expected_move.priced_elsewhere): their smile is not this price's.
    """
    contracts, session = shape
    left = span.horizon_days
    parts, no_push = push
    hedging = funds = shared = None
    if parts is not None and left is not None:
        day_move = _session_move(atm_iv_pct, span)
        ahead = funds_ahead(left * MINUTES_A_DAY)
        whole = drift_to_close(parts[1], spot, day_move, day_volume)
        funds = None if whole is None else whole * ahead
        alone = drift_parts((parts[0], 0.0), spot, day_move, day_volume, offset)
        hedging = None if alone is None else alone[0]
        shared = drift_parts(parts, spot, day_move, day_volume, offset, ahead)
    drift, late = (None, None) if shared is None else shared
    sigma = implied_move(atm_iv_pct, None if left is None else left / 365.0)
    why = None if sigma else NO_CLOSE_AHEAD if left is None else NO_IMPLIED_MOVE
    years = left / 365.0 if sigma and left is not None and elsewhere is None else None
    smile = _smile(contracts, spot, years)
    no_smile = (why, elsewhere, None if len(smile[0]) >= 2 else NO_SMILE)
    return Moves(
        sigma_to_close=sigma,
        drift=drift,
        drift_reason=no_push if parts is None else None if drift is not None else DRIFT_UNKNOWN,
        near_share=span.near_share,
        sigma_reason=why,
        smile=smile,
        smile_reason=next((said for said in no_smile if said is not None), None),
        session_prices=session,
        horizon_minutes=None if left is None else left * MINUTES_A_DAY,
        near_reason=span.near_reason,
        drift_hedging=hedging,
        drift_funds=funds,
        drift_late=late,
    )


#: why a strike has no Hold score while a part of the net by the close is left out, a strike's
#: trade not priced or the leveraged funds' not known: the score is the share of the standing
#: dollars the whole push does not cover, and a part of the push is not the push. The model's
#: odds are not withheld for it: they run on the parts that are known and say what is out
#: (calc.obligations.without_said; operator 2026-12-27: the forecasts the remaining evidence
#: supports are kept; 2026-12-29)
HOLD_PARTIAL = "the net hedging flow to the close is a part sum: no Hold score is said against it"
#: said over the Touch 15 min column while no session is open and its cells are the last call's
LAST_SESSION = "Last session"


@dataclass(frozen=True)
class LastCall:
    """A ticker's newest call of the matrix while no regular session is open, and its time said."""

    sheet: CallSheet
    said: str
    strike_calls: list[StrikeCall]


def expiry_after(tk: str, expiry: str) -> str | None:
    """Return the first expiry `tk`'s priced chain lists after `expiry`; None with none."""
    published = published_levels(tk)
    if published is None:
        return None
    day = expiration_day(expiry)
    every: list[ListedExpiry] = _confluence_expiries(published.snap)
    later = [e["expirationDate"] for e in every if expiration_day(e["expirationDate"]) > day]
    return min(later, key=expiration_day) if later else None


def _shown_strike_calls(sheet: CallSheet, shown: tuple[str, str]) -> list[StrikeCall]:
    """Return the call's strikes of the expiry and look-back the page shows; none with neither.

    `shown`: the page's expiry and look-back. A call is made over the first view's look-back,
    of its own expiry and, when that one settled that day, of the next (`next_expiry`):
    another expiry's contracts at the same strike are never these.
    """
    expiry, lookback = shown
    if lookback != FIRST_VIEW_LOOKBACK:
        return []
    if expiry == sheet["expirationDate"]:
        return sheet["strike_calls"]
    if "next_expiry" not in sheet:
        return []
    later: NextExpiryCall = sheet["next_expiry"]
    return later["strike_calls"] if expiry == later["expirationDate"] else []


def _last_call(tk: str, span: Horizon, now: datetime, shown: tuple[str, str]) -> LastCall | None:
    """Return `tk`'s newest call while no regular session is open; None in one, or with none.

    The cells that stop with a session (the order flow, the odds in the next minutes, the
    contracts bought less sold, the funds' trade) stand at what that call said, marked not
    live with its time and age (AGENTS rule 5); one never said stays "-". `shown`: the expiry
    and the look-back the page shows; a strike's cells are the call's strikes of those alone
    (_shown_strike_calls).
    """
    _day, sheets = matrix_record_store.calls(tk)
    if span.near_reason != NEAR_CLOSED or not sheets:
        return None
    sheet: CallSheet = sheets[-1]
    at = sheet["call_ts"]
    return LastCall(
        sheet,
        f"last value, {ct_label(at)} · {age_text(now.timestamp() - at)} old: not live",
        _shown_strike_calls(sheet, shown),
    )


def _standing_flow(flow: QuoteFlow, last: LastCall | None) -> QuoteFlow:
    """Return the Now panel's flow cells, each not known standing at the last call's."""
    if last is None or "last_now" not in last.sheet:
        return flow
    kept = last.sheet["last_now"]
    if flow["quote_flow"] is None and kept["quote_flow"] is not None:
        flow = {
            **flow,
            "quote_flow": kept["quote_flow"],
            "quote_flow_text": kept["quote_flow_text"],
            "quote_flow_from_pct": kept["quote_flow_from_pct"],
            "quote_flow_width_pct": kept["quote_flow_width_pct"],
            "quote_flow_reason": last.said,
            "quote_flow_aged": True,
        }
    if flow["price_response"] is None and kept["price_response"] is not None:
        flow = {
            **flow,
            "price_response": kept["price_response"],
            "price_response_text": kept["price_response_text"],
            "price_response_hover": None,
            "price_response_reason": last.said,
            "price_response_aged": True,
        }
    return flow


def _standing_day(day: DayMove, last: LastCall | None, open_now: bool) -> DayMove:
    """Return the day's move over the opening one: `day` in a session, the last call's with none.

    The reading is of a session. With none open (`open_now` False) the live one is not said:
    the chain's next expiry is by then another day's, and its straddle is no measure of the
    session past. What the newest call said of that session stands, marked not live, where
    that call said one; else none, with why.
    """
    if open_now:
        return day
    shut = day_move(None, SESSION_SHUT, SESSION_SHUT)
    kept = None if last is None else last.sheet.get("last_now")
    if last is None or kept is None or kept.get("day_move_ratio") is None:
        return shut
    return {
        **shut,
        "day_move_ratio": kept.get("day_move_ratio"),
        "day_move_ratio_text": kept.get("day_move_ratio_text"),
        "opening_straddle_said": kept.get("opening_straddle_said"),
        "day_move_reason": last.said,
    }


def _realized(candles: list[Candle], now: datetime) -> tuple[float | None, str | None]:
    """Return the newest session's realized volatility and, once it has closed, its mark.

    calc.obligations.realized_volatility's share of the price; after that session's close the
    words that mark it not live, with the close's time and its age (AGENTS rule 5).
    """
    held = realized_volatility(candles, sessions(), now)
    if held is None:
        return None, None
    share, shut = held
    if now < shut:
        return share, None
    age = age_text(now.timestamp() - shut.timestamp())
    return share, f"last value, {ct_label(shut.timestamp())} · {age} old: not live"


def _standing_funds(into: IntoClose, last: LastCall | None) -> IntoClose:
    """Return the into-the-close line, the funds' trade not known standing at the last call's.

    Shown alone: the line's verdict and the net hedging flow are of the session ahead, and a
    trade of the session past joins neither.
    """
    if last is None or "last_now" not in last.sheet or into["into_funds_text"] is not None:
        return into
    kept = last.sheet["last_now"]
    if kept["into_funds_text"] is None:
        return into
    return {
        **into,
        "into_funds_said": kept["into_funds_said"],
        "into_funds_text": kept["into_funds_text"],
        "into_funds_tone": kept["into_funds_tone"],
        "into_funds_reason": last.said,
        "into_funds_share": kept.get("into_funds_share"),
        "into_funds_share_text": kept.get("into_funds_share_text"),
    }


def _standing_row(row: TaggedRow, kept: LastRow, said: str) -> TaggedRow:
    """Return a shown row, each of its cells that stop with a session standing at `kept`'s."""
    if row["touch_near"] is None and kept["touch_near"] is not None:
        row = {
            **row,
            "touch_near": kept["touch_near"],
            "touch_near_text": kept["touch_near_text"],
            "touch_near_reason": said,
            "touch_near_aged": True,
        }
    if row["bought_sold"] is None and kept["bought_sold"] is not None:
        row = {
            **row,
            "bought_sold": kept["bought_sold"],
            "bought_sold_text": kept["bought_sold_text"],
            "bought_sold_from_pct": kept["bought_sold_from_pct"],
            "bought_sold_width_pct": kept["bought_sold_width_pct"],
            "bought_sold_hover": None,
            "bought_sold_reason": said,
        }
    if row["bought_sold_est"] is None and kept["bought_sold_est"] is not None:
        row = {
            **row,
            "bought_sold_est": kept["bought_sold_est"],
            "bought_sold_est_text": kept["bought_sold_est_text"],
            "bought_sold_est_from_pct": kept["bought_sold_est_from_pct"],
            "bought_sold_est_width_pct": kept["bought_sold_est_width_pct"],
            "bought_sold_est_reason": said,
        }
    return row


def _standing_rows(rows: list[TaggedRow], last: LastCall | None) -> list[TaggedRow]:
    """Return the shown rows, each one the last call said standing at it (_standing_row)."""
    if last is None:
        return rows
    calls: list[StrikeCall] = last.strike_calls
    kept = {call["strikePrice"]: call["last_row"] for call in calls if "last_row" in call}
    return [
        _standing_row(row, kept[row["strikePrice"]], last.said)
        if row["strikePrice"] in kept
        else row
        for row in rows
    ]


def _to_close_text(shut: datetime | None, now: datetime) -> str | None:
    """Return the time from `now` to the close `shut` in words, the close named when not today's.

    "2 h 00 m to the close"; "25 h 03 m to the close, Mon 12/14 03:00 PM CT". None with none.
    """
    if shut is None:
        return None
    left = f"{time_left_text((shut - now).total_seconds())} to the close"
    return left if et_date(shut) == et_date(now) else f"{left}, {ct_label(shut.timestamp())}"


class Agrees(TypedDict):
    """One reading's side, for the strip's "who agrees": its name, its tone and what it is."""

    agree_part: str
    #: "pos": to buy; "neg": to sell; "": even, or not known
    agree_tone: str
    #: the side in words: to buy, to sell, even, not known
    agree_said: str
    #: the size of the reading's dollars as the screen shows it; None when not known
    agree_amount_text: str | None
    agree_hover: str


#: a reading's side: its tone on the page and its words on hover
AGREE_SIDES = {
    1: ("pos", "to buy"),
    -1: ("neg", "to sell"),
    0: ("", "even"),
    None: ("", "not known"),
}


def _side(value: float | None) -> int | None:
    """Return the side a signed amount points: 1 a buy, -1 a sell, 0 even; None, not known."""
    if value is None:
        return None
    return (value > 0) - (value < 0)


def _agreement(owed: Summary, book: AtThePrice, left_out: str) -> list[Agrees]:
    """Return which way each reading points: positioning, trades, options, book.

    `left_out`: what the net by the close leaves out (left_out_by_close): with any, the
    positioning is said "partial" beside its dollars. The book's age is said beside its
    reading, and it points no way while its freshness or its coverage is not known
    (_book_vote). A reading not known says why on hover.
    """
    bid, ask, no_vote = book["book_bid_dollars"], book["book_ask_dollars"], book["book_vote_reason"]
    alone = book["book_alone_text"]
    parts: tuple[tuple[str, float | None, str, list[str]], ...] = (
        (
            "positioning",
            owed["by_close"],
            "what must trade by the close" + left_out,
            ["partial"] if left_out else [],
        ),
        (
            "trades",
            book["book_hit_dollars"],
            "Schwab's stock trades on the exchanges in the last minute",
            [],
        ),
        (
            "option flow",
            owed["option_flow"],
            "the dealers' hedges of the session's option trades",
            [],
        ),
        (
            "book",
            None if no_vote is not None or bid is None or ask is None else bid - ask,
            "the dollars resting to buy less those resting to sell on Schwab's stock books"
            + (f" ({alone}: {BOOK_ALONE_WHY})" if alone else "")
            + (f" ({no_vote})" if no_vote else ""),
            [
                *(said for said in (alone,) if said is not None),
                *(f"{aged} old" for aged in (book["book_age_text"],) if aged is not None),
            ],
        ),
    )
    return [
        {
            "agree_part": name,
            "agree_tone": AGREE_SIDES[_side(value)][0],
            "agree_said": AGREE_SIDES[_side(value)][1],
            "agree_amount_text": " · ".join(
                said
                for said in (None if value is None else dollars_text(abs(value)), *after)
                if said is not None
            )
            or None,
            "agree_hover": f"{what}: {AGREE_SIDES[_side(value)][1]}",
        }
        for name, value, what, after in parts
    ]


def _tags(
    levels: list[Level],
    rows: list[ShownRow],
    cells: Mapping[float, ScoredCells],
    grades: Mapping[float, Grade],
) -> Tags:
    """Place each key level against the shown strike rows (highest strike first).

    Each row with its strike's obligation cells and Hold score (`cells`). A level inside the
    rows is a tag on the row of the strike nearest its price (the lower one on a tie; decision
    64, O-5), with its own price (`rows`, each with its `tags`);
    `levels_above` / `levels_below`: the levels past the rows, in the levels' order. With no
    rows nothing is inside, above or below. Pure: the rows given are not changed.
    """
    if not rows:
        return {"rows": [], "levels_above": [], "levels_below": []}
    strikes = [row["strikePrice"] for row in rows]
    top, bottom = strikes[0], strikes[-1]
    tags: dict[float, list[Level]] = {s: [] for s in strikes}
    for lv in levels:
        price = lv["key_level_price"]
        at = nearest_strike(strikes, price) if bottom <= price <= top else None
        if at is not None:
            tags[at].append(lv)
    return {
        "rows": [
            {
                **r,
                **cells[k],
                **position,
                "tags": tags[k],
            }
            for r, k, position in zip(rows, strikes, _position(rows, grades), strict=True)
        ],
        "levels_above": [lv for lv in levels if lv["key_level_price"] > top],
        "levels_below": [lv for lv in levels if lv["key_level_price"] < bottom],
    }


def _matrix(
    tk: str,
    published: PublishedLevels,
    moved: tuple[Mapping[str, float], Valuation],
    chosen: str,
    now: datetime,
    start: int | None,
) -> tuple[Matrix, list[str]]:
    """Return the readings of one expiry of a priced chain: the one the matrix request shows.

    `moved`: what the day's trades added to the dealers' side of each contract
    (calc.dealer_position), and the price and instant the snapshot was priced at; `chosen` is an
    expiry of the snapshot's books (_confluence_expiries); its gamma if the price were at each
    strike, the dealers' side as those trades left it, priced at that same instant
    (calc.math_levels.expiry_gamma, for this expiry alone); its book on the
    prior day (None, no prior day held; an expiry that day does not list: every strike new); the
    regular session's visits at each strike so far; each strike over the look-back from minute
    `start` (_looks). With which contracts the gamma could not price (unpriced_note) and which
    the book's GEX, DEX, vanna and charm sums leave out (push.strike_rows.left_out_said), a note
    each; none when none is left out.
    """
    snap, prior_day = published.snap, published.prior_day
    exposures = expiry_book(snap.exposure_books, chosen)
    prior = None if prior_day is None else expiry_book(prior_day.exposure_books, chosen)
    # one reading of the expiry's contracts, as priced with the values pushed since, for the
    # gamma, each side's volatility and the look-back: a side's bid is one value in all three
    contracts = published.priced_by_expiry[chosen]
    changes, at = moved
    # in the matrix's process, as each array calculation of a frame is (CalcProcess)
    gamma, unpriced = MODEL.run(
        expiry_gamma,
        contracts,
        at.valued_at,
        sessions=at.sessions,
        product=at.option_product,
        moved=moved_rows(contracts, changes, at),
    )
    charms = snap.charm_by_expiry[chosen]
    matrix = build_matrix(
        exposures,
        charms,
        side_volatility(contracts),
        at.computed_spot,
        gamma,
        prior,
        visits(bar_store.bars_1m(tk, bar_store.BARS_KEPT), sorted(exposures), now, sessions()),
        _looks(contracts, now, start),
    )
    book = exposures.values()
    left_out = (
        unpriced_note(unpriced),
        left_out_said("GEX", 0, gex_left_out(book)),
        left_out_said("DEX", 0, dex_left_out(book)),
        # the settled contracts are the gamma curve's note's own, counted there once
        left_out_said("vanna", 0, vanna_left_out(book)),
        left_out_said("charm", 0, charm_left_out(charms.values())),
    )
    return matrix, [note for note in left_out if note is not None]


def _sigma_root_t(published: PublishedLevels, tk: str, expiry: str, now: datetime) -> float | None:
    """Return the expiry's one implied move (calc.confluence_composite.implied_move), or None.

    The volatility is the expiry's own (TerrainSnapshot.atm_iv_pct_by_expiry, a percent); the
    time is to its settlement at `now`, in years, by the one clock (time_et.time_to_expiry_years)
    from each of its contracts' expirationDate and settlementType as Schwab sent them. None when
    either is not known, or when the expiry's contracts settle at different times (an AM and a
    PM index series on one date): the expiry then has no one time left.
    """
    held, product = sessions(), option_close_product(tk)
    times = {
        time_to_expiry_years(
            c.expirationDate, now, sessions=held, settlement_type=c.settlementType, product=product
        )
        for c in published.chain_by_expiry[expiry]
        if c.expirationDate is not None
    }
    t = times.pop() if len(times) == 1 else None
    return implied_move(published.snap.atm_iv_pct_by_expiry[expiry], t)


def _chain_status(verdict: LevelsVerdict, sent: float, now: float, stood: str | None) -> str:
    """Return the matrix's status line: the levels' word, Schwab's time and its age, and why.

    `sent`: the newest of Schwab's times on the values the levels priced (levels_ts_utc);
    `stood`: the future whose traded dollars stand for an index's (_traded_bars), said last.
    """
    parts = [
        verdict["levels_state"],
        f"as of {ct_label(sent)}, {age_text(now - sent)} old",
    ]
    if verdict["levels_stale_reason"]:
        parts.append(verdict["levels_stale_reason"])
    if stood:
        parts.append(f"traded dollars: {stood}'s, est.")
    return " · ".join(parts)


class MapSpan(TypedDict):
    """A stretch of the ruler: where it starts, how wide it is, and its words."""

    from_pct: float
    width_pct: float
    span_said: str


def _span(scale: MapScale, low: float, high: float, said: str) -> MapSpan:
    """Return the stretch of `scale` from `low` to `high`, with its words."""
    start, width = scale.span_pct(low, high)
    return {"from_pct": start, "width_pct": width, "span_said": said}


#: the seconds before the regular close the into-the-close line is about: the last half
#: hour, the stretch the study measured (docs/SOURCES.md baltussen-2021)
INTO_CLOSE_SEC = CLOSING_MINUTES * 60.0
#: how far the ruler reaches each side of the live price, in moves left to the close: the
#: expected range (one) and as much again past it, as the agreed page draws it (message 282)
RULER_REACH_MOVES = 2.0


class Ruler(TypedDict):
    """The expected move's bar on the header's card, to the next regular close (_ruler).

    The live price's place and the expected range to the close, along one axis.
    """

    price_at_pct: float
    expected_range: MapSpan


def _ruler(spot: float | None, moves: Moves) -> Ruler | None:
    """Return the expected range around `spot` over the move left to the close; None with none.

    Its axis reaches RULER_REACH_MOVES of `moves.sigma_to_close` each side. With no live price
    or no move left there is none: the close's lean has none either, and its reason
    (calc.obligations.ahead, which reads the same price and move) is why.
    """
    scale = map_scale(spot, moves.sigma_to_close, RULER_REACH_MOVES)
    at = None if scale is None or spot is None else scale.at_pct(spot)
    if scale is None or at is None:
        return None
    return {
        "price_at_pct": at,
        "expected_range": _span(
            scale,
            scale.range_low,
            scale.range_high,
            f"expected range {price_text(scale.range_low)} to {price_text(scale.range_high)}",
        ),
    }


def confluence(
    tk: str,
    now: datetime,
    params: PanelAsk,
    priced: tuple[float | None, str, float | None] | None = None,
) -> MatrixAnswer | MatrixUnavailable:
    """Return the `confluence` panel at the page's one expiry choice (`params["expirationDate"]`).

    Over the look-back the page chose (`params["lookback"]`, one of LOOKBACKS; none or another:
    DEFAULT_LOOKBACK), its rows held at the centre the page was last served (`params["centre"]`,
    a strike, or None: around the price; read as every panel reads one, centre_asked).
    `priced`: confluence_payload's, the price the caller read for it.
    """
    expiry = expiry_chosen(params)
    if isinstance(expiry, str):
        return _unavailable(tk, expiry)
    centre = centre_asked(params)
    if isinstance(centre, str):
        return _unavailable(tk, centre)
    chosen = params.get("lookback")
    lookback = chosen if isinstance(chosen, str) and chosen in LOOKBACKS else DEFAULT_LOOKBACK
    return confluence_payload(tk, expiry.expirationDate, now, lookback, centre, priced)


def _front(published: PublishedLevels, tk: str, now: datetime) -> str | None:
    """Return the front expiry still open at `now` on `tk`'s priced chain; None with none."""
    return front_expiry(
        published.sent_chain, now, sessions=sessions(), product=option_close_product(tk)
    )


def first_view(tk: str, now: datetime, params: PanelAsk) -> bool:
    """Return whether `params` ask for the matrix's first view, the one the report card reads.

    The front expiry: All Expirations, or that expiry picked. The look-back is no part of
    it: no forecast reads it (measured 2026-12-27: each of LOOKBACKS issues the same).
    """
    published = published_levels(tk)
    expiry = expiry_chosen(params)
    if published is None or isinstance(expiry, str):
        return False
    return expiry.expirationDate in (None, _front(published, tk, now))


def _held_window(
    strikes: list[float], spot: float | None, centre: float | None
) -> tuple[int, int, WindowView]:
    """Return the matrix's rows: around `centre` while the live price lies within them.

    As a trading ladder holds its rows and moves only its price; around the strike nearest the
    price once it has left them, or with no listed centre (strike_rows.window, Auto).
    """
    spot_strike = nearest_strike(strikes, spot)
    held = centre if centre in strikes else None
    lo, hi, view = window(strikes, spot_strike, "auto", held, 0)
    if held is not None and spot is not None and not strikes[lo] <= spot <= strikes[hi]:
        return window(strikes, spot_strike, "auto", None, 0)
    return lo, hi, view


class Centre(TypedDict):
    """The strike the rows are centred on, which the page asks with again so they hold."""

    centre: float | None


class MatrixAnswer(Tags, Reads):
    """The `confluence` panel: one expiry's matrix rows, key levels, headline and cards."""

    notes: list[str]
    peaks: dict[str, float | None]
    view: Centre
    ticker: str
    available: Literal[True]
    reason: None
    expirationDate: str
    #: the expiry as the matrix's header names it (time_et.expiration_text)
    expirationDate_text: str
    status_text: str
    #: what must trade by the close, the pressure score and the book at the price
    obligations: Obligations
    #: the Ahead panel's ruler to the next regular close; None with no live price or no move
    #: to it, and the obligations' lean_reason says which
    ruler: Ruler | None
    #: the expiry against today ("same-day expiry", or its date) and the time left to the next
    #: regular close in words, the close named when it is not today's; the second None with none
    expiry_said: str
    to_close_text: str | None
    #: with no regular session open and a call held: that the cells which stop with a session
    #: show the last call's values, its time and age (AGENTS rule 5); None otherwise
    last_values_text: str | None
    #: said over the Touch 15 min column while its cells are that call's: LAST_SESSION
    touch_near_head_text: str | None
    #: when the into-the-close line's stretch begins, INTO_CLOSE_SEC before the next regular
    #: close as Schwab's /markets sent it, in Central Time; None with no close ahead held
    into_from_text: str | None


def confluence_payload(
    tk: str,
    expiry: str | None,
    now: datetime,
    lookback: str = DEFAULT_LOOKBACK,
    centre: float | None = None,
    priced: tuple[float | None, str, float | None] | None = None,
) -> MatrixAnswer | MatrixUnavailable:
    """Return the matrix of the priced chain, for the expiry and look-back the operator picks.

    `expiry`: the page's one expiry choice. None (All Expirations) is the front expiry still open.
    An expiry the chain does not list as open is answered with why, never another expiry's
    matrix. `lookback`: one of LOOKBACKS. `centre`: the strike the rows were last centred on; they
    stay there while the live price lies within them, as a trading ladder holds its rows and
    moves only its price, and are centred on the price again once it leaves them (`view`, sent
    back by the page). `priced`: the price the matrix is said at with its source and Schwab's
    time of it (push.spot.resolve_spot), read by the caller that keeps it with the answer
    (the record's call); None reads it here.
    """
    published = published_levels(tk)
    priced_at = None if published is None else published.snap.computed_spot
    valued_at = None if published is None else published.snap.valued_at
    if (
        published is None
        or not published.snap.exposure_books
        or published.levels_ts_utc is None  # a chain of no contract: no value priced
        or priced_at is None
        or valued_at is None
    ):
        return _unavailable(tk, "no priced chain is held for this ticker")
    live = published.snap
    today = et_date(now)
    every: list[ListedExpiry] = _confluence_expiries(live)
    listed: list[ListedExpiry] = [e for e in every if expiration_day(e["expirationDate"]) >= today]
    if not listed:
        return _unavailable(tk, "no expiry on this chain is still open")
    # All Expirations: the matrix reads one expiry, the front one at `now`, a settled one passed
    # over as on every panel (front_expiry); the operator's own pick is read as he picks it
    chosen = _front(published, tk, now) if expiry is None else expiry
    if chosen is None:
        return _unavailable(tk, "no expiry on this chain is still open")
    # the matrix reads no day count: an expiry Schwab sent none for is read like any other
    if all(e["expirationDate"] != chosen for e in listed):
        reason = f"the chain lists no open contracts for {expiration_text(chosen)}"
        return {**_unavailable(tk, reason), "expirationDate": chosen}
    start = _window_start(lookback, now)
    begun = None if isinstance(start, str) else start  # the window's first minute; None: none
    # the dealers' position now: the morning's open interest, moved by each contract's trades of
    # the day as the stream held them, over every open expiry (calc.dealer_position)
    chain = [c for e in listed for c in published.priced_by_expiry[e["expirationDate"]]]
    held = traded_today([c.symbol for c in chain if c.symbol], today.isoformat())
    # the scores run to the next regular close: from now in a session, and from the levels'
    # own valuation once the market has closed and they stand (calc.obligations.Horizon)
    span = horizon(sessions(), valued_at, now)
    # each part of the day's signed volume at its trust, and the puts near the price that
    # settle at that close on no side
    changes = on_no_side(
        trusted_changes(*part_changes(chain, held), SIDE_TRUST),
        (c for e in _settling(listed, span) for c in published.priced_by_expiry[e]),
        priced_at,
    )
    at = Valuation(priced_at, valued_at, sessions(), option_close_product(tk))
    stored, left_out = _matrix(tk, published, (changes, at), chosen, now, begun)
    fetched = published.computed_ts_utc
    live_spot, _src, _ts = priced or resolve_spot(tk, now=now.timestamp())
    sigma_root_t = _sigma_root_t(published, tk, chosen, now)
    same_day = expiration_day(chosen) == today
    markers = _confluence_markers(live, tk, now, same_day)
    levels = _screen_levels(markers, live_spot, sigma_root_t)
    strikes = stored.strikes
    lo, hi, view = _held_window(strikes, live_spot, centre)
    window = strikes[lo : hi + 1]
    shown = window_rows(stored, window, live.atm_iv_pct_by_expiry[chosen])
    near = near_price(strikes, live_spot, sigma_root_t, window)
    pressures = pressure(stored, near)
    rows: list[ShownRow] = at_price(shown, strikes, live_spot, sigma_root_t, pressures)
    close = _by_the_close(published, listed, live_spot, span, (changes, at))
    volume_of = _traded_bars(tk)
    candles, stood, size = volume_of
    # every strike of the expiry is read: the headline, the story and the model are over them
    # all; a strike's words and books are built for the window's rows, and for the strike at
    # the price, whose amplifier the regime says
    vanna = vanna_change(published.priced_by_expiry[chosen], changes, at)
    here = nearest_strike(strikes, live_spot)
    worded = set(window)
    if here is not None:
        worded.add(here)
    reads, cells = _obligations(stored, worded, live_spot, (candles, size), close, now, vanna)
    closing = closing_dollars(candles, sessions(), now)
    books = (
        _option_books(published.priced_by_expiry[chosen], window, now.timestamp()),
        _option_quotes(published.priced_by_expiry[chosen], window, now.timestamp()),
        _whole_book(published.snap, window),
    )
    traded = _traded_today(tk, now)
    # the funds' calculated trade, counted at the trust the record's mornings give it
    funds_trust = fund_trust(matrix_record_store.days(tk))
    funds = trusted_trade(
        _funds_rebalance(
            tk, price_row(tk, now.timestamp())["REGULAR_MARKET_CHANGE_PERCENT"], traded, now
        ),
        funds_trust,
    )
    # the page's dollars are what is still to make of it; the drift takes the whole trade, for
    # what is made is in the order's size (calc.obligations.drift_parts)
    left = span.horizon_days
    due = funds_still_due(funds, None if left is None else left * MINUTES_A_DAY)
    owed = summary(
        reads,
        live_spot,
        close,
        None if closing is None else closing * size,
        option_flow(chain, held),
        due,
    )
    resting = _at_the_price(tk, live_spot, now)
    push = net_push(close, due)
    unpriced = left_out_by_close(close, funds)
    usual = _usual_volume(volume_of, live_spot, now)
    # an expiry that settles before that close prices no move to it
    open_then = span.horizon_close is not None and expiration_day(chosen) >= et_date(
        span.horizon_close
    )
    priced_move = live.atm_iv_pct_by_expiry[chosen] if open_then else None
    # the ticker's own bars: an index's carry its prices, though no volume
    own_bars = bar_store.bars_1m(tk, bar_store.BARS_KEPT) if stood else candles
    # the chosen expiry's straddle at the price, marked: options priced on another price (an
    # index's on its future) make no smile of this one
    marked = _straddle_sent(
        {chosen: published.priced_by_expiry[chosen]}, live_spot, et_date(now), lambda top: top.MARK
    )
    # the net in its two parts: the model's drift and when each is made, and a family's alone
    moves = _moves(
        priced_move,
        live_spot,
        (None if push[0] is None else push_parts(close, funds), push[1]),
        usual,
        span,
        (published.priced_by_expiry[chosen], _session_open(own_bars, now)),
        hedging_offset(close),
        priced_elsewhere(marked, live_spot),
    )
    # the stock's order flow first: its push over the near window is the model's own
    steps = quote_steps(tk)
    flow = quote_flow(*steps, live_spot, now.timestamp() * 1000.0)
    pushed = flow_push(*steps, now.timestamp() * 1000.0, span.near_seconds)
    push_now = pushed["flow_push"]
    near_end, near_name = _near_window(span, now)
    mid_moved = mid_move(steps[0], now.timestamp() * 1000.0)
    refill = refill_now(steps[0], now.timestamp() * 1000.0)
    moves = replace(
        moves,
        near_drift=None if push_now is None or live_spot is None else push_now / live_spot,
        funds_out_reason=funds_out(funds),
        strikes_out_said=strikes_out_said(close),
        unwind_share_by_time=unwind_share_by_time(close),
        usual_variance_shares=usual_variance_shares(own_bars, sessions(), now),
        dealers_trust_said=TRUST_WORDS,
        funds_trust_said=funds_trust_words(funds_trust, ACT_FROM_DAYS),
        flow_trust_said=flow_trust_words(pushed),
    )
    # the one run every odds of the matrix is read from, in the model's own process; a part
    # of the push is no push a strike holds against: no Hold score, and why names it
    told = MODEL.run(
        modelled,
        {k: (row["amplifier"], row["to_get_through"]) for k, row in reads.items()},
        strikes,
        live_spot,
        moves,
        (None, f"{HOLD_PARTIAL}{unpriced}") if unpriced else push,
    )
    leans = told.leans
    moved = realized_move(live_spot, *_realized(own_bars, now))
    last = _last_call(tk, span, now, (chosen, lookback))
    push_line, push_note = _push_line(pushed, near_name, leans)
    short_gamma = _dealers_short_gamma(published, chain, changes)
    tagged = _tags(
        levels,
        rows,
        _scored((reads, cells), books, live_spot, told),
        strike_grades(
            matrix_record_store.days(tk), (row["strikePrice"] for row in rows), MODEL_VERSION
        ),
    )
    return {
        "obligations": {
            **owed,
            **resting,
            **leans,
            **told.first_touch,
            **moved,
            **_standing_day(
                _day_move(tk, published, moved["realized_move"], live_spot, now),
                last,
                span.near_reason != NEAR_CLOSED,
            ),
            **shares_due(push[0], live_spot, unpriced),
            **_standing_funds(
                into_close(
                    short_gamma,
                    # the change on the day is today's once the regular session has traded
                    price_row(tk, now.timestamp())["REGULAR_MARKET_CHANGE_PERCENT"]
                    if traded
                    else None,
                    due,
                    _future_close(tk, now),
                    part_made=due != funds,
                ),
                last,
            ),
            # the regime reads the live flow alone; a last value is shown, never read
            **_standing_flow(flow, last),
            **pushed,
            "near_seconds": span.near_seconds,
            "near_end_ts": near_end,
            "near_window_text": near_name,
            "flow_mid_move": mid_moved,
            "pressure_said": pressure_said(resting["book_hit_dollars"], mid_moved),
            "ask_refill": None if refill is None else refill.ask_refill,
            "bid_refill": None if refill is None else refill.bid_refill,
            "refill_said": refill_said(refill),
            "flow_push_line": push_line,
            "flow_push_note": push_note,
            **_regime(short_gamma, None if here is None else cells[here], flow),
            **squeeze(
                (
                    {k: amplifier_reach(row) for k, row in reads.items()},
                    {row["strikePrice"]: row["skew_change"] for row in rows},
                ),
                live_spot,
                flow["quote_flow"],
                told.variance_levels,
            ),
            "agree": _agreement(owed, resting, unpriced),
            "story_text": story(reads, near, live_spot, owed["by_close"]),
        },
        "ruler": _ruler(live_spot, moves),
        # the READ at the strikes beside the price, from the stock's own trades and quote
        **read_lines(
            tk,
            strikes,
            Beside(
                live_spot,
                flow["quote_flow"],
                mid_moved,
                usual_move(*steps, now.timestamp() * 1000.0),
                published.priced_by_expiry[chosen],
            ),
            now.timestamp(),
        ),
        "expiry_said": "same-day expiry" if same_day else f"expiry {expiration_text(chosen)}",
        "to_close_text": _to_close_text(span.horizon_close, now),
        "into_from_text": None
        if span.horizon_close is None
        else ct_dated(span.horizon_close.timestamp() - INTO_CLOSE_SEC, now.timestamp()),
        "notes": [note for note in (view["note"], *left_out) if note is not None],
        "peaks": {
            **stored.peaks,
            **obligation_peaks(cells[k] for k in window),
            **_shown_peaks(tagged["rows"]),
        },
        # the strike the rows are centred on: the page asks with it again, so they hold
        "view": {"centre": view["centre"]},
        "ticker": tk,
        "available": True,
        "reason": None,
        "expirationDate": chosen,
        "expirationDate_text": expiration_text(chosen),
        # the levels' one verdict (terrain_staleness): its word, the newest of Schwab's times on
        # the values priced and its age, and why when it is not LIVE or CLOSE (AGENTS rule 5)
        "status_text": _chain_status(
            terrain_staleness(
                fetched, tk, now=now.timestamp(), levels_ts_utc=published.levels_ts_utc
            ),
            published.levels_ts_utc,
            now.timestamp(),
            stood,
        ),
        **tagged,
        "rows": _standing_rows(tagged["rows"], last),
        "last_values_text": None if last is None else last.said,
        "touch_near_head_text": None if last is None else LAST_SESSION,
    }
