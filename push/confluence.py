"""The `confluence` panel: the Confluence matrix of one expiry, its key levels and its summary.

Read from State: the published levels (state.level_store), the price-level snapshot
(state.price_level_store), the hold counts (push.liquidity.held_counts), the 1-minute bars
(state.bar_store), each option contract's look-back record (app.options.order_flow.state) and the
live price.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from itertools import groupby, pairwise
from typing import Literal, NotRequired, TypedDict

from app.options.order_flow.state import (
    funds_held,
    look_back,
    newest_book,
    prints,
    quote_steps,
    traded_today,
)
from calc.confluence_composite import (
    ASSUMPTION,
    LOOK_REASON,
    SIDE_ESTIMATE,
    Distance,
    FamilyVote,
    MapScale,
    Matrix,
    PressureMark,
    ShownRow,
    StrikeLookBack,
    at_price,
    atm_iv_change,
    build_matrix,
    distance,
    expiry_flow,
    family_votes,
    implied_move,
    map_scale,
    near_price,
    pressure,
    pressure_marks,
    pressure_record,
    pressure_summary,
    side_volatility,
    window_rows,
)
from calc.l1_trade_observation import KeptPrint, net_signed_size
from calc.leveraged_funds import FUNDS, NO_FUNDS, rebalance
from calc.liquidity_value_engine import regular_open, visits
from calc.math_levels import expiry_gamma, unpriced_note
from calc.matrix_report import (
    CallSheet,
    Grade,
    LastRow,
    NextExpiryCall,
    StrikeCall,
    strike_grades,
)
from calc.micro_structure import Candle
from calc.obligations import (
    DRIFT_UNKNOWN,
    GAMMA_SIDES,
    NO_CLOSE_AHEAD,
    NO_IMPLIED_MOVE,
    Ahead,
    ByTheClose,
    HoldScore,
    Horizon,
    IntoClose,
    Moves,
    ObligationCells,
    Shares,
    Summary,
    TouchScore,
    absorption,
    ahead,
    closing_dollars,
    days_to_close,
    delta_decay,
    drift_to_close,
    hold_scores,
    horizon,
    into_close,
    net_push,
    obligation_cells,
    session_bars,
    session_days,
    shares_due,
    story,
    summary,
    touch_scores,
    unwind_settling,
    usual_day_volume,
)
from calc.obligations import peaks as obligation_peaks
from calc.option_book import leg, strike_resting
from calc.option_window import OptionFlow, option_flow, strike_look_back
from calc.order_flow import BOOK_VENUES, Book, book_age_sec, resting_dollars
from calc.quote_flow import QuoteFlow, from_middle, quote_flow, response_note
from calc.terrain_engine import (
    OPTION_LEVELS,
    SAME_DAY_LEVELS,
    TerrainSnapshot,
    charm_left_out,
    dex_left_out,
    expiry_book,
    flip_sentence,
    front_expiry,
    gex_left_out,
    nearest_strike,
    vanna_left_out,
)
from calc.terrain_read import (
    REGIME_NEGATIVE_GAMMA,
    REGIME_POSITIVE_GAMMA,
    REGIME_TEXT,
    REGIME_UNAVAILABLE,
)
from live_price_rows import PriceRow, price_row
from numeric_contract import (
    dollars_text,
    fixed_text,
    iv_text,
    price_text,
    signed_count_text,
    strike_text,
)
from option_contract import OptionContract
from push.answers import NotAvailable, not_available
from push.asked import PanelAsk
from push.levels import pin_note
from push.liquidity import held_counts, level_hold_text
from push.option_book import OPTIONS_BOOK
from push.spot import resolve_spot
from push.strike_rows import WindowView, centre_asked, expiry_chosen, left_out_said, window
from push.verdict import LevelsVerdict, terrain_staleness
from state import bar_store, matrix_record_store
from state.level_store import PublishedLevels, published_levels
from state.price_level_store import canonical_price_level_snapshot
from time_et import (
    age_text,
    ct_dated,
    ct_label,
    et_date,
    expiration_day,
    expiration_text,
    option_close_product,
    sessions,
    time_left_text,
    time_to_expiry_years,
    when_age,
)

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


def _window_open(tk: str, start: int | None) -> float | None:
    """Return the open of Schwab's 1-minute bar of the look-back's first minute; None: not held."""
    if start is None:
        return None
    bars = bar_store.bars_1m(tk, bar_store.BARS_KEPT)
    return next((c.OPEN_PRICE for c in bars if c.bar_start_ts == start * 60.0), None)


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


class ScoredCells(ObligationCells, HoldScore, TouchScore, BookCells):
    """A strike's obligation and option-book cells with its Hold score and its touch score."""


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
    #: the tags on one line: the first with its price and how many more ("VWAP 707.06 +1"); ""
    #: with none
    tags_said: str
    #: every tag's own hover, joined; "" with none
    tags_hover: str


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
    #: both sides in words with the book's time and age; None with no book, `book_reason` why
    book_text: str | None
    book_reason: str | None


NO_STOCK_BOOK = "Schwab has sent no stock book of this ticker since the console started"


#: the seconds of Schwab's stock trades the price line's "hitting the book" is read over
HIT_WINDOW_SEC = 60.0


def hitting(
    tape: list[KeptPrint], spot: float | None, now_ms: float
) -> tuple[float | None, str | None]:
    """Return (the dollars a minute taken from a ticker's book, its words); each None unknown.

    `tape`: the ticker's stock trades as the console keeps them. The size bought less the size
    sold by those of the HIT_WINDOW_SEC before `now_ms`, each signed against the quote it traded
    at (calc.l1_trade_observation.net_signed_size), at the live price `spot` (est.): positive,
    buyers are taking the offers.
    """
    net = net_signed_size(tape, HIT_WINDOW_SEC, now_ms)
    if net is None or spot is None:
        return None, None
    dollars = net * spot * 60.0 / HIT_WINDOW_SEC
    if dollars == 0:
        return dollars, "buyers and sellers even at the book (est.)"
    who = "buyers" if dollars > 0 else "sellers"
    return dollars, f"{who} hitting the book at {dollars_text(abs(dollars))} a minute (est.)"


def _at_the_price(tk: str, spot: float | None, now: datetime) -> AtThePrice:
    """Return what rests on Schwab's NYSE and Nasdaq books of `tk`, and what is taken from them."""
    bid, ask, ms = resting_dollars({v: newest_book(tk, v) for v in BOOK_VENUES})
    held = bid is not None and ask is not None
    when = (
        None if ms is None else when_age(ct_label(ms / 1000.0), book_age_sec(ms, now.timestamp()))
    )
    hit, hit_text = hitting(prints(tk), spot, now.timestamp() * 1000.0)
    said = " · ".join(
        part
        for part in (
            hit_text,
            f"{dollars_text(bid)} resting to buy · {dollars_text(ask)} resting to sell",
            None if when is None else f"Schwab's book {when}",
        )
        if part is not None
    )
    return {
        "book_bid_dollars": bid,
        "book_ask_dollars": ask,
        "book_hit_dollars": hit,
        "book_hit_text": hit_text,
        "book_text": said if held else None,
        "book_reason": None if held else NO_STOCK_BOOK,
    }


class Regime(TypedDict):
    """The gamma regime on the Now panel's gauge, and the price's response beside it (_regime)."""

    #: the regime and the amplifier at the strike nearest the price: "Short gamma, moves ×1.2"
    gamma_regime_text: str | None
    #: "neg" where the dealers add to a move, "pos" where they dampen one; None not known
    gamma_regime_tone: str | None
    #: the dot's place on the gauge: that amplifier's (amplifier_place); None with none
    gamma_regime_place: float | None
    #: the dot's tone, that amplifier's own (amplifier_tone); None with none
    gamma_regime_dot_tone: str | None
    gamma_regime_reason: str | None
    #: the amplifier at the strike nearest the price, the one the regime's words and the
    #: touch scores carry (calc.obligations.touch_scores); None with none
    amplifier: float | None
    #: whether the price's response agrees with the regime, in words; None when not known
    price_response_note: str | None


#: each regime the levels serve as the dealers' side of gamma: True short (they add to a move)
SHORT_GAMMA = {
    REGIME_NEGATIVE_GAMMA: True,
    REGIME_POSITIVE_GAMMA: False,
    REGIME_UNAVAILABLE: None,
}


def _regime(short_gamma: bool | None, here: ObligationCells | None, flow: QuoteFlow) -> Regime:
    """Return the Now panel's gamma regime: the levels' own, with the amplifier at the price.

    `here`: the cells of the strike nearest the live price, None with no price.
    """
    moves = None if here is None else here["amplifier_text"]
    return {
        "gamma_regime_text": None
        if short_gamma is None
        else GAMMA_SIDES[short_gamma]
        if moves is None
        else f"{GAMMA_SIDES[short_gamma]}, moves {moves}",
        "gamma_regime_tone": None if short_gamma is None else "neg" if short_gamma else "pos",
        "gamma_regime_place": None if here is None else here["amplifier_place"],
        "gamma_regime_dot_tone": None if here is None else here["amplifier_tone"],
        "gamma_regime_reason": GAMMA_UNKNOWN if short_gamma is None else None,
        "amplifier": None if here is None else here["amplifier"],
        "price_response_note": response_note(flow["price_response"], short_gamma),
    }


class Obligations(Summary, AtThePrice, Ahead, Shares, IntoClose, QuoteFlow, Regime):
    """The matrix's headline: the obligations, the book at the price, Now, Ahead and the close."""

    agree: list[Agrees]
    #: the road in one line: how far the price runs each way before a strike stands in it, and
    #: which way the close pushes (calc.obligations.story); None with no live price or no read
    story_text: str | None


def _obligations(
    stored: Matrix,
    shown: list[float],
    spot: float | None,
    candles: list[Candle],
    close: ByTheClose,
    now: datetime,
) -> dict[float, ObligationCells]:
    """Return each shown strike's obligation cells at the live price (calc.obligations).

    What the market traded for a move at each strike, from `candles` (the ticker's 1-minute bars
    as the bar store holds them); the dealers' trade from the matrix's own gamma and vanna
    there; `close`: what they must trade by the close, over every open expiry (_by_the_close).
    """
    absorbed = absorption(session_bars(candles, sessions(), now), shown)
    return {
        k: obligation_cells(k, spot, (r.gamma_here, r.vanna), absorbed, close)
        for k in shown
        for r in (stored.readings[k],)
    }


def _by_the_close(
    published: PublishedLevels, listed: list[ListedExpiry], spot: float | None, span: Horizon
) -> ByTheClose:
    """Return what the dealers must trade by the next close, over every open expiry of the chain.

    `span`: the levels' Horizon. The expiries that settle on its close's day unwind their whole
    hedge at the live price (expiry_unwind); every later one decays by its charm over its days;
    one that settled before it (today's, read after its close) owes nothing more. With no close
    ahead nothing is owed by one, and both reasons say so.
    """
    if span.horizon_close is None or span.horizon_days is None:
        return ByTheClose({}, NO_CLOSE_AHEAD, {}, NO_CLOSE_AHEAD)
    closing = et_date(span.horizon_close)
    days = {e["expirationDate"]: expiration_day(e["expirationDate"]) for e in listed}
    settling = [e for e, day in days.items() if day == closing]
    charms = (
        {k: bucket["net_charm"] for k, bucket in published.snap.charm_by_expiry[e].items()}
        for e, day in days.items()
        if day > closing
    )
    decay, decay_reason = delta_decay(charms, spot, span.horizon_days)
    unwind, unwind_reason = unwind_settling([published.priced_by_expiry[e] for e in settling], spot)
    return ByTheClose(decay, decay_reason, unwind, unwind_reason)


def _funds_rebalance(tk: str, now: datetime) -> tuple[float | None, str | None]:
    """Return the leveraged funds' trade by today's close for `tk`, or why there is none.

    Each listed fund as Schwab sent it today, at Schwab's regular-session change on the day for
    `tk` (REGULAR_MARKET_CHANGE_PERCENT of its price row: the funds follow the session's return,
    not a pre-market move), while today's regular session has time left.
    """
    listed = FUNDS.get(tk)
    if listed is None:
        return None, NO_FUNDS
    row: PriceRow = price_row(tk, now.timestamp())
    return rebalance(
        listed,
        funds_held(listed, et_date(now)),
        row["REGULAR_MARKET_CHANGE_PERCENT"],
        days_to_close(sessions(), now),
    )


def _option_flow(
    published: PublishedLevels, listed: list[ListedExpiry], now: datetime
) -> OptionFlow:
    """Return the day's option flow over every open expiry of the chain (calc.option_window)."""
    contracts = [c for e in listed for c in published.chain_by_expiry[e["expirationDate"]]]
    held = traded_today([c.symbol for c in contracts if c.symbol], et_date(now).isoformat())
    return option_flow(contracts, held)


def _scored(
    cells: Mapping[float, ObligationCells],
    books: Mapping[float, BookCells],
    spot: float | None,
    push: tuple[float | None, str | None],
    moves: Moves,
) -> dict[float, ScoredCells]:
    """Return each strike's cells with its scores and what rests on its option books.

    The Hold score is in dollars of stock (calc.obligations.hold_scores): the dollars to carry
    the live price `spot` through the strike against `push`, what must trade by the close.
    The touch score is the odds of the price touching the strike over `moves`, and of the
    strike holding once touched (calc.obligations.touch_scores).
    """
    through = {k: row["to_get_through"] for k, row in cells.items()}
    scores = hold_scores(through, spot, push, moves.sigma_to_close)
    runs_away = {k for k, v in through.items() if v is not None and v <= 0}
    touches = touch_scores(
        {k: row["amplifier"] for k, row in cells.items()}, spot, moves, runs_away
    )
    return {k: {**cells[k], **scores[k], **touches[k], **books[k]} for k in cells}


def _moves(
    atm_iv_pct: float | None,
    spot: float | None,
    push: tuple[float | None, str | None],
    day_volume: float | None,
    span: Horizon,
) -> Moves:
    """Return what the price can do over the levels' Horizon `span` (calc.obligations.Moves).

    The move the at-the-money volatility `atm_iv_pct` implies over its days and over its close's
    whole session, each a share of the price; the drift of `push`, what must trade by the
    close, against the stock's usual day volume `day_volume`. With no move to the close, why:
    no close is ahead, or one is and the volatility gives none.
    """
    shut, left = span.horizon_close, span.horizon_days
    whole = None if shut is None else session_days(sessions(), shut)
    drift = drift_to_close(
        push[0],
        spot,
        implied_move(atm_iv_pct, None if whole is None else whole / 365.0),
        day_volume,
    )
    sigma = implied_move(atm_iv_pct, None if left is None else left / 365.0)
    return Moves(
        sigma_to_close=sigma,
        drift=drift,
        drift_reason=push[1] if push[0] is None else None if drift is not None else DRIFT_UNKNOWN,
        near_share=span.near_share,
        sigma_reason=None if sigma else NO_CLOSE_AHEAD if left is None else NO_IMPLIED_MOVE,
    )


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
    if span.near_share is not None or not sheets:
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
        }
    if flow["price_response"] is None and kept["price_response"] is not None:
        flow = {
            **flow,
            "price_response": kept["price_response"],
            "price_response_text": kept["price_response_text"],
            "price_response_hover": None,
            "price_response_reason": last.said,
        }
    return flow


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
    }


def _standing_row(row: TaggedRow, kept: LastRow, said: str) -> TaggedRow:
    """Return a shown row, each of its cells that stop with a session standing at `kept`'s."""
    if row["touch_near"] is None and kept["touch_near"] is not None:
        row = {
            **row,
            "touch_near": kept["touch_near"],
            "touch_near_text": kept["touch_near_text"],
            "touch_reason": said,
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


def _agreement(owed: Summary, book: AtThePrice) -> list[Agrees]:
    """Return which way each independent reading points: positioning, trades, options, book."""
    bid, ask = book["book_bid_dollars"], book["book_ask_dollars"]
    parts = (
        ("positioning", owed["by_close"], "what must trade by the close"),
        ("trades", book["book_hit_dollars"], "Schwab's stock trades of the last minute"),
        ("option flow", owed["option_flow"], "the dealers' hedges of today's option trades"),
        (
            "book",
            None if bid is None or ask is None else bid - ask,
            "the dollars resting to buy less those resting to sell on Schwab's stock books",
        ),
    )
    return [
        {
            "agree_part": name,
            "agree_tone": AGREE_SIDES[_side(value)][0],
            "agree_hover": f"{what}: {AGREE_SIDES[_side(value)][1]}",
        }
        for name, value, what in parts
    ]


def _one_name(names: list[str]) -> str:
    """Return one line for key levels that stand together: the first's name and how many more.

    "Gamma Call +5" for six; "" for none. Each is named whole on the line's hover.
    """
    return names[0] + (f" +{len(names) - 1}" if len(names) > 1 else "") if names else ""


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
                "tags_said": _one_name([lv["text"] for lv in tags[k]]),
                "tags_hover": " · ".join(lv["hover"] for lv in tags[k]),
            }
            for r, k, position in zip(rows, strikes, _position(rows, grades), strict=True)
        ],
        "levels_above": [lv for lv in levels if lv["key_level_price"] > top],
        "levels_below": [lv for lv in levels if lv["key_level_price"] < bottom],
    }


def _matrix(
    tk: str,
    published: PublishedLevels,
    priced: tuple[float, datetime],
    chosen: str,
    now: datetime,
    start: int | None,
) -> tuple[Matrix, list[str]]:
    """Return the readings of one expiry of a priced chain: the one the matrix request shows.

    `priced`: the price and the instant the snapshot was priced at; `chosen` is an expiry of the
    snapshot's books (_confluence_expiries); its gamma if the price were at each strike, priced
    at that same instant (calc.math_levels.expiry_gamma, for this expiry alone); its book on the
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
    gamma, unpriced = expiry_gamma(
        contracts,
        priced[1],
        sessions=sessions(),
        product=option_close_product(tk),
    )
    charms = snap.charm_by_expiry[chosen]
    matrix = build_matrix(
        exposures,
        charms,
        side_volatility(contracts),
        priced[0],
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


def _chain_status(verdict: LevelsVerdict, sent: float, now: float) -> str:
    """Return the matrix's status line: the levels' word, Schwab's time and its age, and why.

    `sent`: the newest of Schwab's times on the values the levels priced (levels_ts_utc).
    """
    parts = [
        verdict["levels_state"],
        f"chain as of {ct_label(sent)}, {age_text(now - sent)} old",
    ]
    if verdict["levels_stale_reason"]:
        parts.append(verdict["levels_stale_reason"])
    return " · ".join(parts)


#: the kind of move the options' gamma at the price makes, the read the research supports (true
#: positions: Ni, Pearson, Poteshman and White 2021; Baltussen, Da, Lammers and Martens 2021;
#: Adams and co-authors 2026 for same-day options), as (headline, tone, what the hedging does),
#: by every regime the levels serve: none while the gamma at the price is not known
KIND_OF_MOVE: dict[str, tuple[str, str, str] | None] = {
    REGIME_NEGATIVE_GAMMA: (
        "Wider, continuing moves",
        "neg",
        "the hedging chases moves instead of absorbing them: larger ranges, follow-through, and "
        "continuation late in the day",
    ),
    REGIME_POSITIVE_GAMMA: (
        "Calmer, reverting moves",
        "pos",
        "the hedging absorbs moves: smaller ranges and more reversals",
    ),
    REGIME_UNAVAILABLE: None,
}
#: what every reading of direction says until its record passes the test of decision 56
UNTESTED = "untested · direction words wait for 20 ordinary sessions and the test (decision 56)"


#: each family's card: its title, and what it says it read
FAMILY_TITLES = {
    "positioning": "POSITIONING (OPEN INTEREST, GREEKS)",
    "option trades": "OPTION TRADES · HEDGING FLOW",
    "volatility": "VOLATILITY · AT THE MONEY",
    "stock book": "STOCK BOOK AND TAPE",
}
#: a vote's tone: +1 wider and continuing, -1 calmer and reverting
VOTE_TONE = {1: "neg", -1: "pos"}


class Family(TypedDict):
    """One family's card under the headline: its title, what it read, and its vote's tone."""

    title: str
    text: str
    tone: str | None


class Headline(TypedDict):
    """The matrix's headline: the kind of move, its tone and note, and the families' cards.

    `estimate_said`: the word beside the kind of move that says it is an estimate (None with no
    kind of move); `move_note`: what the gamma at the price does, in words (_kind_note).
    """

    text: str | None
    estimate_said: str | None
    tone: str | None
    move_note: str
    record: str
    families: list[Family]
    grade_text: str | None


def _headline(
    live: TerrainSnapshot, votes: tuple[FamilyVote, ...], live_spot: float | None
) -> Headline:
    """Return the matrix's headline: the kind of move the gamma at the price makes, est.

    With each family's card and how many of those measured agree with it, every one untested,
    and the live price's side of the flip.
    """
    families: list[Family] = [
        {
            "title": FAMILY_TITLES[v.family],
            "text": v.text,
            "tone": None if v.vote is None else VOTE_TONE[v.vote],
        }
        for v in votes
    ]
    kind = KIND_OF_MOVE[live.regime]
    measured = [v for v in votes if v.vote is not None]
    agree = sum(v.vote == votes[0].vote for v in measured)
    return {
        "text": None if kind is None else kind[0],
        "estimate_said": None if kind is None else ESTIMATE,
        "tone": None if kind is None else kind[1],
        "move_note": GAMMA_UNKNOWN if kind is None else _kind_note(live, kind[2], live_spot),
        "record": UNTESTED,
        "families": families,
        "grade_text": None
        if kind is None
        else f"{agree} of {len(measured)} families measured agree, one equal vote each",
    }


#: why the headline has no kind of move
GAMMA_UNKNOWN = "the gamma at the price is not known"
#: the word beside the kind of move: it is the convention's estimate (ASSUMPTION, never a fact)
ESTIMATE = "est."


def _kind_note(live: TerrainSnapshot, effect: str, live_spot: float | None) -> str:
    """Return what the gamma at the price does, in words, and the live price's side of the flip.

    The side is said where it is known (flip_sentence), and left out where it is not.
    """
    note = (
        f"The options' gamma at the price is {REGIME_TEXT[live.regime].lower()} ({ASSUMPTION}), "
        f"so {effect}."
    )
    side = flip_sentence(live.to_dict(), live_spot)
    return note if side is None else f"{note} {side}"


class Card(TypedDict):
    """One summary card: its label, value as the screen shows it, line beneath, tone and hover.

    `live_price`: the SPOT card, where the page draws the price row. `on_price_map`: a card whose
    value the price map draws (the price, the regime's zone, the flip's level), which the page
    leaves out while a map is served.
    """

    label: str
    value_text: str | None
    sub: str | None
    tone: str | None
    hover: str | None
    live_price: NotRequired[bool]
    on_price_map: NotRequired[bool]


def _cards(
    spot: float | None,
    live: TerrainSnapshot,
    chosen: str,
    sigma_root_t: float | None,
) -> list[Card]:
    """Return the summary's cards, each its label, value, line beneath, tone and hover.

    The SPOT card is the live price's place (`live_price`): the page draws the price row in it,
    the one producer, never a copy served here. The others' distances are from `spot`, the live
    price.
    """
    flip = distance(live.gamma_flip, spot, sigma_root_t) if live.gamma_flip else None
    pin = distance(live.pin_candidate, spot, sigma_root_t) if live.pin_candidate else None
    kind = KIND_OF_MOVE[live.regime]
    tone = None if kind is None else kind[1]
    minutes = live.pin_minutes_to_close
    return [
        {
            "label": "SPOT",
            "value_text": None,
            "sub": None,
            "tone": None,
            "hover": None,
            "live_price": True,
            "on_price_map": True,
        },
        {
            "label": "GAMMA REGIME",
            "value_text": REGIME_TEXT[live.regime],
            "sub": "est. · the convention's sign",
            "tone": tone,
            "hover": f"The sign of the whole book's net gamma at the price, on {ASSUMPTION}.",
            "on_price_map": True,
        },
        {
            "label": "GAMMA FLIP",
            "value_text": price_text(live.gamma_flip),
            "sub": None
            if flip is None
            else " · ".join(
                t for t in (flip["distance_text"], flip["sigma_text"], "model · whole book") if t
            ),
            "tone": None,
            "hover": "The modelled price where the whole book's net gamma changes sign; no "
            "published test of it as a level.",
            "on_price_map": True,
        },
        {
            "label": "OI PIN (EXPIRY DAY)",
            "value_text": price_text(live.pin_candidate),
            "sub": None
            if pin is None or minutes is None
            else " · ".join(
                t
                for t in (
                    pin["distance_text"],
                    pin["sigma_text"],
                    f"{fixed_text(minutes, 0)} min to the close",
                )
                if t
            ),
            "tone": None,
            "hover": None
            if pin is None
            else f"{pin_note(live)} Size, not direction: about one more close in a hundred lands "
            "on it for single stocks; none found for ETFs or same-day options (Ni, Pearson and "
            "Poteshman 2005).",
        },
        {
            "label": f"AT-THE-MONEY IV · {expiration_text(chosen)}",
            "value_text": iv_text(live.atm_iv_pct_by_expiry[chosen]),
            "sub": "derived · the two strikes the price is between",
            "tone": None,
            "hover": "The chosen expiry's at-the-money volatility: the mean of Schwab's volatility "
            "at the two strikes the price lies between (docs/derived_register.md).",
        },
    ]


class MapMark(TypedDict):
    """A mark on the price map: where it lies along the axis, its words and its hover."""

    at_pct: float
    mark_said: str
    mark_hover: str | None


class MapSpan(TypedDict):
    """A stretch of the price map: where it starts, how wide it is, its words and its tone."""

    from_pct: float
    width_pct: float
    span_said: str
    span_tone: str | None


class MapSize(TypedDict):
    """A side's highest-pressure strike on the price map: its place, its score and its hover."""

    at_pct: float
    height_pct: float
    size_hover: str


class PriceMap(TypedDict):
    """The matrix's price map: the live price's place, the gamma zones, the range and the levels.

    `map_levels`: the key levels on the map; `levels_low`, `levels_high`: those past its ends.
    """

    price_at_pct: float
    gamma_zones: list[MapSpan]
    expected_range: MapSpan
    ticks: list[MapMark]
    map_levels: list[MapMark]
    sizes: list[MapSize]
    levels_low: list[Level]
    levels_high: list[Level]


def _span(scale: MapScale, low: float, high: float, said: str, tone: str | None) -> MapSpan:
    """Return the stretch of `scale` from `low` to `high`, with its words and its tone."""
    start, width = scale.span_pct(low, high)
    return {"from_pct": start, "width_pct": width, "span_said": said, "span_tone": tone}


def _marks(scale: MapScale, said_at: Iterable[tuple[float, str, str | None]]) -> list[MapMark]:
    """Return a mark for each price of `said_at` on `scale`, with its words and its hover.

    `said_at`: each price with its words and its hover, in the order served. A price past either
    end of the axis is no mark.
    """
    return [
        {"at_pct": where, "mark_said": said, "mark_hover": hover}
        for price, said, hover in said_at
        if (where := scale.at_pct(price)) is not None
    ]


#: the regime across the gamma flip from each regime: the flip is the price where the sign turns,
#: and across it a regime not known is not known
ACROSS_FLIP = {
    REGIME_NEGATIVE_GAMMA: REGIME_POSITIVE_GAMMA,
    REGIME_POSITIVE_GAMMA: REGIME_NEGATIVE_GAMMA,
    REGIME_UNAVAILABLE: REGIME_UNAVAILABLE,
}


def _zones(scale: MapScale, live: TerrainSnapshot, priced_at: float) -> list[MapSpan]:
    """Return the map's gamma zones: the regime each side of the flip, est.

    The regime is the levels' own at the price they were priced at (`priced_at`), and across the
    flip its opposite; one zone when the flip is not on the map or not known. A stretch whose
    regime is not known is no zone.
    """
    flip = live.gamma_flip
    edges = [scale.map_low, scale.map_high]
    if flip and scale.map_low < flip < scale.map_high:
        edges.insert(1, flip)
    zones: list[MapSpan] = []
    for low, high in pairwise(edges):
        same_side = not flip or (low < flip) == (priced_at < flip)
        regime = live.regime if same_side else ACROSS_FLIP[live.regime]
        kind = KIND_OF_MOVE[regime]
        if kind:
            zones.append(_span(scale, low, high, REGIME_TEXT[regime], kind[1]))
    return zones


#: the seconds before the regular close the into-the-close line is about: the last hour
INTO_CLOSE_SEC = 3600.0
#: how far the ruler reaches each side of the live price, in moves left to the close: the
#: expected range (one) and as much again past it, as the agreed page draws it (message 282)
RULER_REACH_MOVES = 2.0
#: the most strikes the ruler's axis names; a chain with more inside it names round prices
RULER_TICKS = 17


class Ruler(TypedDict):
    """The Ahead panel's price ruler, to the next regular close (_ruler).

    The live price's place, the expected range to the close, the axis's prices, the key levels
    on it, and the way the net hedging flow leans the price by the close.
    """

    price_at_pct: float
    expected_range: MapSpan
    ticks: list[MapMark]
    ruler_levels: list[MapMark]
    #: the lean in words ("lean +24¢"); None while the drift is not known
    lean_text: str | None


def _ruler(
    spot: float | None, moves: Moves, strikes: list[float], levels: list[Level], close: Ahead
) -> Ruler | None:
    """Return the price ruler around `spot` over the move left to the close; None with none.

    Its axis reaches RULER_REACH_MOVES of `moves.sigma_to_close` each side; it names each of the
    expiry's `strikes` on it, or round prices when they are more than RULER_TICKS; the key levels
    at one price are one mark (_one_name); a key level past its ends is not on it (the full price
    map names those). With no live price or no move left there is no ruler: the close's lean has
    none either, and its reason (`close`'s lean_reason, calc.obligations.ahead, which reads the
    same price and move) is why.
    """
    scale = map_scale(spot, moves.sigma_to_close, RULER_REACH_MOVES)
    at = None if scale is None or spot is None else scale.at_pct(spot)
    if scale is None or at is None:
        return None
    inside = [k for k in strikes if scale.map_low <= k <= scale.map_high]
    named = inside if len(inside) <= RULER_TICKS else scale.ticks(RULER_TICKS)
    by_price = sorted(levels, key=lambda lv: lv["key_level_price"])
    at_prices = [
        (price, list(group))
        for price, group in groupby(by_price, key=lambda lv: lv["key_level_price"])
    ]
    drift = close["drift_dollars"]
    return {
        "price_at_pct": at,
        "expected_range": _span(
            scale,
            scale.range_low,
            scale.range_high,
            f"expected range {price_text(scale.range_low)} to {price_text(scale.range_high)}",
            None,
        ),
        "ticks": _marks(scale, ((tick, strike_text(tick), None) for tick in named)),
        "ruler_levels": _marks(
            scale,
            (
                (
                    price,
                    _one_name([lv["abbrev"] for lv in here]),
                    " · ".join(lv["hover"] for lv in here),
                )
                for price, here in at_prices
            ),
        ),
        "lean_text": None if drift is None else f"lean {close['drift_dollars_text']}",
    }


def _price_map(
    scale: MapScale | None,
    live_spot: float | None,
    live: TerrainSnapshot,
    priced_at: float,
    levels: list[Level],
    marks: tuple[PressureMark, ...],
) -> PriceMap | None:
    """Return the matrix's price map around the live price; None when it has no axis.

    Every key level is on it or named past one of its ends, none left out; each side's
    highest-pressure strike stands as tall as its score.
    """
    at = None if scale is None or live_spot is None else scale.at_pct(live_spot)
    if scale is None or at is None:
        return None
    # in price order, the order the page lays the names out in (it sorts nothing)
    by_price = sorted(levels, key=lambda lv: lv["key_level_price"])
    sized = [(m, scale.at_pct(m.strikePrice)) for m in marks]
    return {
        "price_at_pct": at,
        "gamma_zones": _zones(scale, live, priced_at),
        "expected_range": _span(
            scale,
            scale.range_low,
            scale.range_high,
            f"Expected range {price_text(scale.range_low)} to "
            f"{price_text(scale.range_high)}: one implied move each side of the price",
            None,
        ),
        "ticks": _marks(scale, ((tick, strike_text(tick), None) for tick in scale.ticks())),
        "map_levels": _marks(
            scale, ((lv["key_level_price"], lv["text"], lv["hover"]) for lv in by_price)
        ),
        "sizes": [
            {
                "at_pct": where,
                "height_pct": m.score,
                "size_hover": f"Highest pressure {m.side_said}. A size, not a direction.",
            }
            for m, where in sized
            if where is not None
        ],
        # a level past an end of the axis is named there (at_pct places none of them)
        "levels_low": [lv for lv in by_price if lv["key_level_price"] < scale.map_low],
        "levels_high": [lv for lv in by_price if lv["key_level_price"] > scale.map_high],
    }


def confluence(tk: str, now: datetime, params: PanelAsk) -> MatrixAnswer | MatrixUnavailable:
    """Return the `confluence` panel at the page's one expiry choice (`params["expirationDate"]`).

    Over the look-back the page chose (`params["lookback"]`, one of LOOKBACKS; none or another:
    DEFAULT_LOOKBACK), its rows held at the centre the page was last served (`params["centre"]`,
    a strike, or None: around the price; read as every panel reads one, centre_asked).
    """
    expiry = expiry_chosen(params)
    if isinstance(expiry, str):
        return _unavailable(tk, expiry)
    centre = centre_asked(params)
    if isinstance(centre, str):
        return _unavailable(tk, centre)
    chosen = params.get("lookback")
    lookback = chosen if isinstance(chosen, str) and chosen in LOOKBACKS else DEFAULT_LOOKBACK
    return confluence_payload(tk, expiry.expirationDate, now, lookback, centre)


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


class LookbackChoice(TypedDict):
    """One look-back the page offers: its key, its words, and whether it is the one chosen."""

    choice_key: str
    text: str
    on: bool


class Lookback(TypedDict):
    """The look-back as served: the choice, the choices, and the window's start in words."""

    chosen: str
    choices: list[LookbackChoice]
    start_text: str | None
    reason: str | None


class Centre(TypedDict):
    """The strike the rows are centred on, which the page asks with again so they hold."""

    centre: float | None


class MatrixAnswer(Tags):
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
    #: the highest-pressure strike above the price and below it, in words; None: none scored
    pressure_summary: str | None
    #: what the record says of the pressure columns for this ticker: the word under each head,
    #: and the head's hover (calc.confluence_composite.pressure_record)
    pressure_record: str
    pressure_record_hover: str
    kind_of_move: Headline
    #: what must trade by the close, the pressure score and the book at the price
    obligations: Obligations
    #: the price map under the headline; None while the live price or its implied move is not known
    price_map: PriceMap | None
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
    #: when the into-the-close line's stretch begins, INTO_CLOSE_SEC before the next regular
    #: close as Schwab's /markets sent it, in Central Time; None with no close ahead held
    into_from_text: str | None
    lookback: Lookback
    cards: list[Card]


def _lookback(choice: str, start: int | str) -> Lookback:
    """Return the look-back as served: the choice, the choices and the window's start in words.

    With no window, why (`start`, _window_start's).
    """
    return {
        "chosen": choice,
        "choices": [{"choice_key": k, "text": t, "on": k == choice} for k, t in LOOKBACKS.items()],
        "start_text": None if isinstance(start, str) else f"since {ct_label(start * 60.0)}",
        "reason": start if isinstance(start, str) else None,
    }


def confluence_payload(
    tk: str,
    expiry: str | None,
    now: datetime,
    lookback: str = DEFAULT_LOOKBACK,
    centre: float | None = None,
) -> MatrixAnswer | MatrixUnavailable:
    """Return the matrix of the priced chain, for the expiry and look-back the operator picks.

    `expiry`: the page's one expiry choice. None (All Expirations) is the front expiry still open.
    An expiry the chain does not list as open is answered with why, never another expiry's
    matrix. `lookback`: one of LOOKBACKS. `centre`: the strike the rows were last centred on; they
    stay there while the live price lies within them, as a trading ladder holds its rows and
    moves only its price, and are centred on the price again once it leaves them (`view`, sent
    back by the page).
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
    chosen = (
        front_expiry(
            published.sent_chain, now, sessions=sessions(), product=option_close_product(tk)
        )
        if expiry is None
        else expiry
    )
    if chosen is None:
        return _unavailable(tk, "no expiry on this chain is still open")
    # the matrix reads no day count: an expiry Schwab sent none for is read like any other
    if all(e["expirationDate"] != chosen for e in listed):
        reason = f"the chain lists no open contracts for {expiration_text(chosen)}"
        return {**_unavailable(tk, reason), "expirationDate": chosen}
    start = _window_start(lookback, now)
    begun = None if isinstance(start, str) else start  # the window's first minute; None: none
    stored, left_out = _matrix(tk, published, (priced_at, valued_at), chosen, now, begun)
    fetched = published.computed_ts_utc
    live_spot, _src, _ts = resolve_spot(tk, now=now.timestamp())
    sigma_root_t = _sigma_root_t(published, tk, chosen, now)
    same_day = expiration_day(chosen) == today
    markers = _confluence_markers(live, tk, now, same_day)
    levels = _screen_levels(markers, live_spot, sigma_root_t)
    strikes = stored.strikes
    lo, hi, view = _held_window(strikes, live_spot, centre)
    shown = window_rows(stored, strikes[lo : hi + 1], live.atm_iv_pct_by_expiry[chosen])
    near = near_price(strikes, live_spot, sigma_root_t, strikes[lo : hi + 1])
    pressures = pressure(stored, near)
    rows: list[ShownRow] = at_price(shown, strikes, live_spot, sigma_root_t, pressures)
    # the scores run to the next regular close: from now in a session, and from the levels'
    # own valuation once the market has closed and they stand (calc.obligations.Horizon)
    span = horizon(sessions(), valued_at, now)
    close = _by_the_close(published, listed, live_spot, span)
    candles = bar_store.bars_1m(tk, bar_store.BARS_KEPT)
    # every strike of the expiry: the headline's reads are over them all, the rows the window's
    cells = _obligations(stored, strikes, live_spot, candles, close, now)
    closing = closing_dollars(candles, sessions(), now)
    books = _option_books(published.priced_by_expiry[chosen], strikes, now.timestamp())
    funds = _funds_rebalance(tk, now)
    owed = summary(cells, live_spot, close, closing, _option_flow(published, listed, now), funds)
    resting = _at_the_price(tk, live_spot, now)
    push = net_push(close, funds)
    usual = usual_day_volume(candles, sessions(), now)
    # an expiry that settles before that close prices no move to it
    open_then = span.horizon_close is not None and expiration_day(chosen) >= et_date(
        span.horizon_close
    )
    priced_move = live.atm_iv_pct_by_expiry[chosen] if open_then else None
    moves = _moves(priced_move, live_spot, push, usual, span)
    leans = ahead(live_spot, moves)
    last = _last_call(tk, span, now, (chosen, lookback))
    flow = quote_flow(*quote_steps(tk), live_spot, now.timestamp() * 1000.0)
    short_gamma = SHORT_GAMMA[live.regime]
    here = nearest_strike(strikes, live_spot)
    tagged = _tags(
        levels,
        rows,
        _scored(cells, books, live_spot, push, moves),
        strike_grades(matrix_record_store.days(tk), (row["strikePrice"] for row in rows)),
    )
    return {
        "obligations": {
            **owed,
            **resting,
            **leans,
            **shares_due(push[0], live_spot),
            **_standing_funds(
                into_close(
                    short_gamma,
                    price_row(tk, now.timestamp())["REGULAR_MARKET_CHANGE_PERCENT"],
                    funds,
                ),
                last,
            ),
            # the regime reads the live flow alone; a last value is shown, never read
            **_standing_flow(flow, last),
            **_regime(short_gamma, None if here is None else cells[here], flow),
            "agree": _agreement(owed, resting),
            "story_text": story(cells, near, live_spot, owed["by_close"]),
        },
        "price_map": _price_map(
            map_scale(live_spot, sigma_root_t),
            live_spot,
            live,
            priced_at,
            levels,
            pressure_marks(pressures, live_spot),
        ),
        "ruler": _ruler(live_spot, moves, strikes, levels, leans),
        "expiry_said": "same-day expiry" if same_day else f"expiry {expiration_text(chosen)}",
        "to_close_text": _to_close_text(span.horizon_close, now),
        "into_from_text": None
        if span.horizon_close is None
        else ct_dated(span.horizon_close.timestamp() - INTO_CLOSE_SEC, now.timestamp()),
        "pressure_summary": pressure_summary(pressures, live_spot),
        **pressure_record(tk, same_day),
        "notes": [note for note in (view["note"], *left_out) if note is not None],
        "peaks": {**stored.peaks, **obligation_peaks(cells[k] for k in strikes[lo : hi + 1])},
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
        ),
        **tagged,
        "rows": _standing_rows(tagged["rows"], last),
        "last_values_text": None if last is None else last.said,
        "kind_of_move": _headline(
            live,
            family_votes(
                (live.regime, live.net_gex_at_spot),
                expiry_flow(stored),
                (_window_open(tk, begun), live_spot),
                atm_iv_change(stored, live.atm_strikes_by_expiry[chosen]),
            ),
            live_spot,
        ),
        "lookback": _lookback(lookback, start),
        "cards": _cards(live_spot, live, chosen, sigma_root_t),
    }
