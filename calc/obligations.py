"""What must trade at each strike if the price gets there: the Confluence matrix's obligations.

Every amount is dollars of the underlying. At a strike two things meet a move of MOVE_PCT
percent: what the dealers must trade to stay hedged (the expiry's gamma there, on the matrix's one
convention), and what the market itself traded for such a move when the price was last there
(the regular-hours one-minute bars of the newest ABSORB_SESSIONS sessions). Their sum is the
dollars it takes to get through the strike; the market's own share of it is the amplifier. By the
close the dealers must also trade what their options' deltas decay by (charm), and, of an expiry
that settles at it, the whole hedge its out-of-the-money contracts still carry. The close is the
next regular one (Horizon): today's while the session has time left, the next session's once it
has closed. Pure: every function takes its inputs and `now` (AGENTS.md rule 11).
"""

from __future__ import annotations

import math
from bisect import bisect_left
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from statistics import median
from typing import TypedDict

import numpy as np

from calc.leveraged_funds import FUNDS_AT_REST, FUNDS_OWE_NOTHING
from calc.math_exposure_core import bsm_delta_array
from calc.math_levels import profile_row
from calc.micro_structure import Candle
from calc.option_window import OptionFlow
from calc.read_model import (
    EVEN_VARIANCE,
    NOTHING_LATE,
    NOTHING_TIMED,
    STEPS,
    Paths,
    Run,
    heat,
    odds_of,
    paired_error,
    paired_errors,
    simulate,
    variance_ratios,
    variance_trust,
)
from numeric_contract import (
    change_percent_text,
    compact_text,
    count_noun_text,
    count_text,
    dollars_text,
    fixed_text,
    price_text,
    signed_dollars_text,
    signed_text,
    strike_text,
)
from option_contract import OptionContract
from time_et import Session, et_date

#: the move every per-move amount is stated for, in percent of the price
MOVE_PCT = 0.1
#: the sessions whose regular-hours bars say what the market traded at a price
ABSORB_SESSIONS = 20
#: the seconds of an hour
HOUR_SEC = 3600.0
#: the minutes before a regular close whose dollars the net by the close is said against
CLOSING_MINUTES = 30
#: at or under this amplifier the dealers trade against a move at least as much as the market
#: itself absorbs: the strike reads "Stalls"
STALLS_AT = 0.5
#: the reads of a strike, by `hold_read`: 1 the move stalls, 0 it slows, -1 it runs
HOLD_READS = {1: "Stalls", 0: "Slows", -1: "Runs"}

GAMMA_MISSING = "no priced contract gives the gamma at this price"
NOT_TRADED = (
    f"no regular session of the last {ABSORB_SESSIONS} is held with bars that traded and moved"
)
NO_PRICE = "no live price is held"
NO_BARS_TODAY = "the newest regular session holds no minute traded"
NONE_SETTLES = "no expiry of this chain settles by the next close"
NOT_LISTED_SETTLING = "the expiry that settles by the next close lists no contract at this strike"
NO_LATER_EXPIRY = "no later expiry lists a contract at this strike"
NO_CLOSE_AHEAD = "Schwab's hours for the next regular session are not held"
NO_IMPLIED_MOVE = "the expiry's at-the-money volatility gives no move to the close"
NO_SMILE = "fewer than two of the expiry's strikes carry a volatility of Schwab's"
DELTA_MISSING = "Schwab sent no delta or open interest for a contract at this strike"
CHARM_MISSING = "the charm could not be priced at this strike"
RUNS_AWAY = "the dealers add more to a move here than the market traded for one"
#: an amplifier at or past this, or with no bound, is said as "×10+"
AMPLIFIER_SAID_TO = 10.0
VANNA_MISSING = "the vanna is not known at this strike"


def session_bars(
    candles: Sequence[Candle], sessions: Mapping[str, Session], now: datetime
) -> list[Candle]:
    """Return the regular-hours bars of the newest ABSORB_SESSIONS sessions begun by `now`.

    `candles` are oldest first, as the bar store holds them; `sessions` are Schwab's /markets
    answers by ET date. A session's bars are found by its open and close, as Schwab sent them,
    and none begun after `now` is read: a call worked out again from a fuller store reads the
    bars it read when it was made.
    """
    begun = sorted(
        (s.regular_hours[0][0], s.regular_hours[-1][1])
        for s in sessions.values()
        if s.regular_hours and s.regular_hours[0][0] <= now
    )
    bars: list[Candle] = []
    for opened, closed in begun[-ABSORB_SESSIONS:]:
        lo, hi = (
            bisect_left(candles, t.timestamp(), key=lambda c: c.bar_start_ts)
            for t in (opened, min(closed, now))
        )
        bars.extend(candles[lo:hi])
    return bars


@dataclass(frozen=True)
class Absorption:
    """What the market traded per move of MOVE_PCT percent (absorption).

    `per_move`: at each strike, the market's dollars for each such move of the price (None: no
    session held traded, or none moved).
    """

    per_move: dict[float, float | None]


def _strike_of(price: float, strikes: list[float]) -> float | None:
    """Return the strike of `strikes` (ascending) nearest `price`; None when it is past them.

    Past them: beyond the lowest or the highest by more than half the gap to its neighbour.
    """
    if len(strikes) < 2:
        return None
    i = bisect_left(strikes, price)
    if i == 0:
        return strikes[0] if strikes[0] - price <= (strikes[1] - strikes[0]) / 2 else None
    if i == len(strikes):
        return strikes[-1] if price - strikes[-1] <= (strikes[-1] - strikes[-2]) / 2 else None
    return strikes[i] if strikes[i] - price < price - strikes[i - 1] else strikes[i - 1]


def absorption(bars: Iterable[Candle], strikes: Iterable[float], size: float = 1.0) -> Absorption:
    """Return what the market traded per move of MOVE_PCT percent, the same at every strike.

    The sessions' dollars over the moves they made: each regular session's dollars, its bars'
    VOLUME at their CLOSE_PRICE (est.: Schwab sends no price for each share), each unit of it
    `size` dollars a point (a share 1, a future's contract its multiplier), against its own
    range, its high less its low in MOVE_PCT percents of its last close; the day's move as the
    square-root law measures it (docs/SOURCES.md zarinelli-2015, section 3). Never the bars' own
    ranges: a minute's range mostly comes back within the session, so their sum is 10 to 30 times
    the session's and reads a tenth to a twentieth of what moves the price (SPY, 2026-12-07 to
    12-14: $74M to $106M per 0.1% on minutes, $617M to $2.0B on sessions). A bar Schwab sent no
    volume for is read by neither; a session is the bars of one ET date (session_bars). None
    when the bars traded nothing: Schwab sends an index's bars with VOLUME 0, for an index does
    not trade, and how much its market absorbs is then not known, never $0.
    """
    days: dict[date, list[Candle]] = {}
    # an ET date begins on an hour of the clock, so every bar of one hour is of one date: the
    # date is read once an hour of bars, not once a bar (7,800 a build of the matrix before)
    hours: dict[float, date] = {}
    dollars = moves = 0.0
    for bar in bars:
        if bar.VOLUME is not None and bar.CLOSE_PRICE > 0:
            hour = bar.bar_start_ts // HOUR_SEC
            if hour not in hours:
                hours[hour] = et_date(bar.bar_start_ts)
            days.setdefault(hours[hour], []).append(bar)
            dollars += bar.VOLUME * bar.CLOSE_PRICE
    for held in days.values():
        high, low = max(b.HIGH_PRICE for b in held), min(b.LOW_PRICE for b in held)
        moves += 100.0 * (high - low) / held[-1].CLOSE_PRICE / MOVE_PCT
    per = size * dollars / moves if moves > 0 and dollars > 0 else None
    return Absorption(dict.fromkeys(sorted(strikes), per))


def expiry_unwind(
    contracts: Iterable[OptionContract], spot: float, changes: Mapping[str, float]
) -> dict[float, float | None]:
    """Return, by strike, the dollars the dealers must trade by the settlement of these contracts.

    The dealers hold each contract's open interest and what the day's trades added to it
    (`changes`, calc.dealer_position.position_changes). For an expiry that settles at the close,
    the price standing still: a contract's delta ends at 0 out of the money and at 1 (a call) or
    -1 (a put) in it, so the dealers' hedge moves by the difference from Schwab's DELTA now, on
    the matrix's convention (long calls, short puts).
    Positive: they buy. None at a strike where a contract's DELTA, open interest or multiplier
    was not sent.
    """
    listed = list(contracts)
    # each listed strike begins with nothing to trade; its contracts add to it
    out: dict[float, float | None] = {
        c.strikePrice: 0.0 for c in listed if c.strikePrice is not None and c.putCall is not None
    }
    for c in listed:
        if c.strikePrice is None or c.putCall is None:
            continue
        held, one = out[c.strikePrice], contract_unwind(c, spot, changes)
        out[c.strikePrice] = None if held is None or one is None else held + one[0]
    return out


def contract_unwind(
    c: OptionContract, spot: float, changes: Mapping[str, float]
) -> tuple[float, float] | None:
    """Return (the dollars the dealers trade by this contract's settlement, the delta it ends at).

    expiry_unwind's terms of one contract: positive, they buy. None where its strike, side,
    DELTA, open interest or multiplier was not sent.
    """
    if c.strikePrice is None or c.putCall is None:
        return None
    if c.DELTA is None or c.openInterest is None or c.multiplier is None:
        return None
    call = c.putCall == "CALL"
    in_the_money = spot > c.strikePrice if call else spot < c.strikePrice
    ends_at = (1.0 if call else -1.0) if in_the_money else 0.0
    side = 1.0 if call else -1.0
    # a contract no trade of the day moved is in no change: its open interest stands
    open_now = c.openInterest
    if c.symbol is not None and c.symbol in changes:
        open_now += changes[c.symbol]
    return -side * open_now * c.multiplier * (ends_at - c.DELTA) * spot, ends_at


#: the times of a Horizon the unwind's schedule is said at, each a share of it: closer
#: together toward the close, where a contract's delta runs to its end (est., ours; the
#: model's odds on these 13 and on 97 even ones are the same to a hundredth of a point,
#: at a sixth of the time, measured on SPY's captured same-day chain)
SCHEDULE_TIMES = tuple(1.0 - (1.0 - i / 12.0) ** 2 for i in range(13))
#: a delta this near where it ends is at its end: the way left is the float's own rounding,
#: and a share of it is no measure (est., ours: a billionth of a delta)
AT_ITS_END = 1e-9
#: the formula's inputs of a contract it cannot price: no delta, so it trades evenly
NOT_PRICED = (math.nan,) * 5


def unwind_by_time(
    books: Sequence[Iterable[OptionContract]],
    spot: float | None,
    changes: Mapping[str, float],
    days: float | None,
) -> tuple[Sequence[float], Sequence[float]]:
    """Return (times of the Horizon, the dollars of the settling expiries' unwind traded by each).

    `books`, `spot`, `changes`: unwind_settling's; `days`: the Horizon's calendar days. The
    price standing still, a contract's delta runs from where it is to where it ends as its time
    runs out, and the dealers trade its unwind (contract_unwind) as it runs: by a time, the
    share of its dollars that the Black-Scholes-Merton delta
    (calc.math_exposure_core.bsm_delta_array, on Schwab's VOLATILITY, interestRate and
    dividendYield as sent) has run of its own way to that end, the time left the Horizon's
    (expiry_unwind: an expiry that settles at the close), and all of them at the close.
    A contract no such delta prices, or one already at its end, trades evenly over the time,
    as every contract was taken to before. Est., ours: the hedge is taken as kept at each
    instant, as the delta hedges' time decay is rebalanced (docs/SOURCES.md
    golez-jackwerth-2012). A contract whose dollars are not known adds
    nothing. With no price, no close ahead or nothing that settles, nothing is traded.
    """
    if spot is None or days is None:
        return NOTHING_TIMED
    rows: list[tuple[float, ...]] = []
    for c in (c for book in books for c in book):
        one = contract_unwind(c, spot, changes)
        if one is None:
            continue
        # the formula's inputs as every profile takes them; a contract it cannot price has none
        priced = profile_row(c, days / 365.0, 1.0)
        rows.append(
            (*one, *((priced[0], *priced[4:]) if isinstance(priced, tuple) else NOT_PRICED))
        )
    if not rows:
        return NOTHING_TIMED
    times = np.array(SCHEDULE_TIMES[:-1])
    dollars, ends_at, *priced_by = np.array(rows, float).T
    shape = (len(rows), len(times))
    left = np.broadcast_to((1.0 - times) * days / 365.0, shape)
    each = [np.broadcast_to(v[:, None], shape) for v in priced_by]
    delta = bsm_delta_array(spot, each[0], left, *each[1:])
    way = ends_at - delta[:, 0]
    with np.errstate(all="ignore"):
        ran = (delta - delta[:, :1]) / np.where(np.abs(way) > AT_ITS_END, way, np.nan)[:, None]
    traded = dollars @ np.where(np.isfinite(ran), ran, times)
    return SCHEDULE_TIMES, (*traded.tolist(), float(dollars.sum()))


def side_text(dollars: float | None) -> str | None:
    """Return dollars that must trade as the screen shows them: "Buy $35.00M", "Sell $1.20B"."""
    if dollars is None:
        return None
    if dollars == 0:
        return dollars_text(0.0)
    return f"{'Buy' if dollars > 0 else 'Sell'} {dollars_text(abs(dollars))}"


class StrikeRead(TypedDict):
    """What the headline, the story and the model read of a strike (strike_read): numbers alone.

    Read at every strike of the expiry at each frame; a strike's words are built only for the
    rows the page shows (obligation_cells).
    """

    to_get_through: float | None
    hold_read: int | None
    amplifier: float | None
    vanna_trade: float | None


class ObligationCells(StrikeRead):
    """One strike's obligation cells: each its number, its words, and why it is "-"."""

    to_get_through_text: str | None
    to_get_through_reason: str | None
    hold_read_text: str | None
    #: which side of the live price the strike is: 1 at it or above, -1 below; None, no price
    price_side: int | None
    dealer_hedge: float | None
    dealer_hedge_text: str | None
    dealer_hedge_reason: str | None
    traded_per_move: float | None
    traded_per_move_text: str | None
    traded_per_move_reason: str | None
    amplifier_text: str | None
    amplifier_reason: str | None
    #: which way the dealers turn a move here: "pos" they dampen it, "neg" they add to it, ""
    #: neither (an amplifier of exactly 1); None when not known
    amplifier_tone: str | None
    #: the dollars the dealers trade against a move of MOVE_PCT through the strike: the share
    #: of the dollars to get through that is theirs; under 0, they trade with the move
    dealer_against: float | None
    dealer_against_text: str | None
    decay_to_close: float | None
    decay_to_close_text: str | None
    decay_to_close_reason: str | None
    expiry_unwind: float | None
    expiry_unwind_text: str | None
    expiry_unwind_reason: str | None
    vanna_trade_text: str | None
    vanna_trade_reason: str | None
    #: 1 less the amplifier, what the gamma effect's cell is shaded by: above 0 the dealers
    #: dampen a move here, under 0 they add to one; None when the amplifier is not known
    amplifier_lean: float | None
    #: what the dealers must trade at this strike by the close (_due): its delta decay and
    #: its expiry unwind, the known ones summed; positive, they buy
    due_by_close: float | None
    due_by_close_text: str | None
    #: its parts in words, one not known said so; when neither is known, why
    due_by_close_hover: str


@dataclass(frozen=True)
class ByTheClose:
    """What decides a row's by-the-close cells (obligation_cells).

    Over every open expiry of the chain, whichever one the rows show: the close does not wait
    for one expiry. The close is the levels' Horizon's: today's while the session has time
    left, the next session's once it has closed. `decay`: by strike, the dealers' trade against
    the delta decay of the expiries that settle after that close (delta_decay); `decay_reason`:
    why it has no strike at all, else None; `unwind`: by strike, the unwind of the expiries that
    settle on its day (unwind_settling), and `unwind_reason` why it has no strike at all, else
    None. With no close ahead neither has a strike, and each reason is NO_CLOSE_AHEAD.
    `unwind_by_time`: when that unwind trades, the price standing still (unwind_by_time).
    """

    decay: Mapping[float, float | None]
    decay_reason: str | None
    unwind: Mapping[float, float | None]
    unwind_reason: str | None
    unwind_by_time: tuple[Sequence[float], Sequence[float]] = NOTHING_TIMED


def next_close(sessions: Mapping[str, Session], at: datetime) -> datetime | None:
    """Return the first regular close after `at`, as Schwab's /markets sent the sessions.

    The close of `at`'s own ET date while that session has time left; once it has closed, or on
    a date Schwab says has no regular session, the next date's that has one. Each date from
    `at`'s to the close's is read from Schwab's own answer: None when one of them is not held,
    never a date taken for closed.
    """
    day = et_date(at)
    while (held := sessions.get(day.isoformat())) is not None:
        if held.regular_hours and held.regular_hours[-1][1] > at:
            return held.regular_hours[-1][1]
        day += timedelta(days=1)
    return None


@dataclass(frozen=True)
class Horizon:
    """The time the scores ahead run over: from an instant to the next regular close.

    In a regular session the instant is now: the price moves, and the time left is the clock's.
    Outside one the price and the levels stand, and so does what they say of the next
    session's close: the instant is the levels' own valuation, or the regular close since
    passed when they were valued before it (an equity option stops with its stock's session,
    its last values seconds older than the close they stand from). `horizon_close`: the first
    regular close after now (next_close), and `horizon_days` the calendar days to it from that
    instant; both None while Schwab's hours to it are not held (NO_CLOSE_AHEAD).
    `near_seconds`: the near window's length: NEAR_MINUTES while as many are left to the
    close, and inside the last of them the exact time left, so a call is made through the
    close (guidelines v1.1, operator 2026-12-26); `near_share`: its share of those days;
    both None, with `near_reason`, outside a regular session and with no close (NEAR_CLOSED).
    """

    horizon_close: datetime | None
    horizon_days: float | None
    near_share: float | None
    near_reason: str | None = None
    near_seconds: float | None = None


def horizon(sessions: Mapping[str, Session], valued_at: datetime, now: datetime) -> Horizon:
    """Return the Horizon of levels valued at `valued_at`, read at `now`."""
    today = sessions.get(et_date(now).isoformat())
    if today is None:  # Schwab's hours for today are not held: no close ahead is known
        return Horizon(None, None, None, NEAR_CLOSED)
    hours = today.regular_hours
    trading = bool(hours) and hours[0][0] <= now < hours[-1][1]
    start = now if trading else valued_at
    while (shut := next_close(sessions, start)) is not None and shut <= now:
        start = shut  # valued before a close since passed: the levels stand from that close
    if shut is None:
        return Horizon(None, None, None, NEAR_CLOSED)
    days = (shut - start).total_seconds() / 86_400.0
    if not trading:
        return Horizon(shut, days, None, NEAR_CLOSED)
    near = min(NEAR_MINUTES * 60.0, days * 86_400.0)
    return Horizon(shut, days, near / (days * 86_400.0), None, near)


def delta_decay(
    charms: Iterable[Mapping[float, float | None]], spot: float | None, days_left: float
) -> tuple[dict[float, float | None], str | None]:
    """Return (by strike, the dealers' trade against delta decay to the next close; why none).

    `charms`: the net charm by strike of each expiry that settles after that close (delta-shares
    a day, calls less puts, on the matrix's convention). A strike's trade is its charm, summed
    over the expiries that list it, over `days_left` (a Horizon's days) at the price `spot`:
    positive, they buy. None at a strike where any of them could not be priced, never a part
    sum. With no live price there is no strike, and the reason says so.
    """
    if spot is None:
        return {}, NO_PRICE
    held: dict[float, list[float | None]] = {}
    for charm in charms:
        for strike, value in charm.items():
            held.setdefault(strike, []).append(value)
    out: dict[float, float | None] = {}
    for strike, parts in held.items():
        known = [v for v in parts if v is not None]
        out[strike] = -sum(known) * days_left * spot if len(known) == len(parts) else None
    return out, None


def unwind_settling(
    books: Sequence[Iterable[OptionContract]], spot: float | None, changes: Mapping[str, float]
) -> tuple[dict[float, float | None], str | None]:
    """Return (by strike, the unwind of every expiry that settles by the next close; why none).

    `books`: the contracts of each expiry that settles on that close's day; `changes`: what the
    day's trades added to the dealers' side of each (expiry_unwind). A strike is the sum
    of its expiries' expiry_unwind at the price `spot`; None where any of them is not known,
    never a part sum. With no such expiry or no live price there is no strike, and the reason
    says which.
    """
    if not books or spot is None:
        return {}, NO_PRICE if books else NONE_SETTLES
    maps = [expiry_unwind(book, spot, changes) for book in books]
    strikes = sorted({k for one in maps for k in one})
    out: dict[float, float | None] = {}
    for k in strikes:
        parts = [one[k] for one in maps if k in one]
        known = [v for v in parts if v is not None]
        out[k] = sum(known) if len(known) == len(parts) else None
    return out, None


def days_to_close(sessions: Mapping[str, Session], now: datetime) -> float | None:
    """Return the calendar days from `now` to the close of its ET date's regular session.

    As Schwab's /markets sent the session. None when that date has no regular session, its
    answer is not held, or the session has closed.
    """
    today = sessions.get(et_date(now).isoformat())
    if today is None or not today.regular_hours:
        return None
    left = (today.regular_hours[-1][1] - now).total_seconds()
    return left / 86_400.0 if left > 0 else None


#: the cells a column of bars or shades is scaled by, each against the largest shown
SCALED = (
    "to_get_through",
    "dealer_hedge",
    "traded_per_move",
    "decay_to_close",
    "expiry_unwind",
    "due_by_close",
    "amplifier_lean",
)
#: the scales that are fixed: a score is of 100; an amplifier shades by its distance from 1
FIXED_PEAKS = {
    "hold_score": 100.0,
    "hold_read": 1.0,
    "touch_close": 100.0,
    "hold_if_touched": 100.0,
}


def peaks(cells: Iterable[ObligationCells]) -> dict[str, float | None]:
    """Return each scaled column's scale: the largest size among the rows shown, None with none."""
    shown = list(cells)
    out: dict[str, float | None] = dict(FIXED_PEAKS)
    for key in SCALED:
        sizes = [abs(v) for row in shown if (v := row[key]) is not None]
        out[key] = max(sizes) if sizes else None
    return out


def _hold(traded: float | None, gamma_here: float | None) -> tuple[float | None, float | None]:
    """Return (dollars to get through a strike, the amplifier there); each None when not known.

    The dealers trade `gamma_here` x MOVE_PCT against a move (with it when negative), beside
    what the market trades for one (`traded`). The amplifier is the market's share of the two:
    under 1 the dealers dampen the move, over 1 they add to it; None when they add at least all
    the market absorbs: the dollars to get through are then 0 or under it, by what they add
    past it, the number as it is.
    """
    if traded is None or gamma_here is None:
        return None, None
    through = traded + gamma_here * MOVE_PCT
    return through, (traded / through if through > 0 else None)


def _through_said(through: float | None) -> str | None:
    """Return the dollars to get through a strike in words; past 0, what the dealers add."""
    if through is None or through > 0:
        return dollars_text(through)
    return f"Dealers add {dollars_text(-through)}"


def _read(through: float | None, amplifier: float | None) -> int | None:
    """Return a strike's read (HOLD_READS' key); None when the dollars to get through are not."""
    if through is None:
        return None
    if amplifier is None or amplifier > 1:
        return -1
    return 1 if amplifier <= STALLS_AT else 0


#: why a Hold score is "-"
CARRY_UNKNOWN = "the dollars to get through a strike between the price and this one are not known"


def carry(through: Mapping[float, float | None], spot: float | None) -> dict[float, float | None]:
    """Return, by strike, the dollars it takes to carry the price from `spot` through it (est.).

    `through`: each strike's dollars to move the price MOVE_PCT through it (obligation_cells'
    to_get_through: what the market traded for such a move there, with the dealers' trade
    against it or with it). The price pays each strike on the way for the stretch that ends at
    it, so the dollars to a strike are the sum, from the price out, of each strike's dollars
    per MOVE_PCT times its stretch in MOVE_PCTs: a price moves by the net dollars pushed at it
    over the depth that meets them (docs/SOURCES.md cont-kukanov-stoikov-2014). A strike where
    the dealers add more than the market absorbs takes dollars off the sum, as it is. None past
    a strike whose dollars are not known, and with no live price.
    """
    out: dict[float, float | None] = dict.fromkeys(through)
    if spot is None:
        return out
    held = sorted(through)
    for side in ([k for k in held if k >= spot], [k for k in reversed(held) if k < spot]):
        total: float | None = 0.0
        at = spot
        for k in side:
            step = through[k]
            stretch = abs(k - at) / spot * 100.0 / MOVE_PCT
            total = None if total is None or step is None else total + step * stretch
            out[k] = total
            at = k
    return out


#: the square-root law's constant against a day's standard deviation (est.), 0.24: the fit on
#: US stocks is 0.15 against a day's range over its open (docs/SOURCES.md zarinelli-2015), and
#: a driftless price's range over a day is on average sqrt(8 / pi) of its standard deviation
#: (its high and its low are each the size of its end, docs/SOURCES.md reflection-principle)
IMPACT_CONSTANT = 0.15 * math.sqrt(8.0 / math.pi)
#: the minutes of the near score: the odds of a touch within them
NEAR_MINUTES = 15
#: the points of edge over the plain odds the page writes bright (the agreed page's own rule,
#: operator, message 282)
EDGE_MARKED = 7.0
#: how far past a touched strike the price must go, in moves left to the close (one standard
#: deviation in dollars, `move_left`), for the strike to have broken: a quarter (Ed, 2026-12-14).
#: Ours, no industry standard: one distance for every strike and ticker, never the strike
#: spacing the chain lists; the report card grades the odds said against it
HOLD_MOVES = 0.25

DRIFT_UNKNOWN = "the stock's usual day volume or its expected move for the day is not known"
AMPLIFIER_AT_PRICE = "the amplifier at the price is ×10 or more, or has no bound"
#: why the dealers are no family of a run whose drift is known (Read.dealers_out_reason)
AMPLIFIER_UNKNOWN = "the amplifier at the price is not known"
#: a run without the dealers, in the words the Direction card shows after "forecast without"
DEALERS_OUT = "the dealers' positions"
AMPLIFIER_HERE = "the amplifier at this strike is not known"
NEAR_CLOSED = f"the regular session is closed: there is no next {NEAR_MINUTES} minutes"
NO_TOUCH = "the odds of the price touching this strike are 0"


def usual_day_volume(
    candles: Sequence[Candle], sessions: Mapping[str, Session], now: datetime
) -> float | None:
    """Return the mean shares of a regular session, over the newest ABSORB_SESSIONS closed ones.

    `candles` are oldest first; a session's bars are found by its open and close as Schwab's
    /markets sent them, and one whose bars carry no volume is not counted. None with none.
    """
    closed = sorted(
        (s.regular_hours[0][0], s.regular_hours[-1][1])
        for s in sessions.values()
        if s.regular_hours and s.regular_hours[-1][1] <= now
    )
    days: list[float] = []
    for opened, shut in closed[-ABSORB_SESSIONS:]:
        lo, hi = (
            bisect_left(candles, t.timestamp(), key=lambda c: c.bar_start_ts)
            for t in (opened, shut)
        )
        volumes = [c.VOLUME for c in candles[lo:hi] if c.VOLUME is not None]
        if volumes:
            days.append(float(sum(volumes)))
    return sum(days) / len(days) if days else None


def session_prices(
    candles: Sequence[Candle], sessions: Mapping[str, Session], now: datetime
) -> tuple[list[float], datetime] | None:
    """Return the newest regular session's price at each minute's end by `now`, and its close.

    Schwab's bar closes, before them the first bar's open; of the session so far while it is
    open, of the whole of it after. `candles` are oldest first; the sessions are Schwab's
    /markets answers. None while that session holds no bar.
    """
    begun = max(
        (
            (s.regular_hours[0][0], s.regular_hours[-1][1])
            for s in sessions.values()
            if s.regular_hours and s.regular_hours[0][0] <= now
        ),
        default=None,
    )
    if begun is None:
        return None
    lo, hi = (
        bisect_left(candles, t.timestamp(), key=lambda c: c.bar_start_ts)
        for t in (begun[0], min(begun[1], now))
    )
    bars = candles[lo:hi]
    if not bars:
        return None
    return [bars[0].OPEN_PRICE, *(c.CLOSE_PRICE for c in bars)], begun[1]


def realized_volatility(
    candles: Sequence[Candle], sessions: Mapping[str, Session], now: datetime
) -> tuple[float, datetime] | None:
    """Return the realized volatility of the newest regular session begun by `now`, and its close.

    The square root of the realized variance, the sum of the squared one-minute log returns
    (docs/SOURCES.md zhang-intraday-realized-volatility, equations 3 and 4, of mid-prices
    there; of Schwab's bar closes here, session_prices), a share of the price: of the session
    so far while it is open, of the whole of it after, which stands until the next one opens
    (docs/shared-rules.md, Standard of care 5). None while that session holds no bar.
    """
    held = session_prices(candles, sessions, now)
    if held is None:
        return None
    prices, shut = held
    variance = sum(math.log(b / a) ** 2 for a, b in zip(prices, prices[1:], strict=False))
    return math.sqrt(variance), shut


class RealizedMove(TypedDict):
    """How far the stock has moved over the regular session so far."""

    #: the realized volatility of the regular session so far, in dollars a share
    realized_move: float | None
    realized_move_text: str | None
    realized_reason: str | None


def realized_move(
    spot: float | None, realized: float | None, stands: str | None = None
) -> RealizedMove:
    """Return the session's realized move in dollars a share (RealizedMove).

    `realized`: realized_volatility's share of the price; `stands`: once its session has
    closed, the words that mark it not live. None, with why, while the price or the
    session's bars are not known.
    """
    moved = spot * realized if spot is not None and realized is not None else None
    return {
        "realized_move": moved,
        "realized_move_text": fixed_text(moved, 2),
        "realized_reason": stands
        if moved is not None
        else NO_PRICE
        if spot is None
        else NO_BARS_TODAY,
    }


#: the minutes of a bin of the usual session's variance (est., ours): of 1, 5, 15 and 30, the
#: width whose level of the day stood nearest 1 on the 15 and 16 sessions after the 20 it was
#: read from, of SPY, QQQ and IWM (measured 2026-12-29: 1.00 to 1.10 from the session's 15th
#: minute to its 375th; with every minute counted the same, 1.10 to 1.80)
VARIANCE_BIN_MINUTES = 15
#: said of a clock with no usual session to read: every minute makes the same variance
EVEN_SAID = (
    "every minute of the time to the close counted the same: no regular session is open, or "
    "no earlier one as long as today's is held"
)


def usual_variance_shares(
    candles: Sequence[Candle], sessions: Mapping[str, Session], now: datetime
) -> tuple[list[float], int] | None:
    """Return what each minute of a regular session usually makes of its variance (est.).

    (A share of the session's variance for each of its minutes, summing to 1; the sessions
    read.) Of the regular session of `now`'s ET date, from the newest ABSORB_SESSIONS closed
    ones as long as it, a short session from short ones: each session's squared one-minute
    log returns of Schwab's bar closes (the first bar's close over its open), summed by bins
    of VARIANCE_BIN_MINUTES and taken over the session's sum, so every session counts the
    same; the mean over the sessions, a bin's share spread evenly over its minutes
    (docs/SOURCES.md zhang-intraday-realized-volatility: the average of the same time of
    day over the last sessions). `candles` are oldest first. None when that date has no
    regular session, or no closed one as long holds a bar that moved.
    """
    today = sessions.get(et_date(now).isoformat())
    if today is None or not today.regular_hours:
        return None
    length = _session_minutes(today)
    closed = sorted(
        (s.regular_hours[0][0], s.regular_hours[-1][1])
        for s in sessions.values()
        if s.regular_hours and s.regular_hours[-1][1] <= now and _session_minutes(s) == length
    )
    usual = [0.0] * math.ceil(length / VARIANCE_BIN_MINUTES)
    read_from = 0
    for began, ended in ((o.timestamp(), s.timestamp()) for o, s in closed[-ABSORB_SESSIONS:]):
        lo, hi = (bisect_left(candles, t, key=lambda c: c.bar_start_ts) for t in (began, ended))
        made = [0.0] * len(usual)
        for before, bar in zip([None, *candles[lo:hi]], candles[lo:hi], strict=False):
            start = bar.OPEN_PRICE if before is None else before.CLOSE_PRICE
            minute = int((bar.bar_start_ts - began) // 60)
            made[minute // VARIANCE_BIN_MINUTES] += math.log(bar.CLOSE_PRICE / start) ** 2
        whole = sum(made)
        if whole:
            read_from += 1
            usual = [u + m / whole for u, m in zip(usual, made, strict=True)]
    if not read_from:
        return None
    widths = [
        min(VARIANCE_BIN_MINUTES, length - VARIANCE_BIN_MINUTES * b) for b in range(len(usual))
    ]
    return [
        usual[m // VARIANCE_BIN_MINUTES] / read_from / widths[m // VARIANCE_BIN_MINUTES]
        for m in range(length)
    ], read_from


def _session_minutes(session: Session) -> int:
    """Return the length of `session`'s regular hours in minutes, its open to its close."""
    opened, shut = session.regular_hours[0][0], session.regular_hours[-1][1]
    return round((shut - opened).total_seconds() / 60.0)


@dataclass(frozen=True)
class VarianceClock:
    """When a Horizon's variance is made (est.): what each time of day makes of it.

    `minute_shares`: of each minute of the open session so far, oldest first, what a minute of
    its time of day makes of the Horizon's variance, a share of it: the model's variance for a
    minute already traded (calc.read_model.variance_ratios); `variance_by_time`: (times of
    the Horizon, a share of it each; the share of its variance made by each), what a path's
    steps carry (calc.read_model.simulate); `usual_said`: what the clock is read from, in
    words.
    """

    minute_shares: Sequence[float]
    variance_by_time: tuple[Sequence[float], Sequence[float]]
    usual_said: str


#: the clock of a Horizon no session is open in: no minute traded, every minute the same
NO_SESSION_CLOCK = VarianceClock((), EVEN_VARIANCE, EVEN_SAID)


def variance_clock(
    usual: tuple[Sequence[float], int] | None, horizon_minutes: float | None, prices_held: int
) -> VarianceClock:
    """Return the VarianceClock of a Horizon `horizon_minutes` long that ends at a session's close.

    `usual`: what each minute of that session usually makes of its variance, and the sessions
    read (usual_variance_shares); `prices_held`: the open session's prices by the minute
    (Moves.session_prices), one more than its minutes. The Horizon begins the session's
    length less `horizon_minutes` into it: its variance is the usual of the minutes left,
    the minute it begins in counted for the part of it left, and each minute, traded or
    ahead, makes its usual share over that. With no usual (None), a Horizon that reaches
    back past the session's open (none is open), or minutes left that usually make nothing,
    every minute makes the same (EVEN_SAID); with no Horizon, NO_SESSION_CLOCK. The session's
    bars are taken as its minutes in order (Schwab sent 390 a session for SPY, QQQ and IWM on
    105 of 107 sessions recorded to 2026-12-28).
    """
    if horizon_minutes is None:
        return NO_SESSION_CLOCK
    held = max(0, prices_held - 1)
    even = VarianceClock([1.0 / horizon_minutes] * held, EVEN_VARIANCE, EVEN_SAID)
    shares, read_from = usual or ((), 0)
    begun = len(shares) - horizon_minutes
    if begun < 0:
        return even
    first = min(int(begun), len(shares) - 1)
    ahead_of = [shares[first] * (first + 1 - begun), *shares[first + 1 :]]
    left = sum(ahead_of)
    if left <= 0:
        return even
    times = [0.0, *((m - begun) / horizon_minutes for m in range(first + 1, len(shares) + 1))]
    made = [0.0, *(float(v) for v in np.cumsum(ahead_of) / left)]
    return VarianceClock(
        [shares[min(m, len(shares) - 1)] / left for m in range(held)],
        (times, made),
        "each minute at its time of day's usual share of a session's variance, read from the "
        f"newest {count_noun_text(read_from, 'session', 'sessions')} of today's length",
    )


def session_days(sessions: Mapping[str, Session], now: datetime) -> float | None:
    """Return the length of `now`'s ET date's regular session in calendar days; None with none."""
    today = sessions.get(et_date(now).isoformat())
    if today is None or not today.regular_hours:
        return None
    opened, shut = today.regular_hours[0][0], today.regular_hours[-1][1]
    return (shut - opened).total_seconds() / 86_400.0


def drift_to_close(
    push: float | None, spot: float | None, day_sigma: float | None, day_volume: float | None
) -> float | None:
    """Return what the net hedging flow moves the price by the close, a share of it (est.).

    `push`: the dollars that must still trade by the close, positive a buy (net_push);
    `day_sigma`: the stock's expected move over a whole session, a share of the price;
    `day_volume`: the shares of a usual session. A large order moves the price by
    IMPACT_CONSTANT x the day's move x the square root of its share of the day's volume, on
    the order's side: the square-root law (docs/SOURCES.md zarinelli-2015). None when any is
    not known.
    """
    if push is None or spot is None or not day_sigma or not day_volume:
        return None
    shares = abs(push) / spot
    return math.copysign(IMPACT_CONSTANT * day_sigma * math.sqrt(shares / day_volume), push)


def drift_parts(
    parts: tuple[float, float],
    spot: float | None,
    day_sigma: float | None,
    day_volume: float | None,
    offset: float = 0.0,
    ahead: float = 1.0,
) -> tuple[float, float] | None:
    """Return (the drift of the net by the close, the part of it the funds' trade makes) (est.).

    `parts`: the dollars the dealers' hedging and the leveraged funds must trade by the
    close, each positive a buy (push_parts). Every dollar moves the price as much, at the
    rate the square-root law gives everything that must trade taken as one order
    (drift_to_close of the two amounts' sizes together, over those dollars), so a part moves
    the price when it trades and in its share of the dollars. With the two on one side the
    drift is the law of their net exactly; with the two against each other it is less than
    the law of the net, for the market trades both and keeps the difference. Ours: the law
    is fitted on single orders (docs/SOURCES.md zarinelli-2015) and says nothing of two.
    `offset`: the dollars of the dealers' hedging that trade against each other at times
    of their own and so are in no net (hedging_offset): they trade all the same, and are
    in the order's size. Without them a decay and an unwind that nearly cancel would be
    priced at the rate of the little that is left, a rate with no bound.
    `ahead`: the share of the funds' trade still to make (funds_ahead): the rest of it is
    made, so it is in the order's size and its rate and in no drift still to come.
    None when the law's inputs are not known; nothing to trade moves nothing.
    """
    hedging, funds = parts
    gross = abs(hedging) + abs(funds) + offset
    whole = drift_to_close(gross, spot, day_sigma, day_volume)
    if whole is None:
        return None
    if not gross:
        return 0.0, 0.0
    to_come = funds * ahead
    return whole * (hedging + to_come) / gross, whole * to_come / gross


def funds_ahead(minutes: float) -> float:
    """Return the share of the leveraged funds' trade still to make, `minutes` before the close.

    In the model the trade is made evenly over the session's last CLOSING_MINUTES (_late):
    all of it is ahead before them, and inside them the share of them still to run. The
    rest the model has made already, minute by minute, so it is in the price and no drift
    still to come (guidelines v1.1: a move already reflected in spot cannot also enter as
    future drift). Ours, named and not measured: how much has in fact traded is not known.
    """
    return min(1.0, minutes / CLOSING_MINUTES)


def funds_still_due(
    funds: tuple[float | None, str | None], minutes: float | None
) -> tuple[float | None, str | None]:
    """Return what is still to make of the funds' trade `minutes` before the close (est.).

    `funds`: the whole trade in dollars, or why none (calc.leveraged_funds.rebalance): the share
    of it still to make is funds_ahead's; with no close ahead held (`minutes` None) it stands.
    The dollars the page says must trade by the close are these: the obligation outstanding. The
    drift takes the whole trade, for what is made is in the order's size (drift_parts).
    """
    due, why = funds
    return funds if due is None or minutes is None else (due * funds_ahead(minutes), why)


#: how the dealers' positions are trusted while no trade of the day's moves them: said whole
DEALERS_WHOLE = (
    "dealer positions, not measured: that dealers hold the other side of each contract is an "
    "assumption taken whole"
)


#: how the leveraged funds' trade is trusted while nothing weighs it: said whole
FUNDS_WHOLE = (
    "not measured: their trade worked out from Schwab's fields as sent for the funds "
    "listed here, or $0 while they are at rest (no regular trade yet today, or the "
    "session over), taken whole; a fund not in the list is not counted."
)


@dataclass(frozen=True)
class Moves:
    """What the price can do over a Horizon: the Read's inputs, each a share of the price.

    `sigma_to_close`: one standard deviation over the Horizon's days, with no dealers (the
    at-the-money implied volatility), or none with `sigma_reason`: NO_CLOSE_AHEAD, or
    NO_IMPLIED_MOVE while a close is ahead; `drift`: the net hedging flow's push by that close
    (drift_to_close), or None with `drift_reason`; `near_share`: the Horizon's; `smile`: the
    strikes that have a local volatility, ascending, and at each the standard deviation the
    log price would have over the Horizon there (calc.read_model.local_volatility of Schwab's
    VOLATILITY at every strike, times the root of the years left), fewer than two with
    `smile_reason`; `session_prices`: the price at each minute's end of the regular session open
    now (session_prices), empty with none open, `horizon_minutes`: the Horizon's length
    in minutes, and `usual_variance_shares`: what each minute of a session as long usually
    makes of its variance (usual_variance_shares): what the variance's Bayes level is read
    from (read, _clock).
    """

    sigma_to_close: float | None
    drift: float | None
    drift_reason: str | None
    near_share: float | None
    sigma_reason: str | None
    smile: tuple[Sequence[float], Sequence[float]]
    smile_reason: str | None
    session_prices: Sequence[float]
    horizon_minutes: float | None
    #: why there is no near window (Horizon.near_reason); None with one
    near_reason: str | None
    #: the order flow's push over the near window, a share of the price
    #: (calc.quote_flow.flow_push): the model's own, made in the near window's steps. None
    #: while none is known: the model then runs without one, and the order flow is no family
    #: of the run (Read.without_paths)
    near_drift: float | None = None
    #: the drift again of each part of what must trade by the close alone (push_parts): the
    #: dealers' hedging, and the leveraged funds' trade, 0 where a part owes nothing; None
    #: while that drift is not known. What the model is run again with, a family removed
    #: (Read.without_paths)
    drift_hedging: float | None = None
    drift_funds: float | None = None
    #: the part of `drift` the leveraged funds' trade makes (drift_parts), made in the
    #: session's last CLOSING_MINUTES (_late), what is still to make of it inside them
    #: (funds_ahead); None while the drift's parts are not known
    drift_late: float | None = None
    #: why the leveraged funds are no family of this run (funds_out); None when they are
    funds_out_reason: str | None = None
    #: the strike trades by the close that could not be priced, of all, in words
    #: (strikes_out_said): the dealers' hedging the drift reads is then the priced strikes'
    #: alone, and the run says so; None with every one priced
    strikes_out_said: str | None = None
    #: when the settling expiries' unwind trades: (times of the Horizon, the share of the
    #: dealers' hedging dollars it has traded by each) (unwind_share_by_time); the rest of
    #: the hedging is spread evenly over the time
    unwind_share_by_time: tuple[Sequence[float], Sequence[float]] = NOTHING_TIMED
    #: what each minute of a session as long as today's usually makes of its variance, and
    #: the sessions read (usual_variance_shares); with none read, every minute the same
    usual_variance_shares: tuple[Sequence[float], int] | None = None
    #: how far the dealers' positions are trusted, in words: the assumption of the open
    #: interest's side, and once the day's trades move them, each part's gain
    #: (calc.dealer_position.TRUST_WORDS)
    dealers_trust_said: str = DEALERS_WHOLE
    #: how far the leveraged funds' trade is counted, in words
    #: (calc.leveraged_funds.funds_trust_words)
    funds_trust_said: str = FUNDS_WHOLE
    #: how far the order flow's push is trusted, or why the forecast is without it, in words
    #: (calc.quote_flow.flow_trust_words); None where no flow was read (a test's bare Moves)
    flow_trust_said: str | None = None


def _clock(moves: Moves) -> VarianceClock:
    """Return the VarianceClock of `moves`' Horizon and the session open in it (variance_clock)."""
    return variance_clock(
        moves.usual_variance_shares, moves.horizon_minutes, len(moves.session_prices)
    )


class Ahead(TypedDict):
    """Where the price is likely to be at the next regular close, and which way it leans (ahead)."""

    #: the odds, in percent, that the close is above the price now, and below it
    lean_up: float | None
    lean_up_text: str | None
    lean_down: float | None
    lean_down_text: str | None
    lean_reason: str | None
    #: what the net hedging flow moves the price by the close, in dollars a share: positive up
    drift_dollars: float | None
    #: the same in cents, as the page says it: "+24¢"
    drift_dollars_text: str | None
    drift_when_said: str | None
    #: the expected move left to the close, one standard deviation, in dollars a share
    move_left: float | None
    move_left_text: str | None
    #: the lean's side as shown: 1 up, -1 down, 0 when its whole percent is 50; and its
    #: words ("▲ Up 61%", "~50% · balanced")
    lean_way: int | None
    lean_said: str | None
    #: the odds of up at the close and at NEAR_MINUTES to two decimals, in words
    lean_finer_said: str | None
    #: the same at the end of the next NEAR_MINUTES, not the close: the odds, in percent,
    #: that the price is then above the price now, its heavier side and its words; None,
    #: with why, with no model or outside a regular session
    lean_near_up: float | None
    #: the same odds on the options' smile alone, no dealers, funds or push (Read.priced_paths):
    #: what the options price, the baseline the model's direction is judged against; None
    #: while the price or the smile is not known
    lean_priced_up: float | None
    lean_near_priced_up: float | None
    #: the options' own odds to the close in words, the model's beside them on the
    #: Direction card ("options' own odds ▲ Up 54%"); None with them not known
    lean_priced_said: str | None
    lean_near_way: int | None
    lean_near_said: str | None
    lean_near_reason: str | None
    #: each family's points on the odds of up at the close and at the near window's end:
    #: the model's less the same run without that family (Read.without_paths), each its
    #: FamilyPoints; and both in words, a family with no run in neither
    lean_parts: FamilyPoints
    lean_near_parts: FamilyPoints
    lean_parts_said: str | None
    #: how far the model trusted each family, in words (trust_said): what today's minutes
    #: weigh in the variance's level, and which families are taken whole as an assumption;
    #: None with no model
    family_trust_said: str | None
    #: what the forecast runs without, said on the Direction card beside the lean
    #: (without_said): the leveraged funds while their trade is not known, and the strike
    #: trades by the close that could not be priced; None with neither out, or no model
    lean_without_said: str | None
    #: the price less and plus the move left: the expected move's low and high bounds
    move_low: float | None
    move_low_text: str | None
    move_high: float | None
    move_high_text: str | None
    #: the same move over the next NEAR_MINUTES alone; None outside a regular session
    move_near: float | None
    move_near_text: str | None
    #: today's realized volatility over the model's own, now (the root of the variance's
    #: Bayes level, Read.variance_levels): above 1 the stock moves more than was priced
    realized_ratio: float | None
    realized_ratio_text: str | None
    #: its place on a gauge of 0 to 2 times, 0 to 100, the model's own at 50
    realized_ratio_place: float | None
    realized_ratio_hover: str | None


#: how old a trade may be, by Schwab's time of it, and still be read as the price at an
#: instant: a strike's newest trade as now, and the trade a direction call is graded by as
#: the price at its end (the operator's limit, 2026-12-26: "Yes, 30 seconds")
TRADE_AGED_SEC = 30.0
#: the lean's heavier side in words
LEAN_SIDES = {1: "▲ Up", -1: "▼ Down"}
#: what a lean says when its percent, whole, is 50: no side is shown heavier
LEAN_BALANCED = "~50% · balanced"
#: whose odds the Direction card says under the model's: the options' smile alone
OPTIONS_OWN = "options' own odds"


def _lean_said(up: float | None) -> tuple[int | None, str | None]:
    """Return the lean's side as the screen says it (1 up, -1 down, 0 balanced) and its words.

    The side is of the percent as shown, whole: odds that round to 50 name no side and say
    LEAN_BALANCED, never an arrow beside "50%". The odds themselves stay as computed, in the
    record and on the card's hover (_lean_finer). None with no lean.
    """
    if up is None:
        return None, None
    shown = fixed_text(max(up, lean_down(up)), 0)
    if shown == "50":
        return 0, LEAN_BALANCED
    way = 1 if up > 50.0 else -1
    return way, f"{LEAN_SIDES[way]} {shown}%"


def _lean_finer(
    model: tuple[float | None, float | None], priced: tuple[float | None, float | None]
) -> str | None:
    """Return the odds of up at the close and at 15 minutes to two decimals, in words.

    `model`: the model's two, what the card's whole percents round away; `priced`: the
    options' own of the same two (the smile alone), the baseline each is judged against.
    A part not known is left out; None with none known.
    """
    said = [
        f"{lead}: {' · '.join(known)}."
        for lead, odds in (
            ("Odds of up, to two decimals", model),
            (f"The {OPTIONS_OWN} of the same", priced),
        )
        for known in (
            [
                f"{name} {fixed_text(up, 2)}%"
                for name, up in zip(("to close", "15 minutes"), odds, strict=True)
                if up is not None
            ],
        )
        if known
    ]
    return " ".join(said) if said else None


#: what the model's own variance of a minute is made of, said on the Realized vol card:
#: with the dealers a family of the run, and on a run without them
SMILE_AND_GAMMA = "the options' smile and the dealers' gamma"
SMILE_ALONE = "the options' smile alone, the dealers not in this forecast"


def _realized_ratio(seen: Read, usual_said: str) -> tuple[float | None, str | None]:
    """Return today's realized volatility over the model's own now, and both levels in words.

    `usual_said`: what each minute's share of the variance is read from
    (VarianceClock.usual_said). The model's own is the smile's alone on a run without the
    dealers (Read.dealers_out_reason), and the words say which.
    """
    if seen.variance_levels is None:
        return None, None
    now, day = (math.sqrt(level) for level in seen.variance_levels)
    own = SMILE_AND_GAMMA if seen.dealers_out_reason is None else SMILE_ALONE
    return now, (
        "The volatility of the minutes traded today over the volatility the model had for "
        f"them ({own}, {usual_said}): now "
        f"×{fixed_text(now, 2)}, the "
        f"newest minutes counting most; over the day so far ×{fixed_text(day, 2)}. est."
    )


def funds_out(funds: tuple[float | None, str | None]) -> str | None:
    """Return why the leveraged funds are no family of the model's run; None when they are.

    `funds`: their trade by the close in dollars, or why none (calc.leveraged_funds.rebalance).
    They are a family with a trade worked out: its dollars, or the $0 of funds at rest
    (FUNDS_AT_REST). With no fund following the ticker, or their trade not known, the model
    runs on the other families alone and says so with this reason: no points are the funds',
    never 0.0.
    """
    return None if funds[0] is not None or funds[1] in FUNDS_AT_REST else funds[1]


def without_said(seen: Read, no_funds: str | None, strikes_out: str | None) -> str | None:
    """Return what the forecast runs without, in the words the Direction card shows; else None.

    `no_funds`: why the leveraged funds are no family of this run (funds_out), said while
    their trade is not known: a ticker no fund follows is missing nothing. `strikes_out`:
    the strike trades by the close that could not be priced (Moves.strikes_out_said): the
    run is on the priced strikes' hedging, a forecast on what is known with what is missing
    named (operator 2026-12-29); so is a run without the dealers (Read.dealers_out_reason),
    which reads none of those trades. No model says nothing.
    """
    funds = no_funds is not None and no_funds not in FUNDS_OWE_NOTHING
    # the strike trades are the dealers': a run without the dealers reads none of them
    dealers = seen.dealers_out_reason is not None
    parts = (
        DEALERS_OUT if dealers else None,
        "funds" if funds else None,
        None if dealers else strikes_out,
    )
    out = [part for part in parts if part is not None]
    if seen.model_paths is None or not out:
        return None
    return f"without {' and '.join(out)}"


def trust_said(
    seen: Read, measured: tuple[str, str | None], funds: tuple[str, str | None]
) -> str | None:
    """Return how far the model trusted each family, in words; None with no model.

    `measured`: how far the dealers' positions are trusted (Moves.dealers_trust_said; why
    they are no family of this run in its place, Read.dealers_out_reason), then
    how far the order flow's push is, or why the forecast is without it
    (Moves.flow_trust_said; left out where no flow was read);
    `funds`: (how far the leveraged funds' trade is counted, Moves.funds_trust_said; why
    they are no family of this run, funds_out, said in its place).

    Today's realized variance is the one family whose weight today's evidence sets
    (calc.read_model.variance_trust): what the session's minutes weigh in the level now and
    in the day's, the rest the prior that the options priced the move right. The day's
    option trades move the dealers' positions at the gain of how each got its side
    (calc.dealer_position.side_gain); the open interest's side and the leveraged funds' trade
    enter whole: no evidence weighs them, and that is said, never a number in its place.
    """
    if seen.model_paths is None:
        return None
    now, day = variance_trust(seen.variance_minutes)
    dealers, flow = measured
    if seen.dealers_out_reason is not None:
        dealers = f"dealer positions, not in this forecast: {seen.dealers_out_reason}"
    said = "; ".join(words for words in (dealers, flow) if words is not None)
    return (
        "How far the model trusted each (est.): today's realized variance, "
        f"{count_noun_text(seen.variance_minutes, 'minute', 'minutes')} of today weigh "
        f"{fixed_text(100.0 * now, 0)}% of the level now and {fixed_text(100.0 * day, 0)}% of "
        "the day's, the rest the prior that the options priced the move right; "
        f"{said}; leveraged funds, {_funds_trust(*funds)}"
    )


#: when the dealers' hedging moves the price in the model (est., ours): said with the push
HEDGING_TRADES = (
    "When it trades in the model (est.): the dealers' hedging evenly over the time left"
)
#: the same while an expiry that settles at the close has its unwind timed (unwind_by_time)
UNWIND_TRADES = (
    "When it trades in the model (est.): the dealers' unwind of the expiries that settle at "
    "the close as each contract's delta runs to its end, the rest of their hedging evenly "
    "over the time left"
)
#: and when the leveraged funds' trade does, while they are a family of the run
FUNDS_TRADE = (
    f", the leveraged funds' trade evenly over the session's last {CLOSING_MINUTES} minutes"
)
#: what neither timing knows (guidelines v1.1: show when execution progress is unknown)
PROGRESS_UNKNOWN = "; how much has already traded is not known."


def drift_when_said(moves: Moves, seen: Read) -> str | None:
    """Return when each part of the push moves the price in the model, in words; None with none.

    The dealers' unwind of the settling expiries is made on its own schedule
    (unwind_by_time), the rest of their hedging spread over the whole time left, and the
    leveraged funds' trade over the session's last CLOSING_MINUTES (_late). The unwind is
    named only while some of the hedging is timed by it (Moves.unwind_share_by_time), and
    the funds only while they are a family of the run. None on a run without the dealers
    (`seen`, Read.dealers_out_reason): no hedging of theirs trades in it.
    """
    if moves.drift is None or seen.dealers_out_reason is not None:
        return None
    in_run = moves.drift_late is not None and moves.funds_out_reason is None
    funds = FUNDS_TRADE if in_run else ""
    dealers = UNWIND_TRADES if any(moves.unwind_share_by_time[1]) else HEDGING_TRADES
    return f"{dealers}{funds}{PROGRESS_UNKNOWN}"


def _funds_trust(counted: str, no_funds: str | None) -> str:
    """Return how the leveraged funds stand in the run, in words: how counted, or why out."""
    if no_funds is not None:
        return _funds_out(no_funds)
    return counted


def _funds_out(no_funds: str) -> str:
    """Return that the leveraged funds are no family of the run, with why (`no_funds`)."""
    return f"not in this forecast: {no_funds}."


def lean_down(lean_up: float) -> float:
    """Return the odds of a close below the price, in percent: the rest of those above it."""
    return 100.0 - lean_up


def ahead(spot: float | None, moves: Moves, seen: Read) -> Ahead:
    """Return where the price is likely to be at the close (est.): its lean and its move left.

    The lean is the share of the model's paths (`seen`, read) that end above the price now,
    and below it the rest; the lean at the next NEAR_MINUTES is the share of the same paths
    that are above it at that window's end. The drift and the move in dollars are each its
    share times `spot`. None, with why, while there is no model.
    """
    sigma, drift = moves.sigma_to_close, moves.drift
    up = None if seen.model_paths is None else seen.model_paths.above()
    priced_up = None if seen.priced_paths is None else seen.priced_paths.above()
    near_priced_up = None if seen.priced_paths is None else seen.priced_paths.above_near()
    _, priced_said = _lean_said(priced_up)
    near_up = None if seen.model_paths is None else seen.model_paths.above_near()
    runs = [
        (f, paths, m) for f, paths in seen.without_paths.items() for m in (seen.model_paths,) if m
    ]
    parts = family_points(
        up,
        {f: paths.above() for f, paths, _ in runs},
        {f: paired_error(m.path_ends > 0, paths.path_ends > 0) for f, paths, m in runs},
    )
    near_parts = family_points(
        near_up,
        {f: paths.above_near() for f, paths, _ in runs},
        {
            f: paired_error(mine > 0, other > 0)
            for f, paths, m in runs
            for mine, other in ((m.near_ends, paths.near_ends),)
            if mine is not None and other is not None
        },
    )
    near_way, near_said = _lean_said(near_up)
    down = None if up is None else lean_down(up)
    pushed = None if spot is None or drift is None else spot * drift
    left = spot * sigma if spot is not None and sigma else None
    way, said = _lean_said(up)
    low = None if spot is None or left is None else spot - left
    high = None if spot is None or left is None else spot + left
    # the near window's move is its share of the variance to the close, at its time of day
    clock = _clock(moves)
    near_made = (
        None
        if moves.near_share is None
        else float(np.interp(moves.near_share, *clock.variance_by_time))
    )
    near = None if left is None or near_made is None else left * math.sqrt(near_made)
    ratio, ratio_said = _realized_ratio(seen, clock.usual_said)
    # with no minute traded yet the level is the prior alone: said, never read as measured
    prior = len(moves.session_prices) < 2
    return {
        "lean_up": up,
        "lean_up_text": fixed_text(up, 0),
        "lean_down": down,
        "lean_down_text": fixed_text(down, 0),
        "lean_reason": seen.model_reason,
        "drift_dollars": pushed,
        "drift_dollars_text": None if pushed is None else f"{signed_text(100.0 * pushed, 0)}¢",
        "drift_when_said": drift_when_said(moves, seen),
        "move_left": left,
        "move_left_text": fixed_text(left, 2),
        "lean_way": way,
        "lean_said": said,
        "lean_finer_said": _lean_finer((up, near_up), (priced_up, near_priced_up)),
        "lean_near_up": near_up,
        "lean_priced_up": priced_up,
        "lean_priced_said": (None if priced_said is None else f"{OPTIONS_OWN} {priced_said}"),
        "lean_near_priced_up": near_priced_up,
        "lean_near_way": near_way,
        "lean_near_said": near_said,
        "lean_near_reason": seen.model_reason or moves.near_reason,
        "lean_parts": parts,
        "lean_near_parts": near_parts,
        "lean_parts_said": parts_said(parts, near_parts),
        "family_trust_said": trust_said(
            seen,
            (moves.dealers_trust_said, moves.flow_trust_said),
            (moves.funds_trust_said, moves.funds_out_reason),
        ),
        "lean_without_said": without_said(seen, moves.funds_out_reason, moves.strikes_out_said),
        "move_low": low,
        "move_low_text": price_text(low),
        "move_high": high,
        "move_high_text": price_text(high),
        "move_near": near,
        "move_near_text": fixed_text(near, 2),
        "realized_ratio": ratio,
        "realized_ratio_text": None
        if ratio is None
        else "prior · no minute yet"
        if prior
        else f"{fixed_text(ratio, 1)}× priced",
        "realized_ratio_place": None if ratio is None else min(100.0, 50.0 * ratio),
        "realized_ratio_hover": ratio_said,
    }


class Shares(TypedDict):
    """The net hedging flow to the close in shares of stock (shares_due)."""

    #: positive, to buy
    by_close_shares: float | None
    by_close_shares_text: str | None
    #: the shares and the dollars alone, as the header's card says them: "+2.65M sh · $2.01B"
    by_close_short_text: str | None


def strikes_not_priced(close: ByTheClose) -> int:
    """Return how many strikes' trades by the close could not be priced."""
    return sum(v is None for v in (*close.decay.values(), *close.unwind.values()))


def strikes_out_said(close: ByTheClose) -> str | None:
    """Return the strike trades by the close not priced, of all of them, in words; else None."""
    out = strikes_not_priced(close)
    whole = len(close.decay) + len(close.unwind)
    return f"{out} of {whole} strike trades" if out else None


def left_out_by_close(close: ByTheClose, funds: tuple[float | None, str | None]) -> str:
    """Return the words said after the net by the close for what it leaves out; "" for nothing.

    The net is the sum of the parts that are known (net_push). A strike's trade that could not
    be priced, and the leveraged funds' when it is not known (any reason but one of
    FUNDS_OWE_NOTHING), are not in it: counted and said after the net wherever it is said (its
    dollars, summary; its shares, shares_due), never read as $0.
    """
    strikes = strikes_not_priced(close)
    said = [f"{strikes} strike trades (not priced)"] if strikes else []
    if funds[0] is None and funds[1] not in FUNDS_OWE_NOTHING:
        said.append("the leveraged funds (not known)")
    return f", left out: {' and '.join(said)}" if said else ""


def shares_due(push: float | None, spot: float | None, left_out: str = "") -> Shares:
    """Return the dollars that must trade by the close (`push`) as shares at the price `spot`.

    `left_out`: the words for what the dollars leave out (left_out_by_close), said after them;
    the short words end "· partial" with any left out, so a part sum is read as one.
    """
    if push is None or not spot:
        return {"by_close_shares": None, "by_close_shares_text": None, "by_close_short_text": None}
    shares = push / spot
    side = "even" if shares == 0 else "to buy" if shares > 0 else "to sell"
    signed = f"{'+' if shares > 0 else ''}{compact_text(shares)}"
    return {
        "by_close_shares": shares,
        "by_close_shares_text": f"{signed} shares {side}{left_out}",
        "by_close_short_text": f"{signed} sh · {dollars_text(abs(push))}"
        + (" · partial" if left_out else ""),
    }


class IntoClose(TypedDict):
    """The three readings of the last half hour, and what they say together (into_close)."""

    #: the gamma regime in two words; None while it is not known
    into_regime_text: str | None
    #: Schwab's regular-session change on the day, a percent, and its side's tone
    REGULAR_MARKET_CHANGE_PERCENT: float | None
    REGULAR_MARKET_CHANGE_PERCENT_text: str | None
    into_day_tone: str
    #: what the leveraged funds must trade by the close: "must buy" or "must sell", its dollars
    into_funds_said: str | None
    into_funds_text: str | None
    into_funds_tone: str
    #: why the funds' trade is not known; None when it is
    into_funds_reason: str | None
    #: the funds' trade in percent of what the index future normally trades in a session's last
    #: CLOSING_MINUTES, and its words; None when either is not known
    into_funds_share: float | None
    into_funds_share_text: str | None
    #: what the three say together, and the way they point when they agree
    into_verdict_text: str
    into_verdict_way: str | None
    into_verdict_tone: str


def _tone(value: float | None) -> str:
    """Return a signed amount's tone: "pos" above 0, "neg" under it, "" at 0 or not known."""
    if not value:
        return ""
    return "pos" if value > 0 else "neg"


#: the gamma regime as the page's gauge and its into-the-close line say it
GAMMA_SIDES = {True: "Short gamma", False: "Long gamma"}


#: the two sides the into-the-close line takes when its three readings agree
INTO_UP, INTO_DOWN = "up into the close", "down into the close"
#: what the line says of a ticker that follows no stock index: the study it rests on
#: measured index futures, and found the effect of index options' gamma alone
#: (docs/SOURCES.md baltussen-2021)
INTO_NOT_INDEX = "no call: the study measured stock index futures alone"


def funds_share(
    due: float | None, future: str | None, closing: float | None
) -> tuple[float | None, str | None]:
    """Return (the funds' trade in percent of the index future's normal close, its words).

    `due`: the funds' dollars by the close; `future`: the future on the index the funds follow,
    the size their trade is said against (operator 2026-12-25: reviewed after a week);
    `closing`: the dollars that future normally trades in a session's last CLOSING_MINUTES
    (closing_dollars of its bars, times its multiplier; est.). None when one is not known.
    """
    if due is None or future is None or closing is None or closing <= 0:
        return None, None
    share = 100.0 * abs(due) / closing
    return share, (
        f"{fixed_text(share, 0)}% of what {future} normally trades in a session's last "
        f"{CLOSING_MINUTES} minutes ({dollars_text(closing)}, the median of recent sessions)"
    )


#: said after the funds' dollars inside the session's last CLOSING_MINUTES (funds_still_due)
FUNDS_STILL = (
    f" still (est.: the trade taken as made evenly over the last {CLOSING_MINUTES} minutes)"
)


def _must_said(due: float | None) -> str | None:
    """Return the side of a trade owed by the close, in words; exactly $0 names no side."""
    if due is None:
        return None
    if due == 0:
        return "must trade"
    return "must sell" if due < 0 else "must buy"


def into_close(
    short_gamma: bool | None,
    change_percent: float | None,
    funds: tuple[float | None, str | None],
    future_close: tuple[str | None, float | None] = (None, None),
    *,
    part_made: bool = False,
) -> IntoClose:
    """Return the into-the-close line: the regime, the day's move and the leveraged funds.

    `short_gamma`: True where the dealers' hedging adds to a move, False where it dampens one,
    None not known; `change_percent`: Schwab's regular-session change on the day; `funds`: the
    leveraged funds' trade by the close in dollars, or why none (calc.leveraged_funds.rebalance);
    `future_close`: the index future of the index the ticker follows (None: it follows none)
    and its normal closing dollars (funds_share); `part_made`: `funds` is what is still to make
    of a trade already made in part (funds_still_due), and says so.
    The three agree when the dealers add to moves and the day's move and the funds' trade are on
    one side: continuation in the session's last CLOSING_MINUTES, as measured on stock index
    futures (docs/SOURCES.md baltussen-2021). So a ticker that follows no index is given no
    call (INTO_NOT_INDEX). Dealers who dampen moves work against the other two, and a reading
    not known agrees with none.
    """
    due, why = funds
    share, share_text = funds_share(due, *future_close)
    way = _tone(change_percent)
    indexed = future_close[0] is not None
    agree = indexed and bool(short_gamma) and way != "" and _tone(due) == way
    if not indexed:
        verdict = INTO_NOT_INDEX
    elif short_gamma is None or change_percent is None or due is None:
        verdict = "one of the three is not known"
    elif agree:
        verdict = "all three point"
    elif short_gamma:
        verdict = "the three do not agree"
    else:
        verdict = "long gamma works against the other two"
    return {
        "into_regime_text": None if short_gamma is None else GAMMA_SIDES[short_gamma],
        "REGULAR_MARKET_CHANGE_PERCENT": change_percent,
        "REGULAR_MARKET_CHANGE_PERCENT_text": change_percent_text(change_percent),
        "into_day_tone": way,
        "into_funds_said": _must_said(due),
        "into_funds_text": None
        if due is None
        else dollars_text(abs(due)) + (FUNDS_STILL if part_made else ""),
        "into_funds_tone": _tone(due),
        "into_funds_reason": why,
        "into_funds_share": share,
        "into_funds_share_text": share_text,
        "into_verdict_text": verdict,
        "into_verdict_way": (INTO_UP if way == "pos" else INTO_DOWN) if agree else None,
        "into_verdict_tone": way if agree else "",
    }


class TouchScore(TypedDict):
    """One strike's score: the odds of a touch, the plain odds, and the odds it holds."""

    touch_close: float | None
    touch_close_text: str | None
    touch_near: float | None
    touch_near_text: str | None
    touch_reason: str | None
    #: why there are no odds within the near window (the model's reason or NEAR_CLOSED);
    #: with a session closed, that the odds shown are the last call's
    touch_near_reason: str | None
    #: whether the odds within NEAR_MINUTES shown are a call made before now, not live
    touch_near_aged: bool
    touch_baseline: float | None
    touch_baseline_text: str | None
    #: the plain odds of a touch within NEAR_MINUTES: what the report judges touch_near against
    touch_near_baseline: float | None
    #: each family's points on the odds of a touch by the close and within the near window:
    #: the model's less the same run without that family (Read.without_paths), each its
    #: FamilyPoints; and both in words, a family with no run in neither
    touch_close_parts: FamilyPoints
    touch_near_parts: FamilyPoints
    touch_parts_said: str | None
    touch_edge: float | None
    touch_edge_text: str | None
    #: whether the edge is EDGE_MARKED points or more, which the page writes bright
    touch_edge_marked: bool | None
    hold_if_touched: float | None
    hold_if_touched_text: str | None
    hold_if_touched_reason: str | None
    #: the price past the strike the hold is said against (hold_beyond); None, no move left known
    hold_beyond: float | None


def hold_beyond(strike: float, spot: float, move_left: float) -> float:
    """Return the price past `strike`, away from `spot`, at which a touched strike has broken.

    HOLD_MOVES of the move left to the close (`move_left`, dollars) beyond the strike: the
    matrix's odds of a hold and the report card's grade of them read this one distance.
    """
    return strike + HOLD_MOVES * move_left if strike >= spot else strike - HOLD_MOVES * move_left


def _hold_if_touched(
    here: float | None, scored: float, beyond: float | None, moves: Moves
) -> tuple[float | None, str | None]:
    """Return (the odds, in percent, that a touched strike holds; why they are not known).

    Holds: the price does not go on past the strike to hold_beyond by the close. Of the model's
    paths (Read.model_paths) that touch the strike, the share that do not reach hold_beyond: 1
    less the odds of reaching the farther level (`beyond`, the model's; None while the move
    left to the close is not known, `moves` saying why) over those of reaching the strike
    (`scored`). The farther level is the harder to reach, so the odds are from 0 to 100
    with no bound applied. A strike whose own amplifier `here` is not known, or one the score
    says cannot be touched (`scored` 0), has no hold.
    """
    if here is None:
        return None, AMPLIFIER_HERE
    if scored <= 0:
        return None, NO_TOUCH
    if not here:
        # an amplifier of 0 is a strike where the dealers meet the whole move: nothing goes past
        return 100.0, None
    if beyond is None:
        return None, moves.sigma_reason
    return 100.0 * (1.0 - beyond / scored), None


#: the families the model is run again without, one at a time (Read.without_paths): the
#: dealers' positions (their gamma at each strike and what their hedging must trade by the
#: close), today's realized variance (the variance's Bayes level), the leveraged funds'
#: trade by the close, and the stock's order flow (its push over the near window); and each
#: as the screen names it
DEALERS, REALIZED, LEVERAGED_FUNDS, ORDER_FLOW = "dealers", "realized", "funds", "flow"
FAMILIES = (DEALERS, REALIZED, LEVERAGED_FUNDS, ORDER_FLOW)
FAMILY_SAID = {
    DEALERS: "dealer positions",
    REALIZED: "today's realized variance",
    LEVERAGED_FUNDS: "leveraged funds",
    ORDER_FLOW: "order flow",
}


class FamilyPoints(TypedDict):
    """Each family's points on an odds: the model's less the same run's without it (est.).

    None for a family with no run (Read.without_paths), or with no model.
    """

    dealer_points: float | None
    realized_points: float | None
    funds_points: float | None
    flow_points: float | None
    #: each one's standard error, in points: of the two runs' difference path by path on the
    #: same draws (calc.read_model.paired_error); None with its points
    dealer_points_error: float | None
    realized_points_error: float | None
    funds_points_error: float | None
    flow_points_error: float | None


def family_points(
    model: float | None, without: Mapping[str, float | None], errors: Mapping[str, float]
) -> FamilyPoints:
    """Return each family's points on an odds `model`: it less the same odds `without` it.

    `errors`: by family, the standard error of that difference (paired_error).
    """

    def less(family: str) -> float | None:
        run = without.get(family)
        return None if model is None or run is None else model - run

    return {
        "dealer_points": less(DEALERS),
        "realized_points": less(REALIZED),
        "funds_points": less(LEVERAGED_FUNDS),
        "flow_points": less(ORDER_FLOW),
        "dealer_points_error": errors.get(DEALERS),
        "realized_points_error": errors.get(REALIZED),
        "funds_points_error": errors.get(LEVERAGED_FUNDS),
        "flow_points_error": errors.get(ORDER_FLOW),
    }


def _points_said(points: FamilyPoints) -> str:
    """Return the points of the families that have a run, each named, joined; "" with none."""
    named = (
        (DEALERS, points["dealer_points"], points["dealer_points_error"]),
        (REALIZED, points["realized_points"], points["realized_points_error"]),
        (LEVERAGED_FUNDS, points["funds_points"], points["funds_points_error"]),
        (ORDER_FLOW, points["flow_points"], points["flow_points_error"]),
    )
    return " · ".join(
        f"{FAMILY_SAID[family]} {signed_text(value, 1)} ±{fixed_text(error, 1)}"
        for family, value, error in named
        if value is not None and error is not None
    )


def parts_said(close: FamilyPoints, near: FamilyPoints) -> str | None:
    """Return each family's points on an odds, in words, by the close then in the near window.

    `close`, `near`: by family, the model's odds less the same run's without it, in points,
    each with its standard error after a ± (the paired paths' own). Each family is removed
    alone, so the points need not add up to the model's distance from the market's odds:
    said with them. None with no family run.
    """
    ends = ((_points_said(close), "by the close"), (_points_said(near), "within the near window"))
    said = [f"{points} {end}" for points, end in ends if points]
    if not said:
        return None
    return (
        "Points from each family, the model less the same draws without it (est.; ± its "
        "standard error on those draws; one removed at a time, so they need not add up): "
        f"{'; '.join(said)}."
    )


@dataclass(frozen=True)
class Read:
    """The price simulated over a Horizon (calc.read_model), est.: the market's odds and ours.

    `priced_paths`: on the options' smile alone, with no push, no dealers and the variance as
    priced: the market's own odds; None, with `priced_reason`, while the price or the smile is
    not known. `model_paths`: the same with each strike's amplifier where the path is, the
    variance's Bayes level, the net hedging flow's drift and, over the near window, the
    order flow's push when one is known; None, with `model_reason`.
    """

    priced_paths: Paths | None
    priced_reason: str | None
    model_paths: Paths | None
    model_reason: str | None
    #: the variance of the session's minutes against the model's own, at its Bayes level
    #: (calc.read_model.heat): (now, over the day so far); None with no model. On a run
    #: without the dealers (dealers_out_reason) the model's own is the smile's alone
    variance_levels: tuple[float, float] | None = None
    #: the model's paths again without one family at a time, by family (FAMILIES): the same
    #: price, levels and draws, so each differs from the model by that family and what
    #: follows from it alone (_without); a family whose run is not known is not in it
    without_paths: Mapping[str, Paths] = field(default_factory=dict[str, Paths])
    #: how many of the session's minutes the variance's levels read (variance_ratios)
    variance_minutes: int = 0
    #: why the dealers are no family of this run (_dealers_out): their amplifier at the
    #: price or the drift of their hedging is not known, and the model is the run without
    #: them; None when they are one
    dealers_out_reason: str | None = None


def _without(
    model: Run, moves: Moves, priced: tuple[Sequence[float], Sequence[float]]
) -> dict[str, Run]:
    """Return the model's run again without each family, one at a time, on the same draws.

    `model`: the model's own run, each run here that run with one family's part taken out;
    `priced`: every level of the smile and its deviation, the market's own knots.
    Without today's realized variance the levels are the prior's 1. Without the funds the
    drift is the
    dealers' hedging alone. Without the order flow no push is made over the near window; a
    run without another family keeps that push. Without the dealers the knots are the
    smile's alone, every
    strike of it (`priced`, moves.smile: a strike the dealers' gamma is not known at is a knot
    of this run all the same, so the run reads nothing of the dealers' data), the drift
    the funds' alone, and the variance's level read again against that smile: what the
    dealers did to the move is then in the level, so the source and what follows from it go
    together. A family whose drift is not known has no run, nor have the funds while they
    are no family of the model's (Moves.funds_out_reason): the model is then already the run
    without them, and a difference of 0.0 would read as their trade worked out to nothing.
    The same holds of the order flow while no push is known (Moves.near_drift).
    The funds' trade is made in the Horizon's last stretch in every run that has it (_late),
    and the dealers' hedging on its own times in every run that has it (_hedging).
    """
    out = _without_measured(model)
    if moves.drift_hedging is not None and moves.funds_out_reason is None:
        alone, timed = _hedging(moves, moves.drift_hedging)
        out[LEVERAGED_FUNDS] = replace(
            model, even_drift=alone, late_push=NOTHING_LATE, timed_push=timed
        )
    if moves.drift_funds is not None and moves.horizon_minutes is not None:
        knots, smile = moves.smile
        level = heat(
            variance_ratios(moves.session_prices, knots, smile, _clock(moves).minute_shares)
        )
        late = (moves.drift_funds, model.late_push[1])
        out[DEALERS] = _dealers_out(moves, priced, level, late)
    return out


def _without_measured(model: Run) -> dict[str, Run]:
    """Return `model` again without each family it measures itself, on the same draws.

    Without today's realized variance the levels are the prior's 1; without the order
    flow no push is made over the near window, while one is known.
    """
    out = {REALIZED: replace(model, variance_scales=(1.0, 1.0))}
    if model.near_push is not None:
        out[ORDER_FLOW] = replace(model, near_push=None)
    return out


def _dealers_out(
    moves: Moves,
    priced: tuple[Sequence[float], Sequence[float]],
    level: tuple[float, float],
    late: tuple[float, float],
) -> Run:
    """Return the run that reads nothing of the dealers: the smile's own knots, no hedging.

    `priced`: every level of the smile and its deviation; `level`: the variance's Bayes
    level read against that smile, so what the dealers did to the move is in the level;
    `late`: the leveraged funds' trade, made in the Horizon's last stretch. The order
    flow's push is the model's own (Moves.near_drift).
    """
    return Run(priced[0], priced[1], level, 0.0, moves.near_drift, late)


def _hedging(moves: Moves, drift: float) -> tuple[float, tuple[Sequence[float], Sequence[float]]]:
    """Return the dealers' hedging `drift` as a run makes it: (the part spread evenly, the rest).

    The rest is the settling expiries' unwind, made on its own times
    (Moves.unwind_share_by_time: its share of the hedging's dollars traded by each); every
    dollar of the hedging moves the price as much, so a part's share of the dollars is its
    share of the drift.
    """
    times, shares = moves.unwind_share_by_time
    return drift * (1.0 - shares[-1]), (times, [drift * share for share in shares])


def _late(moves: Moves) -> tuple[float, float]:
    """Return the part of the model's drift made in the Horizon's last stretch, and its share.

    The leveraged funds' part of it (Moves.drift_late), in the session's last CLOSING_MINUTES,
    their share of the Horizon's minutes and 1 once the close is inside them: a fund trades
    near the close to hold its multiple (docs/SOURCES.md cheng-madhavan-2009), so its trade
    moves no step before them. Nothing while the funds are no family of the run or their
    part is not known: no part of the drift is the funds' to make late.
    """
    funds, minutes = moves.drift_late, moves.horizon_minutes
    if funds is None or minutes is None or moves.funds_out_reason is not None:
        return NOTHING_LATE
    return funds, min(1.0, CLOSING_MINUTES / minutes)


def read(
    amplifiers: Mapping[float, float | None],
    spot: float | None,
    moves: Moves,
    runs_away: Collection[float] = (),
) -> Read:
    """Return the Read of `spot` over `moves`: the one run every odds of the matrix is read from.

    Its runs (the market's, the model's, the model's without each family) are stepped together,
    in one pass (calc.read_model.simulate).
    The market's paths step on `moves.smile` alone. The model's step on the smile times each
    strike's amplifier (`amplifiers`, obligation_cells: what the dealers' gamma does to a move
    there), with `moves.drift`, the leveraged funds' part of it made in the Horizon's last
    stretch (_late), and over the near window the order flow's push (`moves.near_drift`)
    when one is known; a strike whose amplifier is not known or is AMPLIFIER_SAID_TO
    or more is no knot of it, and the path reads the line between its neighbours. While the
    drift or the amplifier at the price is not known the model is the run without the
    dealers (_dealers_out), and says so (Read.dealers_out_reason): what is missing limits
    only what needs it (guidelines v1.1). Its variance
    is at the Bayes level of the session's minutes (calc.read_model.heat): each minute of
    `moves.session_prices` against the variance this same model has for a minute of its time of
    day at the price it began at (variance_ratios, _clock), so what the
    dealers did to the move is counted once, in the amplifier, and the level says only what
    the smile and the dealers did not; the steps of the next NEAR_MINUTES read the level now,
    which is every step once the close is inside them. No model, with why, while the
    amplifier at the price is AMPLIFIER_SAID_TO or more, or has no bound (`runs_away`: the
    strikes where the dealers add at least all the market absorbs): a move stretched ten
    times or more reads every strike as certain, and a run without the dealers would say
    the opposite of what is known of them.
    """
    (strikes, sigmas), clock = moves.smile, _clock(moves)
    if spot is None or moves.horizon_minutes is None or len(strikes) < 2:
        why = NO_PRICE if spot is None else moves.smile_reason
        return Read(None, why, None, why)
    levels = [math.log(k / spot) for k in strikes]
    market = Run(levels, sigmas, (1.0, 1.0), 0.0)
    at_price = _strike_of(spot, sorted(amplifiers))
    stretch = None if at_price is None else amplifiers[at_price]
    bounded = {k: a for k, a in amplifiers.items() if a is not None and a < AMPLIFIER_SAID_TO}
    shaped = [
        (k, level, sigma * bounded[k], sigma)
        for level, sigma, k in zip(levels, sigmas, strikes, strict=True)
        if k in bounded
    ]
    if at_price in runs_away or (stretch is not None and stretch >= AMPLIFIER_SAID_TO):
        priced = simulate([market], moves.near_share, clock.variance_by_time)[0]
        return Read(priced, None, None, AMPLIFIER_AT_PRICE)
    late = _late(moves)
    if moves.drift is None or stretch is None or not shaped:
        out = AMPLIFIER_UNKNOWN if moves.drift is not None else moves.drift_reason
        ratios = variance_ratios(moves.session_prices, strikes, sigmas, clock.minute_shares)
        model = _dealers_out(moves, (levels, sigmas), heat(ratios), late)
        without = _without_measured(model)
    else:
        out = None
        knots = [k for k, _, _, _ in shaped]
        stretched = [sigma for _, _, sigma, _ in shaped]
        ratios = variance_ratios(moves.session_prices, knots, stretched, clock.minute_shares)
        even, timed = _hedging(moves, moves.drift - late[0])
        # the model reads the order flow's push over the near window when one is known
        model = Run(
            [level for _, level, _, _ in shaped],
            stretched,
            heat(ratios),
            even,
            moves.near_drift,
            late,
            timed,
        )
        without = _without(model, moves, (levels, sigmas))
    priced, run, *others = simulate(
        [market, model, *without.values()], moves.near_share, clock.variance_by_time
    )
    families = dict(zip(without, others, strict=True))
    return Read(priced, None, run, None, model.variance_scales, families, len(ratios), out)


#: the amplifier from which a move is said to speed up, est., ours (the agreed picture)
SPEEDS_UP_AT = 1.2


class PathMark(TypedDict):
    """What the dealers' gamma does to a move from a strike on (path_marks), est."""

    #: "stalls: long gamma" or "speeds up: short gamma"; None at a strike with no mark
    path_said: str | None
    path_hover: str | None


def amplifier_reach(row: StrikeRead) -> float | None:
    """Return a strike's amplifier, one with no bound as infinity; None when it is not known.

    Where the dealers add at least all the market absorbs (the dollars to get through at 0 or
    under it, _hold) the amplifier has no bound: the strongest short gamma there is, which
    path_marks and squeeze read as that and never as a strike whose gamma is not known.
    """
    through = row["to_get_through"]
    if through is not None and through <= 0:
        return math.inf
    return row["amplifier"]


#: a strike where a move neither stalls nor speeds up
NO_MARK: PathMark = {"path_said": None, "path_hover": None}


def _mark(
    side: list[float], amplifiers: Mapping[float, float | None], way: str
) -> dict[float, PathMark]:
    """Return the two marks of one side of the price: `side` its strikes, nearest first."""
    known = [(k, a) for k in side if (a := amplifiers[k]) is not None]
    stalls: PathMark = {
        "path_said": "stalls: long gamma",
        "path_hover": f"est.: the dealers are long gamma from here {way} (gamma effect "
        "under ×1): their hedging trades against a move, so one tends to stall.",
    }
    speeds: PathMark = {
        "path_said": "speeds up: short gamma",
        "path_hover": f"est.: the dealers are short gamma from here {way} (gamma effect "
        f"×{fixed_text(SPEEDS_UP_AT, 1)} or more): their hedging adds to a move, so one "
        "tends to speed up.",
    }
    # the first strike of each kind, if the side has one
    return {
        **{k: stalls for k in [k for k, a in known if a < 1.0][:1]},
        **{k: speeds for k in [k for k, a in known if a >= SPEEDS_UP_AT][:1]},
    }


def path_marks(
    amplifiers: Mapping[float, float | None], spot: float | None
) -> dict[float, PathMark]:
    """Return each strike's PathMark: where a move from the price `spot` stalls or speeds up.

    On each side of the price, the first strike whose amplifier (amplifier_reach) is under
    1 is where a move stalls, and the first at SPEEDS_UP_AT or more where it speeds up; every
    other strike, and every strike with no price, has no mark.
    """
    held = sorted(amplifiers)
    marks: dict[float, PathMark] = dict.fromkeys(held, NO_MARK)
    if spot is not None:
        marks.update(_mark([k for k in held if k > spot], amplifiers, "up"))
        marks.update(_mark([k for k in reversed(held) if k < spot], amplifiers, "down"))
    return marks


#: the conditions of a side at or over which the header's card is marked
SQUEEZE_MARKED = 3
#: how a condition is said: in place, not in place, not known
SQUEEZE_SAID = {True: "yes", False: "no", None: "not known"}


class Squeeze(TypedDict):
    """The gamma squeeze conditions in place on each side of the price (squeeze), est."""

    #: the conditions in place below the price and above it, of the four
    squeeze_down: int
    squeeze_up: int
    squeeze_said: str
    squeeze_hover: str
    #: whether a side has SQUEEZE_MARKED or more in place
    squeeze_marked: bool


def _squeeze_side(
    beside: float | None,
    readings: tuple[Mapping[float, float | None], Mapping[float, float | None]],
    toward: float | None,
    hot: bool | None,
) -> list[tuple[str, bool | None]]:
    """Return one side's four conditions, each in place, not in place, or None: not known.

    `beside`: the first strike on that side of the price; `readings`: each strike's amplifier
    and skew change; `toward`: the stock's order flow imbalance signed toward that side.
    """
    amplifiers, richer = readings
    amplifier = None if beside is None else amplifiers.get(beside)
    skew = None if beside is None else richer.get(beside)
    return [
        ("dealers short gamma there", None if amplifier is None else amplifier > 1.0),
        ("the stock's order flow that way", None if toward is None else toward > 0),
        ("options there richer today", None if skew is None else skew > 0),
        ("realized volatility above priced", hot),
    ]


def squeeze(
    readings: tuple[Mapping[float, float | None], Mapping[float, float | None]],
    spot: float | None,
    flow: float | None,
    variance_levels: tuple[float, float] | None,
) -> Squeeze:
    """Return the gamma squeeze conditions in place below and above the price `spot`, est.

    Four a side, one from each source, never blended: the dealers are short gamma at the
    first strike that way (its amplifier over 1); the stock's order flow imbalance `flow`
    presses that way; the options there are getting richer today (the strike's skew change
    over 0); and today's realized variance is over the model's own (`variance_levels`, the
    Read's: its Bayes level now over 1), the same on both sides. `readings`: each strike's
    amplifier (amplifier_reach) and skew change.
    A condition not known is not counted in place: the words count those in place of those
    known ("down 1 of 2 known"), and the hover says each.
    Conditions in place, never a certainty.
    """
    held = sorted(readings[0])
    below = None if spot is None else next((k for k in reversed(held) if k < spot), None)
    above = None if spot is None else next((k for k in held if k > spot), None)
    hot = None if variance_levels is None else variance_levels[0] > 1.0
    sides = {
        "down": _squeeze_side(below, readings, None if flow is None else -flow, hot),
        "up": _squeeze_side(above, readings, flow, hot),
    }
    counts = {way: sum(met is True for _, met in checks) for way, checks in sides.items()}
    return {
        "squeeze_down": counts["down"],
        "squeeze_up": counts["up"],
        "squeeze_said": " · ".join(
            f"{way} {n} of {sum(met is not None for _, met in sides[way])} known"
            for way, n in counts.items()
        ),
        "squeeze_hover": "est. Four conditions a side, one from each source. "
        + " ".join(
            f"{way.capitalize()}: "
            + ", ".join(f"{name} {SQUEEZE_SAID[met]}" for name, met in checks)
            + "."
            for way, checks in sides.items()
        )
        + " Conditions in place, not a certainty.",
        "squeeze_marked": max(counts.values()) >= SQUEEZE_MARKED,
    }


class Target(TypedDict):
    """Which of the two strikes beside the price's own the price touches first (target), est."""

    #: the strike more likely touched first, and the odds of it, in percent (50 or more)
    target_strike: float | None
    target_strike_text: str | None
    target_odds: float | None
    target_odds_text: str | None
    #: the options' own odds of the same call, on the smile alone (Read.priced_paths): the
    #: baseline the call is judged against; None while that run has none
    target_priced_odds: float | None
    target_priced_odds_text: str | None
    #: the strike on the other side: touched first, the call was wrong
    wrong_if_strike: float | None
    wrong_if_strike_text: str | None
    #: the call in words, for the hover; None with no call
    target_said: str | None
    target_reason: str | None


NO_STRIKE_BESIDE = "the expiry lists no strike on each side of the one nearest the price"
NO_PATH_BESIDE = "no simulated path touches either strike beside the price's own by the close"


def _priced_first(
    priced: Paths | None, spot: float, beside: tuple[float, float], aimed: float
) -> float | None:
    """Return the options' own odds, in percent, that `aimed` is touched first of `beside`.

    `beside`: the strike below `spot` and the one above; `priced`: the paths on the smile
    alone (Read.priced_paths). None with no such run, or when none of its paths touches either.
    """
    below, above = beside
    up = None if priced is None else priced.first(math.log(above / spot), math.log(spot / below))
    if up is None:
        return None
    return up if aimed == above else 100.0 - up


def target(strikes: Iterable[float], spot: float | None, seen: Read) -> Target:
    """Return the strike the price is more likely to touch first, and the one that proves it wrong.

    The two levels are the listed `strikes` on each side of the strike nearest `spot` (the
    price sits at that one: touching it says nothing). Which comes first is counted over the
    model's paths (`seen`, read): of those that touch either by the close, the share that
    touch the upper first. None, with why, while there is no model, the price's own strike is
    the expiry's first or last, or no path touches either. The options' own odds of the same
    strike first are the same count over the paths on the smile alone (_priced_first).
    """
    held = sorted(strikes)
    model, why = seen.model_paths, seen.model_reason
    here = None if spot is None else _strike_of(spot, held)
    at = None if here is None else held.index(here)
    aimed = wrong = odds = priced = said = None
    if why is None and (at is None or at == 0 or at == len(held) - 1):
        why = NO_STRIKE_BESIDE
    elif model is not None and spot is not None and at is not None:
        below, above = held[at - 1], held[at + 1]
        up = model.first(math.log(above / spot), math.log(spot / below))
        if up is None:
            why = NO_PATH_BESIDE
        else:
            aimed, wrong, odds = (above, below, up) if up >= 50.0 else (below, above, 100.0 - up)
            priced = _priced_first(seen.priced_paths, spot, (below, above), aimed)
            said = (
                f"est.: the price is more likely to touch {strike_text(aimed)} before "
                f"{strike_text(wrong)}, {fixed_text(odds, 0)}%: of the simulated paths that "
                "touch either by the close, the share that touch it first, on the options' "
                "smile at every strike, the dealers' gamma at each, today's realized variance "
                f"and the net hedging flow's drift. Wrong if {strike_text(wrong)} is touched "
                "first. Neither may be touched before the close."
            )
    return {
        "target_strike": aimed,
        "target_strike_text": None if aimed is None else strike_text(aimed),
        "target_odds": odds,
        "target_odds_text": fixed_text(odds, 0),
        "target_priced_odds": priced,
        "target_priced_odds_text": fixed_text(priced, 0),
        "wrong_if_strike": wrong,
        "wrong_if_strike_text": None if wrong is None else strike_text(wrong),
        "target_said": said,
        "target_reason": why,
    }


def _touch_parts_said(close: FamilyPoints, near: FamilyPoints, no_funds: str | None) -> str | None:
    """Return a strike's family points in words, then the family this run is without.

    `no_funds`: why the leveraged funds are no family of the run (Moves.funds_out_reason):
    their points are then in no words above, and the strike's cell says so with why, as the
    forecast's own trust does (_funds_out). None with no family run.
    """
    said = parts_said(close, near)
    if said is None or no_funds is None:
        return said
    return f"{said} Leveraged funds, {_funds_out(no_funds)}"


def _touch_odds(
    seen: Read, levels: Sequence[float] | None, strikes: int, *, near: bool
) -> list[tuple[float | None, float | None, FamilyPoints]]:
    """Return each strike's odds of a touch: (the market's, the model's, each family's points).

    Each run's paths are read once for every strike (calc.read_model.Paths.touched_each).
    `levels`: each of the `strikes` strikes' level (None: the price is not known, so no odds);
    `near`: within each run's own near window, a run with none having no odds; else by the
    horizon. A family's points are the model's odds less its run's without it, with the
    standard error of that difference (family_points, calc.read_model.paired_errors).
    """

    def by(paths: Paths) -> int | None:
        return paths.near_steps if near else STEPS

    def odds(paths: Paths | None) -> Sequence[float | None]:
        steps = None if paths is None else by(paths)
        if paths is None or steps is None or levels is None:
            return [None] * strikes
        return paths.touches(levels, steps)

    model = seen.model_paths
    plain, scored = odds(seen.priced_paths), odds(model)
    without: dict[str, list[float]] = {}
    errors: dict[str, list[float]] = {}
    for family, paths in seen.without_paths.items():
        steps = by(paths)
        if model is None or steps is None or levels is None:
            continue
        reached = paths.touched_each(levels, steps)
        without[family] = odds_of(reached)
        errors[family] = paired_errors(model.touched_each(levels, steps), reached)
    return [
        (
            plain[i],
            scored[i],
            family_points(
                scored[i],
                {family: run[i] for family, run in without.items()},
                {family: error[i] for family, error in errors.items()},
            ),
        )
        for i in range(strikes)
    ]


def touch_scores(
    amplifiers: Mapping[float, float | None],
    spot: float | None,
    moves: Moves,
    seen: Read,
    runs_away: Collection[float] = (),
) -> dict[float, TouchScore]:
    """Return each strike's score (est.): its odds of a touch, the plain odds, and of a hold.

    `amplifiers`: each strike's amplifier (obligation_cells); `runs_away`: the strikes whose
    amplifier has no bound (the dollars to get through are 0 or under it): one that can be
    touched holds at odds of 0. Every odds is a count over `seen`'s paths (read). The plain
    odds, the baseline: the share of the market's paths (the options' smile at every strike,
    no drift, no dealers) that touch the strike. The score: the share of the model's (the
    smile, each strike's amplifier on the way, the variance's Bayes level, the net hedging
    flow's drift, the order flow's push over the near window); by the close, and within
    NEAR_MINUTES (none, with the Horizon's reason,
    while it has no such whole window). The edge is the score less the baseline, in points. The odds
    that a touched strike holds are _hold_if_touched's, and None with why on a run without
    the dealers (Read.dealers_out_reason): a hold is theirs at the strike. None, with why,
    while there is no model (read).
    """
    model = seen.model_paths
    strikes = sorted(amplifiers)
    # every strike's level, its odds on each run's paths read in one pass of them
    levels = None if spot is None else [math.log(k / spot) for k in strikes]
    whole = _touch_odds(seen, levels, len(strikes), near=False)
    within = _touch_odds(seen, levels, len(strikes), near=True)
    # the odds of the level a hold is judged at, of each strike that has a hold to judge
    beyond: dict[int, float] = {}
    dealers = seen.dealers_out_reason is None
    if spot is not None and model is not None and dealers and moves.sigma_to_close:
        move = spot * moves.sigma_to_close
        judged = [
            i for i, k in enumerate(strikes) if whole[i][1] and amplifiers[k] and k not in runs_away
        ]
        far = [math.log(hold_beyond(strikes[i], spot, move) / spot) for i in judged]
        beyond = dict(zip(judged, model.touches(far), strict=True))
    out: dict[float, TouchScore] = {}
    for i, strike in enumerate(strikes):
        base, close, parts = whole[i]
        near_base, near, near_parts = within[i]
        hold = hold_why = None
        why = near_why = seen.model_reason
        if model is not None and levels is not None and model.near_steps is None:
            near_why = moves.near_reason
        if seen.dealers_out_reason is not None:
            # a hold is the dealers' at the strike: a run without them says none
            hold_why = seen.dealers_out_reason
        elif close and strike in runs_away:
            # the dealers add at least all the market absorbs: a move through it meets nothing
            hold = 0.0
        elif close is not None:
            hold, hold_why = _hold_if_touched(amplifiers[strike], close, beyond.get(i), moves)
        edge = None if close is None or base is None else close - base
        out[strike] = {
            "touch_close": close,
            "touch_close_text": fixed_text(close, 0),
            "touch_near": near,
            "touch_near_text": fixed_text(near, 0),
            "touch_reason": why,
            "touch_near_reason": near_why,
            "touch_near_aged": False,
            "touch_baseline": base,
            "touch_baseline_text": fixed_text(base, 0),
            "touch_near_baseline": near_base,
            "touch_close_parts": parts,
            "touch_near_parts": near_parts,
            "touch_parts_said": _touch_parts_said(parts, near_parts, moves.funds_out_reason),
            "touch_edge": edge,
            "touch_edge_text": signed_text(edge, 0),
            "touch_edge_marked": None if edge is None else edge >= EDGE_MARKED,
            "hold_if_touched": hold,
            "hold_if_touched_text": fixed_text(hold, 0),
            "hold_if_touched_reason": hold_why if close is not None else why,
            "hold_beyond": None
            if spot is None or not moves.sigma_to_close
            else hold_beyond(strike, spot, spot * moves.sigma_to_close),
        }
    return out


def toward(strike: float, spot: float, push: float) -> float:
    """Return the dollars of `push` (positive, a buy) that push the price toward `strike`."""
    if push > 0 and strike >= spot:
        return push
    return -push if push < 0 and strike < spot else 0.0


class HoldScore(TypedDict):
    """One strike's Hold score: its number, its words, why it is "-", and what it is made of."""

    hold_score: float | None
    hold_score_text: str | None
    hold_score_reason: str | None
    hold_score_hover: str | None


def _hold_said(carried: float, pushed: float, odds: float | None) -> str:
    """Return a Hold score's hover: the dollars standing, the dollars pushing, the odds."""
    stands = (
        f"{dollars_text(carried)} carries the price through here"
        if carried > 0
        else f"the dealers add {dollars_text(-carried)} more than the market absorbs on the way"
    )
    pushes = (
        "nothing due by the close pushes toward it"
        if pushed <= 0
        else f"{dollars_text(pushed)} must trade toward it by the close"
        + ("" if carried <= 0 else f", {fixed_text(100.0 * pushed / carried, 0)}% of that")
    )
    said = [stands, pushes]
    if odds is not None:
        said.append(f"odds of touching it by the close {fixed_text(odds, 0)}% (implied volatility)")
    return " · ".join([*said, "est., in dollars of stock, no weights"])


def hold_scores(
    through: Mapping[float, float | None],
    spot: float | None,
    push: tuple[float | None, str | None],
    priced: Paths | None,
) -> dict[float, HoldScore]:
    """Return each strike's Hold score, 0 to 100: the share of the dollars standing that holds.

    Every amount is dollars of stock, so nothing is weighed by a chosen weight (operator,
    messages 220, 222). Standing: the dollars to carry the price through the strike (carry).
    Pushing: what must trade by the close toward it (`push`: the dealers' and the leveraged
    funds' net, or why it is not known; toward). The score is the share of the standing dollars
    the push does not cover: 100, nothing pushes at the strike; 0, the push covers it all, or
    the dealers themselves carry the price there. The odds of the price touching the strike by
    the close the options price (`priced`, Read.priced_paths) are said beside them. None while the
    standing dollars, the push or the live price is not known, with why.
    """
    carried = carry(through, spot)
    # the plain odds of a touch of every strike, read in one pass of the market's paths
    plain: dict[float, float] = {}
    if priced is not None and spot is not None:
        levels = [math.log(strike / spot) for strike in carried]
        plain = dict(zip(carried, priced.touches(levels), strict=True))
    out: dict[float, HoldScore] = {}
    for strike, dollars in carried.items():
        if spot is None or dollars is None or push[0] is None:
            why = NO_PRICE if spot is None else CARRY_UNKNOWN if dollars is None else push[1]
            out[strike] = {
                "hold_score": None,
                "hold_score_text": None,
                "hold_score_reason": why,
                "hold_score_hover": None,
            }
            continue
        pushed = toward(strike, spot, push[0])
        score = 0.0 if dollars <= 0 else 100.0 * max(0.0, 1.0 - pushed / dollars)
        out[strike] = {
            "hold_score": score,
            "hold_score_text": fixed_text(score, 0),
            "hold_score_reason": None,
            "hold_score_hover": _hold_said(dollars, pushed, plain.get(strike)),
        }
    return out


@dataclass(frozen=True)
class Modelled:
    """Every reading of one Read's paths (modelled), est.: all the matrix shows of the model.

    `leans`: where the price is likely to be at the close (ahead); `first_touch`: the strike
    touched first (target); `hold_scores`, `touch_scores`: each strike's, by the calculator
    of that name; `variance_levels`: the Read's own (squeeze reads it).
    """

    leans: Ahead
    first_touch: Target
    hold_scores: dict[float, HoldScore]
    touch_scores: dict[float, TouchScore]
    variance_levels: tuple[float, float] | None


def modelled(
    cells: Mapping[float, tuple[float | None, float | None]],
    strikes: Sequence[float],
    spot: float | None,
    moves: Moves,
    push: tuple[float | None, str | None],
) -> Modelled:
    """Return every reading of the one Read of `spot` over `moves`, as one job.

    The paths are simulated (read) and every odds counted from them here, so the job can
    run in a process of its own and only its readings, a few numbers and words a strike,
    leave it; the paths, about 30 MB of them, never do. `cells`: each strike's (amplifier,
    dollars to get through) (obligation_cells); `strikes`: the expiry's, the first one
    touched read among them (target); `push`: what must trade by the close (hold_scores).
    A strike whose dollars to get through are 0 or under has no bound: it runs away
    (touch_scores).
    """
    amplifiers = {k: amplifier for k, (amplifier, _) in cells.items()}
    through = {k: dollars for k, (_, dollars) in cells.items()}
    runs_away = {k for k, v in through.items() if v is not None and v <= 0}
    seen = read(amplifiers, spot, moves, runs_away)
    return Modelled(
        ahead(spot, moves, seen),
        target(strikes, spot, seen),
        hold_scores(through, spot, push, seen.priced_paths),
        touch_scores(amplifiers, spot, moves, seen, runs_away),
        seen.variance_levels,
    )


def _decay(strike: float, close: ByTheClose) -> tuple[float | None, str | None]:
    """Return a strike's (delta decay to the close, why it is not known)."""
    decay = close.decay.get(strike)
    if decay is not None:
        return decay, None
    if close.decay_reason is not None:
        return None, close.decay_reason
    return None, CHARM_MISSING if strike in close.decay else NO_LATER_EXPIRY


def _unwind(strike: float, close: ByTheClose) -> tuple[float | None, str | None]:
    """Return a strike's (unwind of the expiries that settle at the close, why it is not known)."""
    unwind = close.unwind.get(strike)
    if unwind is not None:
        return unwind, None
    if close.unwind_reason is not None:
        return None, close.unwind_reason
    return None, DELTA_MISSING if strike in close.unwind else NOT_LISTED_SETTLING


def _due(
    decay: tuple[float | None, str | None], unwind: tuple[float | None, str | None]
) -> tuple[float | None, str]:
    """Return what the dealers must trade at a strike by the close, and its parts in words.

    `decay`, `unwind`: the strike's delta decay and expiry unwind, each with why it is not
    known (_decay, _unwind). The known ones are summed, as the headline's net sums them
    (net_push); one not known is said in the words, never read as $0. None when neither is.
    """
    parts = (("delta decay (charm)", *decay), ("expiry unwind", *unwind))
    known = [amount for _, amount, _ in parts if amount is not None]
    said = " · ".join(
        f"{name} {signed_dollars_text(amount)}"
        if amount is not None
        else f"{name} not known: {why}"
        for name, amount, why in parts
    )
    return (sum(known) if known else None), said


def _amplifier_said(
    through: float | None, amplifier: float | None
) -> tuple[str | None, str | None]:
    """Return (the amplifier's words, why it has no number).

    One with no bound (the dealers add at least all the market absorbs) or at AMPLIFIER_SAID_TO
    and past it is said as "×10+", the first with its reason.
    """
    if through is None:
        return None, GAMMA_MISSING
    top = f"×{fixed_text(AMPLIFIER_SAID_TO, 0)}+"
    if amplifier is None:
        return top, RUNS_AWAY
    return (top if amplifier >= AMPLIFIER_SAID_TO else f"×{fixed_text(amplifier, 2)}"), None


def _amplifier_lean(traded: float | None, through: float | None) -> float | None:
    """Return what the gamma effect's cell is shaded by, from -1 to 1; None when not known.

    1 less the amplifier, which is `traded` over `through` (_hold): above 0 the dealers dampen
    a move, 0 where they neither dampen nor add (×1), under 0 they add to one; ×2 and past it,
    no bound included (the dollars to get through at or under half of what the market
    trades), is the full shade, -1.
    """
    if traded is None or through is None:
        return None
    return -1.0 if 2.0 * through <= traded else 1.0 - traded / through


def _amplifier_tone(amplifier: float | None) -> str:
    """Return which way the dealers turn a move at a strike whose dollars to get through are known.

    "pos": they dampen it (an amplifier under 1); "neg": they add to it (over 1, or no bound,
    `amplifier` None); "": neither, exactly 1.
    """
    if amplifier is None or amplifier > 1:
        return "neg"
    return "pos" if amplifier < 1 else ""


def strike_read(greeks: tuple[float | None, float | None], traded: float | None) -> StrikeRead:
    """Return what the headline, the story and the model read of one strike.

    `greeks`: the expiry's gamma if the price were at the strike (dollars per 1% move) and the
    strike's vanna (dollars per vol point), each on the matrix's convention; `traded`: what the
    market traded for a move there (Absorption.per_move). The dealers' trade if implied
    volatility falls one point is the vanna itself: their delta falls by it, so they buy it back.
    """
    gamma_here, vanna = greeks
    through, amplifier = _hold(traded, gamma_here)
    return {
        "to_get_through": through,
        "hold_read": _read(through, amplifier),
        "amplifier": amplifier,
        "vanna_trade": vanna,
    }


def obligation_cells(
    strike: float,
    spot: float | None,
    greeks: tuple[float | None, float | None],
    absorbed: Absorption,
    close: ByTheClose,
) -> ObligationCells:
    """Return one strike's obligation cells at the live price `spot`: its read and its words.

    `greeks`: as strike_read takes them. The dealers' trade is signed for a move through the
    strike away from the price: positive, they buy. What they must trade by the close is over
    every open expiry (`close`).
    """
    gamma_here, vanna = greeks
    traded = absorbed.per_move.get(strike)
    said = strike_read(greeks, traded)
    through, amplifier, read = said["to_get_through"], said["amplifier"], said["hold_read"]
    away = None if spot is None else (1.0 if strike >= spot else -1.0)
    against = None if gamma_here is None else gamma_here * MOVE_PCT
    hedge = None if against is None or away is None else -against * away
    decay, decay_why = _decay(strike, close)
    unwind, unwind_why = _unwind(strike, close)
    due, due_said = _due((decay, decay_why), (unwind, unwind_why))
    amplifier_text, amplifier_why = _amplifier_said(through, amplifier)
    return {
        "to_get_through": through,
        "to_get_through_text": _through_said(through),
        "to_get_through_reason": None
        if through is not None
        else NOT_TRADED
        if traded is None
        else GAMMA_MISSING,
        "hold_read": read,
        "hold_read_text": None if read is None else HOLD_READS[read],
        "price_side": None if away is None else int(away),
        "dealer_hedge": hedge,
        "dealer_hedge_text": side_text(hedge),
        "dealer_hedge_reason": None
        if hedge is not None
        else GAMMA_MISSING
        if gamma_here is None
        else NO_PRICE,
        "traded_per_move": traded,
        "traded_per_move_text": dollars_text(traded),
        "traded_per_move_reason": None if traded is not None else NOT_TRADED,
        "amplifier": amplifier,
        "amplifier_text": amplifier_text,
        "amplifier_reason": amplifier_why if traded is not None else NOT_TRADED,
        "amplifier_tone": None if read is None else _amplifier_tone(amplifier),
        "dealer_against": against,
        "dealer_against_text": signed_dollars_text(against),
        "decay_to_close": decay,
        "decay_to_close_text": side_text(decay),
        "decay_to_close_reason": decay_why,
        "expiry_unwind": unwind,
        "expiry_unwind_text": side_text(unwind),
        "expiry_unwind_reason": unwind_why,
        "vanna_trade": vanna,
        "vanna_trade_text": side_text(vanna),
        "vanna_trade_reason": None if vanna is not None else VANNA_MISSING,
        "amplifier_lean": _amplifier_lean(traded, through),
        "due_by_close": due,
        "due_by_close_text": signed_dollars_text(due),
        "due_by_close_hover": due_said,
    }


NOTHING_BY_CLOSE = "no strike of this expiry has a trade by the close that could be priced"


class LedgerLine(TypedDict):
    """One line of what must trade by a time: its name, its dollars and words, or why "-"."""

    owed_by: str
    owed: float | None
    owed_text: str | None
    owed_reason: str | None


class Summary(TypedDict):
    """The matrix's headline of obligations, over every strike of the expiry (summary)."""

    #: the dealers' and the leveraged funds' net trade by the close: positive, they buy
    by_close: float | None
    by_close_text: str | None
    by_close_reason: str | None
    #: the net's size in percent of what a session's last CLOSING_MINUTES normally trade
    by_close_share: float | None
    by_close_share_text: str | None
    #: the same as the header's card says it: "by close · 46% of last 30 min"
    by_close_share_short_text: str | None
    #: the stock the dealers traded against the day's option trades, est.: positive, bought
    option_flow: float | None
    option_flow_text: str | None
    option_flow_reason: str | None
    #: the share of the day's contracts whose side is known, in words
    option_flow_known_text: str | None
    #: the equal-weight average of its parts, each -100 (all to sell) to +100 (all to buy): the
    #: net by the close over the sum of each strike's size, and the day's option flow over the
    #: sum of each contract's
    pressure_score: float | None
    pressure_score_text: str | None
    #: each part's own score, in words
    pressure_parts_text: str
    lines: list[LedgerLine]
    #: the largest line's size, the scale the lines' bars are drawn on; None with none
    ledger_peak: float | None
    #: the nearest strike that reads Stalls above the price and below it, and that reads Runs
    stalls_text: str | None
    runs_text: str | None
    #: how far what must trade by the close carries the price (carry); None with `reach_reason`
    reach_text: str | None
    reach_reason: str | None


def _hedging_due(close: ByTheClose) -> list[float]:
    """Return each strike's amount the dealers' hedging must trade by the close, those known."""
    return [v for v in (*close.decay.values(), *close.unwind.values()) if v is not None]


def due_by_close(close: ByTheClose, funds: tuple[float | None, str | None]) -> list[float]:
    """Return every amount that must trade by the close: each strike's, and the funds'."""
    return [*_hedging_due(close), *(v for v in funds[:1] if v is not None)]


def unwind_share_by_time(close: ByTheClose) -> tuple[Sequence[float], Sequence[float]]:
    """Return when the settling expiries' unwind trades, as a share of the hedging's dollars.

    (times of the Horizon, the share of everything the dealers' hedging must trade by the
    close (push_parts) that the unwind has traded by each): ByTheClose.unwind_by_time over
    those dollars. A hedging that nets to nothing moves nothing, at any time.
    """
    times, traded = close.unwind_by_time
    whole = sum(_hedging_due(close))
    if not whole:
        return NOTHING_TIMED
    return times, [dollars / whole for dollars in traded]


def hedging_offset(close: ByTheClose) -> float:
    """Return the dollars of the dealers' hedging that trade against each other, in no net.

    The later expiries' decay trades evenly and the settling expiries' unwind on its own
    times (unwind_by_time), so one against the other is not one order of their net: the
    two sizes together less the size of their net, 0 with the two on one side or either
    nothing. Strikes of one part trade at the same times and are netted, as before.
    """
    decay = sum(v for v in close.decay.values() if v is not None)
    unwind = sum(v for v in close.unwind.values() if v is not None)
    return abs(decay) + abs(unwind) - abs(decay + unwind)


def push_parts(close: ByTheClose, funds: tuple[float | None, str | None]) -> tuple[float, float]:
    """Return the net by the close in its two parts: the dealers' hedging, and the funds' trade.

    Each the sum of its amounts that are known (due_by_close's own): 0 where nothing is due,
    as of funds that owe nothing.
    """
    return sum(_hedging_due(close)), sum(v for v in funds[:1] if v is not None)


def net_push(
    close: ByTheClose, funds: tuple[float | None, str | None]
) -> tuple[float | None, str | None]:
    """Return (the net that must trade by the close: positive, a buy; why there is none)."""
    due = due_by_close(close, funds)
    return (sum(due), None) if due else (None, close.decay_reason or NOTHING_BY_CLOSE)


def _side_said(cells: Mapping[float, StrikeRead], side: Sequence[float], word: str) -> str | None:
    """Return one side of the road in words, `side` its strikes from the price out."""
    reads = [cells[k]["hold_read"] for k in side]
    if not side:
        return None
    stop = next((i for i, read in enumerate(reads) if read != -1), None)
    if stop is None:
        return f"Runs all the way {word}."
    if stop == 0:
        return None if reads[0] is None else f"Walls from {price_text(side[0])} {word}."
    ran = f"Runs {word} to {price_text(side[stop - 1])}"
    if reads[stop] is None:
        return f"{ran}, not known past it."
    return f"{ran}, walls from {price_text(side[stop])}."


def story(
    cells: Mapping[float, StrikeRead],
    near: Sequence[float],
    spot: float | None,
    net: float | None,
) -> str | None:
    """Return the road in one line over the strikes `near` the price (ascending), or None.

    Each way from the price: the strikes that read Runs, then the first that does not (a wall:
    the dealers trade against a move there). Then which way the close pushes, from `net`.
    """
    if spot is None:
        return None
    said = [
        line
        for line in (
            _side_said(cells, [k for k in near if k >= spot], "up"),
            _side_said(cells, [k for k in reversed(near) if k < spot], "down"),
        )
        if line is not None
    ]
    if net:
        said.append(f"{'Buying' if net > 0 else 'Selling'} builds into the close.")
    return " ".join(said) if said else None


def _reach(
    cells: Mapping[float, StrikeRead], spot: float | None, net: float | None
) -> tuple[str | None, str | None]:
    """Return (how far what must trade by the close carries the price, why it is not known).

    The furthest strike, the way `net` pushes, that it carries the price through (carry); the
    first one's dollars when it does not reach it.
    """
    if spot is None or net is None:
        return None, NO_PRICE if spot is None else NOTHING_BY_CLOSE
    if net == 0:
        return "Nothing due by the close pushes the price", None
    carried = carry({k: row["to_get_through"] for k, row in cells.items()}, spot)
    side = [k for k in sorted(carried, reverse=net < 0) if (k >= spot) == (net > 0)]
    if not side or (first := carried[side[0]]) is None:
        return None, CARRY_UNKNOWN
    reached = None
    for k in side:
        dollars = carried[k]
        if dollars is None or dollars > abs(net):
            break
        reached = k
    due = f"{dollars_text(abs(net))} due by the close"
    if reached is None:
        return (
            f"{due} does not carry the price to {price_text(side[0])}, "
            f"which takes {dollars_text(first)} (est.)"
        ), None
    return f"{due} carries the price through {price_text(reached)} (est.)", None


def _nearest(cells: Mapping[float, StrikeRead], spot: float | None, read: int) -> str | None:
    """Return the nearest strike of `read` each side of the price: "above 706 · below 700".

    A side with no such strike is left out; None with neither, or with no live price.
    """
    held = sorted(k for k, row in cells.items() if row["hold_read"] == read)
    above = [k for k in held if spot is not None and k >= spot][:1]
    below = [k for k in held if spot is not None and k < spot][-1:]
    said = [
        f"{side} {strike_text(k)}" for side, ks in (("above", above), ("below", below)) for k in ks
    ]
    return " · ".join(said) if said else None


def _line(name: str, amounts: Sequence[float | None], reason: str) -> LedgerLine:
    """Return one line: the sum of the strikes' amounts that are known, or why there is none."""
    held = [v for v in amounts if v is not None]
    dollars = sum(held) if held else None
    return {
        "owed_by": name,
        "owed": dollars,
        "owed_text": side_text(dollars),
        "owed_reason": None if held else reason,
    }


def closing_dollars(
    candles: Sequence[Candle], sessions: Mapping[str, Session], now: datetime
) -> float | None:
    """Return the dollars a regular session's last CLOSING_MINUTES normally traded: the median.

    Over the newest ABSORB_SESSIONS sessions that closed by `now`, each session's bars of its
    last CLOSING_MINUTES as Schwab sent them (VOLUME at CLOSE_PRICE, est.); a session Schwab
    sent no such bar with a volume for is not counted. None with none. The median, not the
    mean: a few closes trade several times the rest (a month's last session, a quarterly
    expiration: SPY's last half hour reached 3.43 times its median on 2026-11-20, Schwab's
    30-minute candles of 2026-04-09 to 12-24), and "for data with extreme values in the tails,
    the median provides a better estimate of location than does the mean" (docs/SOURCES.md
    nist-measures-of-location).
    """
    closed = sorted(
        s.regular_hours[-1][1].timestamp()
        for s in sessions.values()
        if s.regular_hours and s.regular_hours[-1][1] <= now
    )
    totals: list[float] = []
    for close in closed[-ABSORB_SESSIONS:]:
        lo, hi = (
            bisect_left(candles, t, key=lambda c: c.bar_start_ts)
            for t in (close - 60.0 * CLOSING_MINUTES, close)
        )
        traded = [c.VOLUME * c.CLOSE_PRICE for c in candles[lo:hi] if c.VOLUME is not None]
        if traded:
            totals.append(sum(traded))
    return median(totals) if totals else None


def _share_said(
    net: float | None, closing: float | None
) -> tuple[float | None, str | None, str | None]:
    """Return (the net's size in percent of the normal closing dollars, its words, in short)."""
    if net is None or closing is None or closing <= 0:
        return None, None, None
    share = 100.0 * abs(net) / closing
    return (
        share,
        f"That is {fixed_text(share, 0)}% of what the last {CLOSING_MINUTES} minutes of a "
        f"session normally trade ({dollars_text(closing)}, the median of recent sessions).",
        f"by close · {fixed_text(share, 0)}% of last {CLOSING_MINUTES} min",
    )


#: why the day's option flow is "-"
NO_MULTIPLIER = "Schwab's chain sent no multiplier for a contract that traded this session"
NO_SIDED_TRADE = "the stream holds no option trade of the session with a side"


def _part(net: float | None, gross: float) -> float | None:
    """Return a net over its gross size, -100 to +100; None when either is not known or 0."""
    return None if net is None or gross <= 0 else 100.0 * net / gross


def _flow_said(flow: OptionFlow) -> tuple[str | None, str | None, str | None]:
    """Return the day's option flow in words: (its dollars, why "-", the share with a side)."""
    known = (
        None
        if flow.traded <= 0
        else f"side measured for {fixed_text(100.0 * flow.sided / flow.traded, 0)}%, estimated "
        f"for {fixed_text(100.0 * flow.est_sided / flow.traded, 0)}% of the session's "
        f"{count_text(flow.traded)} contracts"
    )
    if flow.hedge is None:
        return None, NO_MULTIPLIER, known
    if flow.sided <= 0:
        return None, NO_SIDED_TRADE, known
    if flow.hedge == 0:
        return "Dealers' hedges of the session's option trades net to nothing (est.)", None, known
    did = "bought" if flow.hedge > 0 else "sold"
    return (
        f"Dealers {did} {dollars_text(abs(flow.hedge))} of stock against the session's option "
        "trades (est.)",
        None,
        known,
    )


def _pressure(by_close: float | None, flow: float | None) -> tuple[float | None, str]:
    """Return the pressure score, its parts' equal-weight average, and the parts in words."""
    parts = (("by the close", by_close), ("option flow this session", flow))
    held = [v for _name, v in parts if v is not None]
    said = [f"{name} {signed_text(v, 0)}" for name, v in parts if v is not None]
    said.append(f"{len(held)} of {len(parts)} parts known, equal weight")
    return (sum(held) / len(held) if held else None), " · ".join(said)


def summary(
    cells: Mapping[float, StrikeRead],
    spot: float | None,
    close: ByTheClose,
    closing: float | None,
    flow: OptionFlow,
    funds: tuple[float | None, str | None],
) -> Summary:
    """Return the headline of obligations: `close` over every open expiry, `cells` for the reads.

    By the close the dealers trade the sum of every strike's delta decay and, of the expiries
    that settle at it, their unwind, and the leveraged funds their rebalance (`funds`: its
    dollars or why none, calc.leveraged_funds.rebalance); the net is over them all. The
    pressure score is the equal-weight average of two
    parts (docs/SOURCES.md dawes-1979, demiguel-garlappi-uppal-2009): that net over the sum of
    the strikes' sizes, and the stock the dealers traded against the day's option trades
    (`flow`, docs/SOURCES.md hu-2014) over the sum of the contracts' sizes; +100 says every
    one is a buy, and a part not known is left out and said. `closing`: closing_dollars, the
    size the net is said against.
    """
    rows = list(cells.values())
    decay = list(close.decay.values())
    unwind = list(close.unwind.values())
    due = due_by_close(close, funds)
    net = net_push(close, funds)[0]
    without = left_out_by_close(close, funds)
    reach_text, reach_reason = _reach(cells, spot, net)
    flow_text, flow_reason, flow_known = _flow_said(flow)
    hedge = flow.hedge if flow_text is not None else None
    score, parts_text = _pressure(_part(net, sum(abs(v) for v in due)), _part(hedge, flow.gross))
    share, share_text, share_short = _share_said(net, closing)
    lines = [
        _line(
            "Dealers, as later expiries' deltas decay (charm)",
            decay,
            close.decay_reason or NOTHING_BY_CLOSE,
        ),
        _line(
            "Dealers, unwinding hedges on the settling expiry",
            unwind,
            close.unwind_reason or NOTHING_BY_CLOSE,
        ),
        _line("Leveraged funds, rebalancing (est.)", [funds[0]], funds[1] or NOTHING_BY_CLOSE),
        _line(
            "If implied volatility falls 1 point (vanna)",
            [row["vanna_trade"] for row in rows],
            VANNA_MISSING,
        ),
        _line("Net by the close", due, NOTHING_BY_CLOSE),
    ]
    sizes = [abs(v) for line in lines if (v := line["owed"]) is not None]
    return {
        "by_close": net,
        "by_close_text": None
        if net is None
        else f"Nothing must trade by the close{without}"
        if net == 0
        else f"Must {'buy' if net > 0 else 'sell'} {dollars_text(abs(net))} net by the close"
        f"{without}",
        "by_close_reason": None if net is not None else NOTHING_BY_CLOSE,
        "by_close_share": share,
        "by_close_share_text": share_text,
        "by_close_share_short_text": share_short,
        "option_flow": hedge,
        "option_flow_text": flow_text,
        "option_flow_reason": flow_reason,
        "option_flow_known_text": flow_known,
        "pressure_score": score,
        "pressure_score_text": signed_text(score, 0),
        "pressure_parts_text": parts_text,
        "lines": lines,
        "ledger_peak": max(sizes) if sizes else None,
        "stalls_text": _nearest(cells, spot, 1),
        "runs_text": _nearest(cells, spot, -1),
        "reach_text": reach_text,
        "reach_reason": reach_reason,
    }
