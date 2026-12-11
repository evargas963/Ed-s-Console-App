"""What must trade at each strike if the price gets there: the Confluence matrix's obligations.

Every amount is dollars of the underlying. At a strike two things meet a move of MOVE_PCT
percent: what the dealers must trade to stay hedged (the expiry's gamma there, on the matrix's one
convention), and what the market itself traded for such a move when the price was last there
(the regular-hours one-minute bars of the newest ABSORB_SESSIONS sessions). Their sum is the
dollars it takes to get through the strike; the market's own share of it is the amplifier. By the
close the dealers must also trade what their options' deltas decay by (charm), and, of an expiry
that settles today, the whole hedge its out-of-the-money contracts still carry. Pure: every
function takes its inputs and `now` (AGENTS.md rule 11).
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TypedDict

from calc.micro_structure import Candle
from numeric_contract import dollars_text, fixed_text, price_text, signed_text
from option_contract import OptionContract
from time_et import Session, et_date

#: the move every per-move amount is stated for, in percent of the price
MOVE_PCT = 0.1
#: the sessions whose regular-hours bars say what the market traded at a price
ABSORB_SESSIONS = 20
#: at or under this amplifier the dealers trade against a move at least as much as the market
#: itself absorbs: the strike reads "Stalls"
STALLS_AT = 0.5
#: the reads of a strike, by `hold_read`: 1 the move stalls, 0 it slows, -1 it runs
HOLD_READS = {1: "Stalls", 0: "Slows", -1: "Runs"}

GAMMA_MISSING = "no priced contract gives the gamma at this price"
NOT_TRADED = f"the price has not traded at this strike in the last {ABSORB_SESSIONS} sessions' bars"
NO_PRICE = "no live price is held"
NOT_TODAY = "this expiry does not settle today"
SETTLES_TODAY = "this expiry settles today: its whole hedge is under Today's expiry"
SESSION_OVER = "today's regular session has no time left"
DELTA_MISSING = "Schwab sent no delta or open interest for a contract at this strike"
CHARM_MISSING = "the charm could not be priced at this strike"
VANNA_MISSING = "the vanna is not known at this strike"


def session_bars(
    candles: Sequence[Candle], sessions: Mapping[str, Session], now: datetime
) -> list[Candle]:
    """Return the regular-hours bars of the newest ABSORB_SESSIONS sessions begun by `now`.

    `candles` are oldest first, as the bar store holds them; `sessions` are Schwab's /markets
    answers by ET date. A session's bars are found by its open and close, as Schwab sent them.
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
            for t in (opened, closed)
        )
        bars.extend(candles[lo:hi])
    return bars


@dataclass(frozen=True)
class Absorption:
    """What the market traded per move of MOVE_PCT percent (absorption).

    `per_move`: at each strike, the dollars traded while the price was nearest it for each such
    move it made there (None: it did not trade there, or did not move); `per_move_by_bar`: every
    bar's own dollars per move, ascending, the scale a strike's dollars are ranked on.
    """

    per_move: dict[float, float | None]
    per_move_by_bar: list[float]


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


def absorption(bars: Iterable[Candle], strikes: Iterable[float]) -> Absorption:
    """Return what the market traded per move of MOVE_PCT percent, at each strike and by bar.

    A bar's dollars are its VOLUME at its CLOSE_PRICE (est.: Schwab sends no price for each
    share), its moves its HIGH_PRICE less its LOW_PRICE in MOVE_PCT percents of that close; it
    belongs to the strike nearest its close. A bar Schwab sent no volume for is read by neither.
    """
    ordered = sorted(strikes)
    dollars = dict.fromkeys(ordered, 0.0)
    moves = dict.fromkeys(ordered, 0.0)
    minutes: list[float] = []
    for bar in bars:
        if bar.VOLUME is None or bar.CLOSE_PRICE <= 0:
            continue
        traded = bar.VOLUME * bar.CLOSE_PRICE
        moved = 100.0 * (bar.HIGH_PRICE - bar.LOW_PRICE) / bar.CLOSE_PRICE / MOVE_PCT
        if moved > 0:
            minutes.append(traded / moved)
        strike = _strike_of(bar.CLOSE_PRICE, ordered)
        if strike is not None:
            dollars[strike] += traded
            moves[strike] += moved
    minutes.sort()
    return Absorption(
        {k: dollars[k] / moves[k] if moves[k] > 0 else None for k in ordered}, minutes
    )


def expiry_unwind(contracts: Iterable[OptionContract], spot: float) -> dict[float, float | None]:
    """Return, by strike, the dollars the dealers must trade by the settlement of these contracts.

    For an expiry that settles today, the price standing still: a contract's delta ends at 0 out
    of the money and at 1 (a call) or -1 (a put) in it, so the dealers' hedge moves by the
    difference from Schwab's DELTA now, on the matrix's convention (long calls, short puts).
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
        call = c.putCall == "CALL"
        held = out[c.strikePrice]
        if held is None or c.DELTA is None or c.openInterest is None or c.multiplier is None:
            out[c.strikePrice] = None
            continue
        in_the_money = spot > c.strikePrice if call else spot < c.strikePrice
        ends_at = (1.0 if call else -1.0) if in_the_money else 0.0
        side = 1.0 if call else -1.0
        change = side * c.openInterest * c.multiplier * (ends_at - c.DELTA)
        out[c.strikePrice] = held - change * spot
    return out


def side_text(dollars: float | None) -> str | None:
    """Return dollars that must trade as the screen shows them: "Buy $35.00M", "Sell $1.20B"."""
    if dollars is None:
        return None
    if dollars == 0:
        return dollars_text(0.0)
    return f"{'Buy' if dollars > 0 else 'Sell'} {dollars_text(abs(dollars))}"


class ObligationCells(TypedDict):
    """One strike's obligation cells: each its number, its words, and why it is "-"."""

    hold_score: float | None
    hold_score_text: str | None
    hold_score_reason: str | None
    hold_score_hover: str | None
    to_get_through: float | None
    to_get_through_text: str | None
    hold_read: int | None
    hold_read_text: str | None
    dealer_hedge: float | None
    dealer_hedge_text: str | None
    dealer_hedge_reason: str | None
    traded_per_move: float | None
    traded_per_move_text: str | None
    traded_per_move_reason: str | None
    amplifier: float | None
    amplifier_text: str | None
    decay_to_close: float | None
    decay_to_close_text: str | None
    decay_to_close_reason: str | None
    expiry_unwind: float | None
    expiry_unwind_text: str | None
    expiry_unwind_reason: str | None
    vanna_trade: float | None
    vanna_trade_text: str | None
    vanna_trade_reason: str | None


@dataclass(frozen=True)
class ByTheClose:
    """What decides a row's by-the-close cells (obligation_cells).

    `days_left`: the calendar days from now to today's regular close (None: no session today, or
    it has closed); `unwind`: for an expiry that settles today, each strike's expiry_unwind;
    None for any other expiry.
    """

    days_left: float | None
    unwind: Mapping[float, float | None] | None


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
SCALED = ("to_get_through", "dealer_hedge", "traded_per_move", "decay_to_close", "expiry_unwind")
#: the scales that are fixed: a score is of 100; an amplifier shades by its distance from 1
FIXED_PEAKS = {"hold_score": 100.0, "hold_read": 1.0}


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
    the market absorbs, and the dollars to get through are then 0.
    """
    if traded is None or gamma_here is None:
        return None, None
    through = traded + gamma_here * MOVE_PCT
    if through <= 0:
        return 0.0, None
    return through, traded / through


def _read(through: float | None, amplifier: float | None) -> int | None:
    """Return a strike's read (HOLD_READS' key); None when the dollars to get through are not."""
    if through is None:
        return None
    if amplifier is None or amplifier > 1:
        return -1
    return 1 if amplifier <= STALLS_AT else 0


def _score(through: float | None, minutes: list[float]) -> float | None:
    """Return the share of the bars' own dollars per move under `through`, 0 to 100; or None."""
    if through is None or not minutes:
        return None
    return 100.0 * bisect_left(minutes, through) / len(minutes)


def _decay(
    strike: float, charm: float | None, spot: float | None, close: ByTheClose
) -> tuple[float | None, str | None, float | None, str | None]:
    """Return a strike's (decay to the close, why not, today's expiry unwind, why not).

    The decay is the dealers' trade against their options' delta decay to today's close: the
    strike's net charm (delta-shares a day, calls less puts) over the days left, at the price;
    an expiry that settles today reads its whole unwind instead (expiry_unwind).
    """
    if close.unwind is not None:
        unwind = close.unwind.get(strike)
        return None, SETTLES_TODAY, unwind, None if unwind is not None else DELTA_MISSING
    if close.days_left is None:
        return None, SESSION_OVER, None, NOT_TODAY
    if charm is None or spot is None:
        return None, CHARM_MISSING if spot is not None else NO_PRICE, None, NOT_TODAY
    return -charm * close.days_left * spot, None, None, NOT_TODAY


def obligation_cells(
    strike: float,
    spot: float | None,
    greeks: tuple[float | None, float | None, float | None],
    absorbed: Absorption,
    close: ByTheClose,
) -> ObligationCells:
    """Return one strike's obligation cells at the live price `spot`.

    `greeks`: the expiry's gamma if the price were at the strike (dollars per 1% move), the
    strike's net charm (delta-shares a day) and its vanna (dollars per vol point), each on the
    matrix's convention. The dealers' trade is signed for a move through the strike away from
    the price: positive, they buy. Their trade if implied volatility falls one point is the
    vanna itself: their delta falls by it, so they buy it back.
    """
    gamma_here, charm, vanna = greeks
    traded = absorbed.per_move.get(strike)
    through, amplifier = _hold(traded, gamma_here)
    score = _score(through, absorbed.per_move_by_bar)
    read = _read(through, amplifier)
    away = None if spot is None else (1.0 if strike >= spot else -1.0)
    hedge = None if gamma_here is None or away is None else -gamma_here * MOVE_PCT * away
    decay, decay_why, unwind, unwind_why = _decay(strike, charm, spot, close)
    return {
        "hold_score": score,
        "hold_score_text": fixed_text(score, 0),
        "hold_score_reason": None
        if score is not None
        else NOT_TRADED
        if traded is None
        else GAMMA_MISSING,
        "hold_score_hover": None
        if score is None or through is None
        else (
            f"{dollars_text(through)} to move the price {MOVE_PCT}% through this strike: more "
            f"than {fixed_text(score, 0)}% of the regular-hours minutes of the last "
            f"{ABSORB_SESSIONS} sessions traded for such a move. est."
        ),
        "to_get_through": through,
        "to_get_through_text": dollars_text(through),
        "hold_read": read,
        "hold_read_text": None if read is None else HOLD_READS[read],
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
        "amplifier_text": None if amplifier is None else f"×{fixed_text(amplifier, 1)}",
        "decay_to_close": decay,
        "decay_to_close_text": side_text(decay),
        "decay_to_close_reason": decay_why,
        "expiry_unwind": unwind,
        "expiry_unwind_text": side_text(unwind),
        "expiry_unwind_reason": unwind_why,
        "vanna_trade": vanna,
        "vanna_trade_text": side_text(vanna),
        "vanna_trade_reason": None if vanna is not None else VANNA_MISSING,
    }


LEVERAGED_FUNDS_MISSING = "no source of the leveraged funds' assets is chosen yet"
NOTHING_BY_CLOSE = "no strike of this expiry has a trade by the close that could be priced"


class LedgerLine(TypedDict):
    """One line of what must trade by a time: its name, its dollars and words, or why "-"."""

    owed_by: str
    owed: float | None
    owed_text: str | None
    owed_reason: str | None


class Summary(TypedDict):
    """The matrix's headline of obligations, over every strike of the expiry (summary)."""

    #: the dealers' net trade by the close, the price standing still: positive, they buy
    by_close: float | None
    by_close_text: str | None
    by_close_reason: str | None
    #: the net over the sum of each strike's size, -100 (all to sell) to +100 (all to buy)
    pressure_score: float | None
    pressure_score_text: str | None
    lines: list[LedgerLine]
    #: the largest line's size, the scale the lines' bars are drawn on; None with none
    ledger_peak: float | None
    #: the nearest strike that reads Stalls above the price and below it, and that reads Runs
    stalls_text: str | None
    runs_text: str | None


def _nearest(cells: Mapping[float, ObligationCells], spot: float | None, read: int) -> str | None:
    """Return the nearest strike of `read` each side of the price: "above 706.00 · below 700.00".

    A side with no such strike is left out; None with neither, or with no live price.
    """
    held = sorted(k for k, row in cells.items() if row["hold_read"] == read)
    above = [k for k in held if spot is not None and k >= spot][:1]
    below = [k for k in held if spot is not None and k < spot][-1:]
    said = [
        f"{side} {price_text(k)}" for side, ks in (("above", above), ("below", below)) for k in ks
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


def summary(cells: Mapping[float, ObligationCells], spot: float | None) -> Summary:
    """Return the headline of obligations over `cells`, every strike of the expiry.

    By the close the dealers trade the sum of each strike's delta decay and, of an expiry that
    settles today, its unwind; the pressure score is that net over the sum of the strikes' sizes,
    so +100 says every strike's trade is a buy. The leveraged funds' rebalance reads "-" until a
    source of their assets is chosen (the operator's decision).
    """
    rows = list(cells.values())
    decay = [row["decay_to_close"] for row in rows]
    unwind = [row["expiry_unwind"] for row in rows]
    first = rows[0] if rows else None
    due = [v for v in (*decay, *unwind) if v is not None]
    net = sum(due) if due else None
    gross = sum(abs(v) for v in due)
    score = None if net is None or gross <= 0 else 100.0 * net / gross
    lines = [
        _line(
            "Dealers, as option deltas decay (charm)",
            decay,
            (first and first["decay_to_close_reason"]) or NOTHING_BY_CLOSE,
        ),
        _line(
            "Dealers, unwinding hedges on today's expiry",
            unwind,
            (first and first["expiry_unwind_reason"]) or NOTHING_BY_CLOSE,
        ),
        _line("Leveraged funds, rebalancing", [], LEVERAGED_FUNDS_MISSING),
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
        else "Nothing must trade by the close"
        if net == 0
        else f"Must {'buy' if net > 0 else 'sell'} {dollars_text(abs(net))} net by the close",
        "by_close_reason": None if net is not None else NOTHING_BY_CLOSE,
        "pressure_score": score,
        "pressure_score_text": signed_text(score, 0),
        "lines": lines,
        "ledger_peak": max(sizes) if sizes else None,
        "stalls_text": _nearest(cells, spot, 1),
        "runs_text": _nearest(cells, spot, -1),
    }
