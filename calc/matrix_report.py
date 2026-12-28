"""The matrix's calls marked against what the price did: the end-of-day report's numbers.

Pure: each function takes the calls as the matrix made them (CallSheet, one a quarter hour, as
the Recorder keeps them), the ticker's 1-minute bars of the session and the session's hours. A
call is judged only once its window has passed, on the bars wholly inside it, and one the
bars cannot tell is undetermined: counted, never scored (window_touch). The matrix is judged
against the plain odds by the Brier score (docs/SOURCES.md brier-1950): the mean squared
distance between the odds said and what happened, 0 perfect, lower better. It grades forward
only: nothing here reads a day before its calls were made (operator, message 282).
"""

from __future__ import annotations

import math
import statistics
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, NotRequired, TypedDict

from calc.dealer_position import (
    ESTIMATED_RIGHT_PCT,
    MEASURED_RIGHT_PCT,
    PositionCheck,
    PositionMark,
    SideTrust,
    side_gain,
)
from calc.level_read import ReadFollowed, ReadsDay, reads_day
from calc.leveraged_funds import FundCheck, FundMark, FundTrust, fund_gain
from calc.micro_structure import Candle
from calc.obligations import (
    AMPLIFIER_SAID_TO,
    CLOSING_MINUTES,
    DEALERS,
    FAMILIES,
    HOUR_SEC,
    INTO_UP,
    LEVERAGED_FUNDS,
    NEAR_MINUTES,
    REALIZED,
    TRADE_AGED_SEC,
    FamilyPoints,
)
from numeric_contract import count_noun_text

#: seconds a 1-minute bar covers
MINUTE_SEC = 60.0
DAY_SEC = 86400.0
#: seconds a call for the next NEAR_MINUTES runs
NEAR_SEC = NEAR_MINUTES * 60.0
#: the session's last minutes the net by the close is said against, in seconds
CLOSING_SEC = CLOSING_MINUTES * 60.0
#: seconds before the close of the call the report shows strike by strike, and of the lean it
#: judges (1:00 PM CT on a full day); the into-the-close line is judged one HOUR_SEC before it
BY_STRIKE_SEC = 2 * HOUR_SEC
#: seconds after a window's end before it is judged: Schwab sends a minute's bar once it ends
BAR_LAG_SEC = 120.0
#: seconds from the open of the first hour, whose calls the tweak list tests on their own
FIRST_HOUR_SEC = HOUR_SEC
#: the odds of a hold from which the matrix says a touched strike holds
HOLDS_FROM = 50.0
#: the width of a said-against-happened dot's group, in points of the odds said
BIN_POINTS = 10.0
#: the full days a line of the tweak list needs before its average can ask for action
#: (docs/decisions.md, the report card's alarm)
ACT_FROM_DAYS = 20
#: Student's t for 95% limits of the mean of ACT_FROM_DAYS values, 19 degrees of freedom
#: (docs/SOURCES.md nist-mean-confidence-limits); it falls as days are added (1.984 at 100), so
#: the limits of a longer record are a little wide, never narrow
STUDENT_T = 2.093
#: a move's average size over its standard deviation, for a normal variable: E|X - μ| = σ√(2/π)
#: (docs/SOURCES.md normal-mean-absolute-deviation). A move the odds priced right reads it on
#: average over the move expected, ≈ 0.798, not 1
MEAN_ABS_MOVE = math.sqrt(2.0 / math.pi)
#: the one-sided level of the exact sign test a grade of Working or Failing must pass
#: (docs/decisions.md, the matrix's grade: 5 of 5, 7 of 8, 8 of 9, 9 of 10, 15 of 20)
SIGN_TEST_LEVEL = 0.05


#: the StrikeCall fields of one window: the matrix's odds of a touch in it, the plain odds,
#: and each family's points on the matrix's
Odds = tuple[
    Literal["touch_near", "touch_close"],
    Literal["touch_near_baseline", "touch_baseline"],
    Literal["touch_near_parts", "touch_close_parts"],
]


class LastRow(TypedDict):
    """A strike's cells that stop with the session, as a call said them: its last values.

    The odds of a touch in the next NEAR_MINUTES and the contracts bought less sold, measured
    and with the estimate, each as the page draws it. They stand, marked not live with the
    call's time, while no regular session is open (AGENTS rule 5).
    """

    touch_near: float | None
    touch_near_text: str | None
    bought_sold: float | None
    bought_sold_text: str | None
    bought_sold_from_pct: float | None
    bought_sold_width_pct: float | None
    bought_sold_est: float | None
    bought_sold_est_text: str | None
    bought_sold_est_from_pct: float | None
    bought_sold_est_width_pct: float | None


class LastNow(TypedDict):
    """The Now panel's and the into-the-close line's cells that stop with the session (LastRow).

    The order flow imbalance, the price's response and the leveraged funds' trade by the close.
    """

    quote_flow: float | None
    quote_flow_text: str | None
    quote_flow_from_pct: float | None
    quote_flow_width_pct: float | None
    price_response: float | None
    price_response_text: str | None
    into_funds_said: str | None
    into_funds_text: str | None
    into_funds_tone: str
    #: the funds' trade against the index future's normal close; a call before 2026-12-25
    #: holds neither
    into_funds_share: NotRequired[float | None]
    into_funds_share_text: NotRequired[str | None]
    #: the day's move over the opening one; a call recorded before 2026-12-26 has none
    day_move_ratio: NotRequired[float | None]
    day_move_ratio_text: NotRequired[str | None]
    opening_straddle_said: NotRequired[str | None]


class StrikeCall(TypedDict):
    """One strike's odds as the matrix said them at a call (calc.obligations.touch_scores).

    `last_row`: its cells that stop with the session; a call recorded before 2026-12-14 has none.
    `hold_beyond`: the price its hold was said against (calc.obligations.hold_beyond); a call
    recorded before that rule (Ed, 2026-12-14) has none, and its hold was said against the next
    strike out.
    """

    strikePrice: float
    touch_close: float | None
    touch_near: float | None
    touch_baseline: float | None
    touch_near_baseline: float | None
    #: experimental: the odds within the near window on the run with the order flow's push
    #: (calc.obligations.touch_scores); a call before 2026-12-27 holds none
    touch_near_pressed: NotRequired[float | None]
    #: each family's points on the two odds of a touch (calc.obligations.touch_scores): what
    #: its forward grade is read from (family_days). Kept from 2026-12-28: an earlier call
    #: holds none
    touch_near_parts: NotRequired[FamilyPoints]
    touch_close_parts: NotRequired[FamilyPoints]
    hold_if_touched: float | None
    hold_beyond: NotRequired[float | None]
    hold_read: int | None
    hold_read_text: str | None
    last_row: NotRequired[LastRow]


class NextExpiryCall(TypedDict):
    """The strikes of the expiry after a call's own, as the matrix said them at the same instant.

    Kept when the call's expiry settles that day: once the session is over the page reads this
    expiry, and its strikes' last values are these (LastRow), never the settled expiry's.
    """

    expirationDate: str
    strike_calls: list[StrikeCall]


class CallSheet(TypedDict):
    """What the matrix said of one ticker at one instant: the record of a call.

    `call_ts`: the instant it was said; `LAST_PRICE`: Schwab's, the price it was said at;
    `amplifier`: the one at the strike nearest the price; `into_verdict_way`: INTO_UP, INTO_DOWN or
    None, the into-the-close line's side; `strike_calls`: each shown strike's odds.
    """

    call_ts: float
    expirationDate: str
    LAST_PRICE: float
    lean_up: float | None
    drift_dollars: float | None
    move_left: float | None
    amplifier: float | None
    into_verdict_way: str | None
    #: the net dollars that must trade by the close (bought positive) and their share of a
    #: normal close; a call before 2026-12-25 holds neither
    by_close: NotRequired[float | None]
    by_close_share: NotRequired[float | None]
    strike_calls: list[StrikeCall]
    #: what issued the call, kept from 2026-12-26 (an earlier call holds none): Schwab's time
    #: of the trade LAST_PRICE is, in milliseconds (None when Schwab sent none); the seconds
    #: from the call to the regular close; the model's version (calc.read_model
    #: MODEL_VERSION: the plain odds are the same run on the smile alone); the commit of the
    #: program; and why each input the model reads was missing or partial, none when whole
    TRADE_TIME_MILLIS: NotRequired[float | None]
    horizon_sec: NotRequired[float]
    model_version: NotRequired[str]
    program_commit: NotRequired[str | None]
    inputs_missing: NotRequired[list[str]]
    #: the odds, in percent, that the price NEAR_SEC after the call is above LAST_PRICE
    #: (calc.obligations.ahead), None when none was said; a call before 2026-12-27 holds none
    lean_near_up: NotRequired[float | None]
    #: the near window the call's near odds run over, kept from 2026-12-27 (an earlier call
    #: holds none, and its window is NEAR_SEC from the call): its seconds, under NEAR_SEC
    #: inside the session's last NEAR_SEC, and the instant it ends, epoch seconds (the close
    #: itself then). A call is its issue time and this endpoint: a later one is another call
    near_seconds: NotRequired[float | None]
    near_end_ts: NotRequired[float | None]
    #: experimental, beside the model: the order flow's push in dollars a share
    #: (calc.quote_flow.flow_push; 0 is calculated, None not available, with why) and the
    #: odds of up at the near window's end on the run with it; None while no push is known
    flow_push: NotRequired[float | None]
    flow_push_reason: NotRequired[str | None]
    lean_near_pressed_up: NotRequired[float | None]
    #: the options' own odds of the same two directions, on the smile alone
    #: (calc.obligations.Ahead): the baseline each call is judged against. Kept from
    #: 2026-12-28: an earlier call holds none
    lean_priced_up: NotRequired[float | None]
    lean_near_priced_up: NotRequired[float | None]
    #: "without funds" when the model ran without the leveraged funds, their trade not known
    #: (calc.obligations.without_said); None when they were a family of it. Kept from
    #: 2026-12-28: an earlier call holds none
    lean_without_said: NotRequired[str | None]
    #: each family's points on the near odds of up (calc.obligations.ahead): what its forward
    #: grade is read from (family_days). Kept from 2026-12-28: an earlier call holds none
    lean_near_parts: NotRequired[FamilyPoints]
    #: the strike the model said is touched first of the two beside the price's own, the one
    #: that proves it wrong, the odds said and the options' own odds of the same strike first
    #: (calc.obligations.target); each None when no such call was said. Kept from 2026-12-28:
    #: an earlier call holds none
    target_strike: NotRequired[float | None]
    wrong_if_strike: NotRequired[float | None]
    target_odds: NotRequired[float | None]
    target_priced_odds: NotRequired[float | None]
    #: the Now panel's cells that stop with the session; an earlier call has none
    last_now: NotRequired[LastNow]
    #: the next expiry's strikes, kept when the call's own expiry settles that day
    next_expiry: NotRequired[NextExpiryCall]


@dataclass(frozen=True)
class Hours:
    """A regular session's open and close and the instant the bars are read to, epoch seconds."""

    opened: float
    closed: float
    judged_to: float

    def over(self, end: float) -> bool:
        """Return whether a window ending at `end` can be judged: its last bar has come."""
        return end + BAR_LAG_SEC <= self.judged_to

    @property
    def day_over(self) -> bool:
        """Return whether the session can be judged to its close."""
        return self.over(self.closed)


def session_hours(regular_hours: Sequence[tuple[datetime, datetime]], now: float) -> Hours | None:
    """Return a session's hours read to `now`, from Schwab's regular hours for it; None with none.

    `regular_hours`: Schwab's /markets regular session of the date, each part's start and end
    (time_et.Session.regular_hours): the first part's start to the last part's end.
    """
    if not regular_hours:
        return None
    return Hours(regular_hours[0][0].timestamp(), regular_hours[-1][1].timestamp(), now)


@dataclass(frozen=True)
class Judged:
    """One call of the odds of a touch against what happened.

    `said_odds`, `plain_odds`: the matrix's odds and the plain odds, in percent; `touch_ts`:
    the start of the first bar that traded at the strike in the window, None when none did;
    `family_points`: each family's points on the matrix's odds, None when the call held none.
    """

    call_ts: float
    strikePrice: float
    said_odds: float
    plain_odds: float
    touch_ts: float | None
    family_points: FamilyPoints | None = None

    @property
    def happened(self) -> bool:
        """Return whether the price traded at the strike in the window."""
        return self.touch_ts is not None

    def error(self, odds: float) -> float:
        """Return the squared distance of `odds` (percent) from what happened: 0 to 1."""
        return (odds / 100.0 - float(self.happened)) ** 2


def _between(bars: Sequence[Candle], start: float, end: float) -> Sequence[Candle]:
    """Return the bars of `bars` (oldest first) that begin at or after `start` and before `end`."""
    lo, hi = (bisect_left(bars, t, key=lambda b: b.bar_start_ts) for t in (start, end))
    return bars[lo:hi]


def first_touch(strike: float, spot: float, bars: Iterable[Candle]) -> float | None:
    """Return the start of the first of `bars` that traded at `strike`; None when none did.

    A strike at or above `spot`, the price the call was made at, is touched by a bar's high;
    one below it by a bar's low.
    """
    for bar in bars:
        if strike <= bar.HIGH_PRICE if strike >= spot else strike >= bar.LOW_PRICE:
            return bar.bar_start_ts
    return None


#: the StrikeCall fields of the matrix's odds and of the plain odds: within NEAR_SEC, by the close
NEAR_ODDS: Odds = ("touch_near", "touch_near_baseline", "touch_near_parts")
CLOSE_ODDS: Odds = ("touch_close", "touch_baseline", "touch_close_parts")


def _edge_clear(strike: float, spot: float, bars: Sequence[Candle], minute: float) -> bool:
    """Return whether the bar that begins at `minute` is held and did not trade at `strike`."""
    i = bisect_left(bars, minute, key=lambda b: b.bar_start_ts)
    held = i < len(bars) and bars[i].bar_start_ts == minute
    return held and first_touch(strike, spot, bars[i : i + 1]) is None


def window_touch(
    strike: float, spot: float, bars: Sequence[Candle], window: tuple[float, float]
) -> tuple[bool, float | None]:
    """Return (whether the bars tell what happened, the first touch) of `strike` in `window`.

    `window`: its start and end, epoch seconds; a touch counts only inside it (operator
    2026-12-26). A bar wholly inside that traded at the strike is a touch, at its start. No
    touch is told only when every minute wholly inside has its bar and neither bar that
    straddles an end traded at the strike: one that did holds a touch that may lie on either
    side of the end, and a minute not held may hold one; both are undetermined, (False, None).
    """
    start, end = window
    first = math.ceil(start / MINUTE_SEC) * MINUTE_SEC
    last = math.floor(end / MINUTE_SEC) * MINUTE_SEC
    inside = _between(bars, first, last)
    at = first_touch(strike, spot, inside)
    if at is not None:
        return True, at
    edges = [m for m, cut in ((first - MINUTE_SEC, start < first), (last, last < end)) if cut]
    whole = len(inside) == round((last - first) / MINUTE_SEC)
    return whole and all(_edge_clear(strike, spot, bars, m) for m in edges), None


def _judged(
    sheet: CallSheet, odds: Odds, bars: Sequence[Candle], end: float
) -> tuple[list[Judged], int]:
    """Return (`sheet`'s calls of a touch before `end` judged on `bars`, those undetermined).

    Each strike that said both odds. `odds`: the StrikeCall fields of the matrix's odds, of
    the plain odds and of each family's points for that window. A call the bars cannot tell
    (window_touch) is counted, never judged.
    """
    calls: list[StrikeCall] = sheet["strike_calls"]
    judged: list[Judged] = []
    unknown = 0
    for call in calls:
        said, plain = call.get(odds[0]), call[odds[1]]
        if said is None or plain is None:
            continue
        told, at = window_touch(
            call["strikePrice"], sheet["LAST_PRICE"], bars, (sheet["call_ts"], end)
        )
        if told:
            judged.append(
                Judged(sheet["call_ts"], call["strikePrice"], said, plain, at, call.get(odds[2]))
            )
        else:
            unknown += 1
    return judged, unknown


def closing_call(sheet: CallSheet) -> bool:
    """Return whether `sheet`'s near window is the time left to the close, under NEAR_SEC."""
    left = sheet.get("near_seconds")
    return left is not None and left < NEAR_SEC


def near_end(sheet: CallSheet) -> float:
    """Return the instant `sheet`'s near window ends: its own, or NEAR_SEC from the call."""
    end = sheet.get("near_end_ts")
    return sheet["call_ts"] + NEAR_SEC if end is None else end


def near_read(sheets: Iterable[CallSheet], hours: Hours) -> list[CallSheet]:
    """Return the sheets whose window of NEAR_SEC has passed, oldest first: those read for it.

    A call of the time left to the close (closing_call) is none of them: it is graded with
    its like (closing_read). Nor is one whose NEAR_SEC run past the close (a call recorded
    before 2026-12-26 said odds for the minutes left: never judged as NEAR_SEC).
    """
    return [
        sheet
        for sheet in sheets
        if not closing_call(sheet)
        and near_end(sheet) <= hours.closed
        and hours.over(near_end(sheet))
    ]


def closing_read(sheets: Iterable[CallSheet], hours: Hours) -> list[CallSheet]:
    """Return the calls of the time left to the close, once that close can be judged."""
    return [sheet for sheet in sheets if closing_call(sheet) and hours.over(near_end(sheet))]


#: which of a session's sheets a grade of the near window reads: near_read or closing_read
NearRead = Callable[[Iterable[CallSheet], Hours], list[CallSheet]]


def judged_near(
    sheets: Iterable[CallSheet],
    bars: Sequence[Candle],
    hours: Hours,
    read: NearRead = near_read,
) -> tuple[list[Judged], int]:
    """Return (each call of a touch within its near window, once passed, the undetermined)."""
    told = [_judged(sheet, NEAR_ODDS, bars, near_end(sheet)) for sheet in read(sheets, hours)]
    return [j for judged, _ in told for j in judged], sum(unknown for _, unknown in told)


def no_funds_calls(sheets: Iterable[CallSheet]) -> list[CallSheet]:
    """Return the sheets whose model ran without the leveraged funds (lean_without_said).

    Graded as a group of their own beside every call, so a record of the model with a family
    out is never read as the whole model's. A call kept before the field holds none and is
    in no such group.
    """
    return [sheet for sheet in sheets if sheet.get("lean_without_said") is not None]


def pressed_calls(sheets: Iterable[CallSheet]) -> list[CallSheet]:
    """Return the pressure-adjusted forecast of each sheet that made one, as a call of its own.

    The same call (its time, price, endpoint and plain odds) with the odds of the run that
    reads the order flow's push in the model's place, so the one grader grades both and the
    two are compared call for call. Experimental: never summed with the model's.
    """
    out: list[CallSheet] = []
    for sheet in sheets:
        up = sheet.get("lean_near_pressed_up")
        if up is None:
            continue
        calls: list[StrikeCall] = [
            {**call, "touch_near": call.get("touch_near_pressed")} for call in sheet["strike_calls"]
        ]
        out.append({**sheet, "lean_near_up": up, "strike_calls": calls})
    return out


def minutely(sheets: Iterable[CallSheet]) -> list[CallSheet]:
    """Return the first of `sheets` (oldest first) said in each minute of the clock.

    The calls of the time left to the close that are graded: one a minute, so each minute
    left is read once however many forecasts a page was sent in it.
    """
    first: dict[float, CallSheet] = {}
    for sheet in sheets:
        first.setdefault(sheet["call_ts"] // MINUTE_SEC, sheet)
    return list(first.values())


#: where the price was at an instant against the price a call was said at, by the latest trade
#: at or before that instant (_near_way): a side, a tie, a trade older then than
#: TRADE_AGED_SEC (stale), or no trade held (missing)
ENDED_UP, ENDED_DOWN, ENDED_TIED = "up", "down", "tied"
ENDED_STALE, ENDED_MISSING = "stale", "missing"
#: a call whose window ends at the session's close: its direction is the official close's to
#: settle (guidelines v1.1), Schwab's CLOSE_PRICE of the next morning once it is verified
#: (verified_close, settled). Until then the call is kept with the last trade as a candidate
#: and never scored by it; one not verified CLOSE_VERIFY_DAYS after its session is
#: undetermined (operator 2026-12-27)
ENDED_PENDING = "pending"
ENDED_UNDETERMINED = "undetermined"
CLOSE_VERIFY_DAYS = 30
#: the calls of a direction to the close, by name (CloseWay.way_call)
WAY_LEAN, WAY_INTO, WAY_NET = "Lean", "Into the close", "Net by the close"


@dataclass(frozen=True)
class DayTrades:
    """A ticker's trades of one ET day as Schwab timed them, oldest first by that time.

    `trade_times_ms`: Schwab's TRADE_TIME_MILLIS of each; `trade_prices`: its LAST_PRICE, as
    sent. An index's are the values Schwab sent of it and their times, under the same fields.
    """

    trade_times_ms: Sequence[float]
    trade_prices: Sequence[float]


#: no trade held: a day the program holds no message of
NO_TRADES = DayTrades((), ())


class NearWay(TypedDict):
    """One call of the direction at the end of its NEAR_SEC against where the price was then.

    `LAST_PRICE`: Schwab's, the price the call was said at; `lean_near_up`: the odds said, in
    percent, that the price is then above it; `ended`: one of ENDED_UP, ENDED_DOWN,
    ENDED_TIED, ENDED_STALE, ENDED_MISSING, ENDED_PENDING; `ended_price`, `ended_trade_ms`:
    the latest trade
    at or before the end, Schwab's price and time of it (None with none held); `ended_age_sec`:
    how old that trade was at the end, a stale one's too. Kept with the session's mark as
    graded (DayMark). `lean_near_priced_up`: the options' own odds of the same call
    (CallSheet), None when it held none; absent in a call graded before 2026-12-28, as are
    `lean_near_parts`, each family's points on the odds said. `CLOSE_PRICE`: Schwab's, the
    verified official close that told a call that waited for it (settled); absent in every
    other, and in the record, which keeps the call as it was graded.
    """

    call_ts: float
    LAST_PRICE: float
    lean_near_up: float
    lean_near_priced_up: NotRequired[float | None]
    lean_near_parts: NotRequired[FamilyPoints]
    ended: str
    ended_price: float | None
    ended_trade_ms: float | None
    ended_age_sec: float | None
    CLOSE_PRICE: NotRequired[float]


def close_lapsed(call_ts: float, now: float) -> bool:
    """Return whether a call said at `call_ts`, pending the official close, is past its deadline.

    CLOSE_VERIFY_DAYS calendar days after it was said (operator 2026-12-27).
    """
    return now - call_ts > CLOSE_VERIFY_DAYS * DAY_SEC


def close_outcome(way: NearWay, now: float) -> str:
    """Return how `way` ended as it stands at `now`: a pending one lapses to undetermined.

    A call that waits for the official close (ENDED_PENDING) and is still not verified
    CLOSE_VERIFY_DAYS calendar days after it was said is ENDED_UNDETERMINED; any other is
    as it ended. The record keeps the call as it was graded: the lapse is told from its
    time, so one verified later is read as verified.
    """
    lapsed = way["ended"] == ENDED_PENDING and close_lapsed(way["call_ts"], now)
    return ENDED_UNDETERMINED if lapsed else way["ended"]


def settled(way: NearWay, close: float | None) -> NearWay:
    """Return `way` as the session's verified official `close` settles it.

    A call that waits for the close (ENDED_PENDING) is told by it: above the call's price
    up, below it down, at it a tie, with the close kept beside it (`CLOSE_PRICE`). Every
    other call, and every call while no close is verified (None), is as it was graded.
    """
    if close is None or way["ended"] != ENDED_PENDING:
        return way
    spot = way["LAST_PRICE"]
    ended = ENDED_UP if close > spot else ENDED_DOWN if close < spot else ENDED_TIED
    return {**way, "ended": ended, "CLOSE_PRICE": close}


def closed_right(said_up: bool, moved: float) -> bool | None:
    """Return whether a call's side is the side the price `moved` to the official close.

    None at the call's own price: a tie is counted and never scored, as at 15 minutes.
    """
    return None if moved == 0 else (moved > 0) == said_up


def lapsed_ways(ways: Iterable[NearWay], now: float) -> int:
    """Return how many of `ways` are undetermined at `now` (close_outcome)."""
    return sum(close_outcome(way, now) == ENDED_UNDETERMINED for way in ways)


def way_judged(way: NearWay) -> bool:
    """Return whether a trade tells a side: a tie, a stale end and no trade are not scored."""
    return way["ended"] in (ENDED_UP, ENDED_DOWN)


def way_right(way: NearWay) -> bool:
    """Return whether the heavier side said is the side the price ended; even is neither."""
    up = way["lean_near_up"]
    return way_judged(way) and up != HOLDS_FROM and (up > HOLDS_FROM) == (way["ended"] == ENDED_UP)


def way_squared_error(way: NearWay) -> float:
    """Return the squared error of the odds said of up against what happened: 1 up, 0 down."""
    return (way["lean_near_up"] / 100.0 - (way["ended"] == ENDED_UP)) ** 2


def priced_squared_errors(judged: Sequence[NearWay]) -> float | None:
    """Return the options' own odds' squared errors summed over the `judged` calls.

    The baseline of the same calls: what the smile alone said of up against what happened.
    None unless every one of them holds those odds, and with none judged: a sum over some
    of the calls is not the baseline of all of them.
    """
    priced = [up for way in judged if (up := way.get("lean_near_priced_up")) is not None]
    if not judged or len(priced) != len(judged):
        return None
    return sum(
        (up / 100.0 - (way["ended"] == ENDED_UP)) ** 2
        for up, way in zip(priced, judged, strict=True)
    )


def near_ways(
    sheets: Iterable[CallSheet], trades: DayTrades, hours: Hours, read: NearRead = near_read
) -> list[NearWay]:
    """Return each call of the direction at the end of its near window, once passed.

    Of the sheets `read` for it (near_read, closing_read) that said one, against the latest
    trade at or before the window's end (_near_way), from the price the call was said at.
    """
    return [
        _near_way(sheet, up, trades, hours.closed)
        for sheet in read(sheets, hours)
        if (up := sheet.get("lean_near_up")) is not None
    ]


def _near_way(sheet: CallSheet, up: float, trades: DayTrades, closed: float) -> NearWay:
    """Return `sheet`'s call of `up` with where the price was at its near window's end.

    By the latest trade Schwab timed at or before that instant, never a bar: a minute's bar
    holds trades after the instant too. That trade above the call's price is up, below it
    down, at it a tie. One older than TRADE_AGED_SEC at the end is not the price then (the
    feed was silent, or the stock did not trade): stale, kept with its price, time and age.
    With no trade of the day at or before the end: missing. A tie, a stale end and a
    missing one are counted and never scored. A window that ends at the close (`closed`) is
    pending (ENDED_PENDING), with a trade held or none: that trade is kept as the candidate
    and tells no side.
    """
    called, spot = sheet["call_ts"], sheet["LAST_PRICE"]
    end = near_end(sheet)
    i = bisect_right(trades.trade_times_ms, end * 1000.0)
    pending = end >= closed
    said: NearWay = {
        "call_ts": called,
        "LAST_PRICE": spot,
        "lean_near_up": up,
        "ended": ENDED_PENDING if pending else ENDED_MISSING,
        "ended_price": None,
        "ended_trade_ms": None,
        "ended_age_sec": None,
    }
    if "lean_near_priced_up" in sheet:
        said["lean_near_priced_up"] = sheet["lean_near_priced_up"]
    if "lean_near_parts" in sheet:
        said["lean_near_parts"] = sheet["lean_near_parts"]
    if not i:
        return said
    at_ms, price = trades.trade_times_ms[i - 1], trades.trade_prices[i - 1]
    if pending:
        ended = ENDED_PENDING
    elif end - at_ms / 1000.0 > TRADE_AGED_SEC:
        ended = ENDED_STALE
    else:
        ended = ENDED_UP if price > spot else ENDED_DOWN if price < spot else ENDED_TIED
    return {
        **said,
        "ended": ended,
        "ended_price": price,
        "ended_trade_ms": at_ms,
        "ended_age_sec": end - at_ms / 1000.0,
    }


class NearWayDay(TypedDict):
    """A session's calls of the direction at the end of NEAR_SEC, summed (near_way_day).

    `ways_said`: the calls the session made, a window not yet over among them; `ways_marked`:
    those a trade tells up or down; `ways_right`: of them, those whose heavier side was the
    side the price ended; `ways_squared_error`: their squared errors summed (50% said of each
    gives 0.25 each); `ways_tied`: the price ended exactly at the call's; `ways_stale`: the
    latest trade was older than TRADE_AGED_SEC at the end; `ways_missing`: no trade of the day
    is held at or before the end. The last three are counted, never scored.
    `ways_priced_squared_error`: the options' own odds' squared errors over the same marked
    calls (priced_squared_errors), the baseline; absent unless every one of them holds those
    odds.
    """

    ways_said: int
    ways_marked: int
    ways_right: int
    ways_squared_error: float
    ways_priced_squared_error: NotRequired[float]
    ways_tied: int
    ways_stale: int
    ways_missing: int


def near_way_day(ways: Sequence[NearWay], said: int) -> NearWayDay:
    """Return `ways` summed (NearWayDay), of the `said` calls the session made."""
    judged = [way for way in ways if way_judged(way)]
    day: NearWayDay = {
        "ways_said": said,
        "ways_marked": len(judged),
        "ways_right": sum(way_right(way) for way in judged),
        "ways_squared_error": sum(way_squared_error(way) for way in judged),
        "ways_tied": sum(way["ended"] == ENDED_TIED for way in ways),
        "ways_stale": sum(way["ended"] == ENDED_STALE for way in ways),
        "ways_missing": sum(way["ended"] == ENDED_MISSING for way in ways),
    }
    priced = priced_squared_errors(judged)
    if priced is not None:
        day["ways_priced_squared_error"] = priced
    return day


#: which of a first-touch call's two strikes the bars show traded at first (first_of_two): the
#: target, the strike that proves it wrong, neither by the close (counted, never scored: the
#: odds said are of the paths that touch either), or not told by the bars
FIRST_TARGET, FIRST_WRONG = "target", "wrong"
FIRST_NEITHER, FIRST_UNTOLD = "neither", "untold"


class FirstCall(TypedDict):
    """One call of which of two strikes is touched first, against what the bars show.

    `target_strike`, `wrong_if_strike`, `target_odds`, `target_priced_odds`: the call as it
    was said (CallSheet), the last None when the options' own run said none; `first_touched`:
    FIRST_TARGET, FIRST_WRONG, FIRST_NEITHER or FIRST_UNTOLD; `first_touch_ts`: the start of
    the bar that traded at the strike touched first, None with none.
    """

    call_ts: float
    LAST_PRICE: float
    target_strike: float
    wrong_if_strike: float
    target_odds: float
    target_priced_odds: float | None
    first_touched: str
    first_touch_ts: float | None


def first_of_two(
    call_ts: float, strikes: tuple[float, float], bars: Sequence[Candle], hours: Hours
) -> tuple[str, float | None] | None:
    """Return which of `strikes` (the target, then the other) traded first after `call_ts`.

    Read minute by minute from the call's own to the close: the first bar whose high reached
    the upper strike or whose low reached the lower one tells it, at its start. Not told
    (FIRST_UNTOLD): that bar is the call's own minute begun before the call (the touch may lie
    before it), it traded at both (which came first is not in a bar), or a minute before it
    has no bar held. FIRST_NEITHER once the session is over with every minute held and no
    touch. None while the session runs and no touch is told yet: the call waits.
    """
    target, upper, lower = strikes[0], max(strikes), min(strikes)
    minute = call_ts // MINUTE_SEC * MINUTE_SEC
    for bar in _between(bars, minute, hours.closed):
        if bar.bar_start_ts != minute:
            return FIRST_UNTOLD, None
        high, low = upper <= bar.HIGH_PRICE, lower >= bar.LOW_PRICE
        if high or low:
            told = high != low and bar.bar_start_ts >= call_ts
            first = FIRST_TARGET if high == (target == upper) else FIRST_WRONG
            return (first, bar.bar_start_ts) if told else (FIRST_UNTOLD, None)
        minute += MINUTE_SEC
    if not hours.day_over:
        return None
    return (FIRST_NEITHER if minute >= hours.closed else FIRST_UNTOLD), None


def first_calls(
    sheets: Iterable[CallSheet], bars: Sequence[Candle], hours: Hours
) -> list[FirstCall]:
    """Return each of `sheets`' first-touch calls the bars have answered (first_of_two).

    A sheet that said no such call is none of them, and one that still waits is left out.
    """
    out: list[FirstCall] = []
    for sheet in sheets:
        target, wrong, odds = (
            sheet.get("target_strike"),
            sheet.get("wrong_if_strike"),
            sheet.get("target_odds"),
        )
        if target is None or wrong is None or odds is None:
            continue
        told = first_of_two(sheet["call_ts"], (target, wrong), bars, hours)
        if told is None:
            continue
        out.append(
            {
                "call_ts": sheet["call_ts"],
                "LAST_PRICE": sheet["LAST_PRICE"],
                "target_strike": target,
                "wrong_if_strike": wrong,
                "target_odds": odds,
                "target_priced_odds": sheet.get("target_priced_odds"),
                "first_touched": told[0],
                "first_touch_ts": told[1],
            }
        )
    return out


def firsts_said(sheets: Iterable[CallSheet]) -> int:
    """Return how many of `sheets` said a first-touch call, one that still waits among them."""
    return sum(sheet.get("target_odds") is not None for sheet in sheets)


class FirstDay(TypedDict):
    """A session's first-touch calls, summed (first_day).

    `firsts_said`: the calls the session made, one that still waits among them;
    `firsts_marked`: those the bars tell (the target or the other strike first);
    `firsts_right`: of them, the target first; `firsts_squared_error`: the squared errors of
    the odds said, summed (50% said of each gives 0.25 each); `firsts_neither`: neither strike
    traded by the close; `firsts_untold`: the bars cannot tell. The last two are counted, never
    scored. `firsts_priced_squared_error`: the options' own odds' squared errors over the same
    marked calls, the baseline; absent unless every one of them holds those odds.
    """

    firsts_said: int
    firsts_marked: int
    firsts_right: int
    firsts_squared_error: float
    firsts_priced_squared_error: NotRequired[float]
    firsts_neither: int
    firsts_untold: int


def first_day(calls: Sequence[FirstCall], said: int) -> FirstDay:
    """Return `calls` summed (FirstDay), of the `said` calls the session made."""
    marked = [call for call in calls if call["first_touched"] in (FIRST_TARGET, FIRST_WRONG)]
    hit = [float(call["first_touched"] == FIRST_TARGET) for call in marked]
    day: FirstDay = {
        "firsts_said": said,
        "firsts_marked": len(marked),
        "firsts_right": int(sum(hit)),
        "firsts_squared_error": sum(
            (call["target_odds"] / 100.0 - won) ** 2 for call, won in zip(marked, hit, strict=True)
        ),
        "firsts_neither": sum(call["first_touched"] == FIRST_NEITHER for call in calls),
        "firsts_untold": sum(call["first_touched"] == FIRST_UNTOLD for call in calls),
    }
    priced = [odds for call in marked if (odds := call["target_priced_odds"]) is not None]
    if marked and len(priced) == len(marked):
        day["firsts_priced_squared_error"] = sum(
            (odds / 100.0 - won) ** 2 for odds, won in zip(priced, hit, strict=True)
        )
    return day


def hourly(sheets: Sequence[CallSheet], hours: Hours) -> list[CallSheet]:
    """Return the first sheet said in each whole hour before the close, oldest first.

    The hours are counted back from the close, none before the open: a full day's are 10:00 to
    15:00 ET. An hour with no sheet (the program was not running) has none.
    """
    out: list[CallSheet] = []
    mark = hours.closed - HOUR_SEC
    while mark >= hours.opened:
        sheet = sheet_at(sheets, mark)
        if sheet is not None:
            out.append(sheet)
        mark -= HOUR_SEC
    return out[::-1]


def quarterly(sheets: Iterable[CallSheet]) -> list[CallSheet]:
    """Return the first of `sheets` (oldest first) said in each quarter hour, oldest first.

    The calls a session's scores read. A page that shows the matrix records every forecast
    it is sent, many a quarter hour, and a ticker no page shows records one: the scores read
    one call a quarter hour of either, so a session counts the same shown or not, and a busy
    minute never outweighs a quiet one. A quarter hour of the clock: Schwab's regular
    sessions open and close on one, so they are the session's own from its open (calls_due).
    """
    first: dict[float, CallSheet] = {}
    for sheet in sheets:
        first.setdefault(quarter_of(sheet["call_ts"]), sheet)
    return list(first.values())


def quarter_of(call_ts: float) -> float:
    """Return the quarter hour of the clock the instant `call_ts` is in, counted from the epoch."""
    return call_ts // NEAR_SEC


def kept_slot(sheet: CallSheet) -> tuple[bool, float]:
    """Return the slot of the clock whose first call the scores read, for `sheet`.

    A call of the time left to the close (closing_call) is read one a minute (minutely):
    its minute. Any other is read one a quarter hour (quarterly): its quarter hour. What
    holds a session's calls keeps each slot's first (state.matrix_record_store.add_call).
    """
    closing = closing_call(sheet)
    return closing, sheet["call_ts"] // (MINUTE_SEC if closing else NEAR_SEC)


def closing_from(sheet: CallSheet) -> float:
    """Return the instant after which a call of `sheet`'s session is a closing call.

    NEAR_SEC before the close its own horizon names (closing_call's rule, told from a call's
    time alone); never, for a sheet that names no horizon.
    """
    left = sheet.get("horizon_sec")
    return math.inf if left is None else sheet["call_ts"] + left - NEAR_SEC


def sheet_at(sheets: Sequence[CallSheet], at: float) -> CallSheet | None:
    """Return the first of `sheets` (oldest first) said within NEAR_SEC from `at`; else None."""
    i = bisect_left(sheets, at, key=lambda s: s["call_ts"])
    return sheets[i] if i < len(sheets) and sheets[i]["call_ts"] < at + NEAR_SEC else None


def judged_close(
    sheets: Iterable[CallSheet], bars: Sequence[Candle], hours: Hours
) -> tuple[list[Judged], int]:
    """Return (the calls of a touch by the close, judged after it; those undetermined)."""
    if not hours.day_over:
        return [], 0
    read = [_judged(sheet, CLOSE_ODDS, bars, hours.closed) for sheet in sheets]
    return [j for judged, _ in read for j in judged], sum(unknown for _, unknown in read)


@dataclass(frozen=True)
class Score:
    """The matrix against the plain odds over its judged calls: each one's Brier score."""

    calls_judged: int
    brier: float | None
    brier_baseline: float | None

    @property
    def better_pct(self) -> float | None:
        """Return how much lower the matrix's error is than the plain odds', in percent."""
        if self.brier is None or not self.brier_baseline:
            return None
        return 100.0 * (1.0 - self.brier / self.brier_baseline)

    @property
    def beat(self) -> bool | None:
        """Return whether the matrix's error is the lower one; None with no call judged."""
        if self.brier is None or self.brier_baseline is None:
            return None
        return self.brier < self.brier_baseline


def score(judged: Sequence[Judged]) -> Score:
    """Return the Brier score of the matrix and of the plain odds over `judged`."""
    n = len(judged)
    if not n:
        return Score(0, None, None)
    return Score(
        n,
        sum(j.error(j.said_odds) for j in judged) / n,
        sum(j.error(j.plain_odds) for j in judged) / n,
    )


@dataclass(frozen=True)
class Dot:
    """The calls that said odds within one group: what they said, and how often it happened."""

    said_pct: float
    happened_pct: float
    dot_calls: int

    @property
    def dot_radius(self) -> float:
        """Return the dot's radius in pixels: 4, and half the square root of its calls."""
        return 4.0 + math.sqrt(self.dot_calls) / 2.0


def calibration(judged: Iterable[Judged]) -> list[Dot]:
    """Return a dot for each BIN_POINTS of odds said that holds a call, lowest first.

    A dot stands at its group's middle against the percent of its calls that happened: on the
    diagonal the odds meant what they said.
    """
    groups: dict[int, list[Judged]] = {}
    last = int(100.0 / BIN_POINTS) - 1
    for j in judged:
        groups.setdefault(min(last, int(j.said_odds // BIN_POINTS)), []).append(j)
    return [
        Dot(
            (i + 0.5) * BIN_POINTS,
            100.0 * sum(j.happened for j in group) / len(group),
            len(group),
        )
        for i, group in sorted(groups.items())
    ]


@dataclass(frozen=True)
class Touch:
    """A strike's first touch after it was called, and what the price did from it to the close.

    `call_ts`: the sheet said last before the touch; `hold_if_touched`: its odds of a hold;
    `strike_held`: the price did not go on to `strike_beyond`, the price the hold was said
    against (_beyond), by the close; `price_reached`: the furthest price past the strike from
    the touch to the close.
    """

    strikePrice: float
    call_ts: float
    touch_ts: float
    hold_if_touched: float
    strike_beyond: float
    strike_held: bool
    price_reached: float

    @property
    def right(self) -> bool:
        """Return whether the matrix called it: a hold said from HOLDS_FROM, and it held."""
        return (self.hold_if_touched >= HOLDS_FROM) == self.strike_held


def strike_of(call: StrikeCall) -> float:
    """Return the strike `call` is of."""
    return call["strikePrice"]


def strikes_of(sheet: CallSheet) -> list[float]:
    """Return the strikes `sheet` calls, in its own order."""
    return [strike_of(call) for call in sheet["strike_calls"]]


def _beyond(call: StrikeCall, sheet: CallSheet) -> float | None:
    """Return the price `call`'s hold was said against; None when it has none.

    The one it recorded (hold_beyond); a call recorded before it was kept, the sheet's next
    strike past the call's, away from its price: each call graded by the rule it was said by.
    """
    if "hold_beyond" in call:
        return call["hold_beyond"]
    strike = call["strikePrice"]
    strikes = sorted(strikes_of(sheet))
    i = strikes.index(strike)
    j = i + 1 if strike >= sheet["LAST_PRICE"] else i - 1
    return strikes[j] if 0 <= j < len(strikes) else None


def _touch(
    sheet: CallSheet, call: StrikeCall, bars: Sequence[Candle], closed: float
) -> Touch | None:
    """Return the touch of `call`'s strike from its sheet to the close `closed`, its hold judged.

    The touch is the one the score reads (window_touch). A break is told by a bar that traded
    at the price the hold was said against; a hold only when every minute from the touch to
    the close has its bar, for a minute not held may hold the break: None then, as where no
    hold was said or no price to hold against is listed.
    """
    strike, spot, said = call["strikePrice"], sheet["LAST_PRICE"], call["hold_if_touched"]
    beyond = _beyond(call, sheet)
    _told, at = window_touch(strike, spot, bars, (sheet["call_ts"], closed))
    if said is None or beyond is None or at is None:
        return None
    after = _between(bars, at, closed)
    up = strike >= spot
    reached = max(b.HIGH_PRICE for b in after) if up else min(b.LOW_PRICE for b in after)
    held = reached < beyond if up else reached > beyond
    if held and len(after) != round((closed - at) / MINUTE_SEC):
        return None
    return Touch(strike, sheet["call_ts"], at, said, beyond, held, reached)


def touches_of(sheet: CallSheet, bars: Sequence[Candle], hours: Hours) -> dict[float, Touch]:
    """Return one sheet's touched strikes whose hold it called, by strike, once the day is over."""
    if not hours.day_over:
        return {}
    return {
        strike_of(call): touch
        for call in sheet["strike_calls"]
        if (touch := _touch(sheet, call, bars, hours.closed)) is not None
    }


def touched_at(
    sheet: CallSheet, bars: Sequence[Candle], hours: Hours
) -> tuple[dict[float, float], frozenset[float]] | None:
    """Return (when each of `sheet`'s strikes was first touched after it, those undetermined).

    The one outcome the score reads, from the sheet to the close (window_touch): a strike
    touched, with that bar's start; a strike the bars cannot tell, undetermined; a strike in
    neither was not reached. None before the session is over: what happened is not known yet.
    """
    if not hours.day_over:
        return None
    window = (sheet["call_ts"], hours.closed)
    told = {k: window_touch(k, sheet["LAST_PRICE"], bars, window) for k in strikes_of(sheet)}
    touched = {k: at for k, (_known, at) in told.items() if at is not None}
    return touched, frozenset(k for k, (known, _at) in told.items() if not known)


def touches(sheets: Sequence[CallSheet], bars: Sequence[Candle], hours: Hours) -> list[Touch]:
    """Return each strike's first touch after a call of it, in time order, once the day is over.

    A strike is touched once a day here: by the first bar that trades at it after the first
    sheet that says its odds of a hold; the call judged is the sheet said last before that bar.
    """
    found: dict[float, Touch] = {}
    for sheet in sheets:
        for strike, touch in touches_of(sheet, bars, hours).items():
            known = found.get(strike)
            # a later sheet said before the touch is the call judged; one said after it is not
            if known is None or sheet["call_ts"] <= known.touch_ts:
                found[strike] = touch
    return sorted(found.values(), key=lambda t: t.touch_ts)


@dataclass(frozen=True)
class Way:
    """One issued call of a direction to the close, with the move that settles it or may.

    `close_verified`: whether `move_after`, dollars a share, is to the session's verified
    official close, which settles the call (closed_right). While it is not, the move is to
    the session's last bar, a candidate that scores nothing (ENDED_PENDING): None with no
    bar of the session held.
    """

    call_ts: float
    said_up: bool
    move_after: float | None
    close_verified: bool = False


class CloseWay(TypedDict):
    """One issued call of a direction to the close as a session's mark keeps it (close_ways).

    `way_call`: WAY_LEAN, WAY_INTO or WAY_NET; `LAST_PRICE`: Schwab's, the price the call was
    said at; `said_up`: the side it took. What the verified official close settles, whenever
    it comes (closed_right).
    """

    way_call: str
    call_ts: float
    LAST_PRICE: float
    said_up: bool


def _last_price(bars: Sequence[Candle], hours: Hours) -> float | None:
    """Return the session's last traded price once it is over: its last bar's close; else None."""
    day = _between(bars, hours.opened, hours.closed) if hours.day_over else ()
    return day[-1].CLOSE_PRICE if day else None


#: a call of a direction to the close as it was said: its sheet (None: none was recorded
#: then) and the side it took (None: no side)
Sided = tuple[CallSheet | None, bool | None]
#: what a call of a direction is read against: the session's bars, its hours, and its
#: verified official close (None while it is not verified)
Against = tuple[Sequence[Candle], Hours, float | None]


def _way(sheet: CallSheet | None, said_up: bool | None, against: Against) -> Way | None:
    """Return `sheet`'s issued call of a direction, with the move that settles it or may.

    None before the day is over, with no sheet, or when the call took no side (`said_up`
    None). With the
    session's official close verified the move is to it and settles the call; until then it
    is to the session's last bar, a candidate, and an issued call is returned with no bar
    held too: it waits for the official close all the same.
    """
    bars, hours, close = against
    if sheet is None or said_up is None or not hours.day_over:
        return None
    if close is not None:
        return Way(sheet["call_ts"], said_up, close - sheet["LAST_PRICE"], True)
    last = _last_price(bars, hours)
    return Way(sheet["call_ts"], said_up, None if last is None else last - sheet["LAST_PRICE"])


def _lean_side(sheets: Sequence[CallSheet], hours: Hours) -> Sided:
    """Return the lean said BY_STRIKE_SEC before the close; no side while not known or even."""
    sheet = sheet_at(sheets, hours.closed - BY_STRIKE_SEC)
    lean = None if sheet is None else sheet["lean_up"]
    return sheet, None if lean is None or lean == HOLDS_FROM else lean > HOLDS_FROM


def _into_side(sheets: Sequence[CallSheet], hours: Hours) -> Sided:
    """Return the into-the-close line's side said an hour before the close; None with none."""
    sheet = sheet_at(sheets, hours.closed - HOUR_SEC)
    side = None if sheet is None else sheet["into_verdict_way"]
    return sheet, None if side is None else side == INTO_UP


def _net_side(sheets: Sequence[CallSheet], hours: Hours) -> Sided:
    """Return the net by the close said CLOSING_SEC before it: up to buy, down to sell.

    No side when the net is not known or exactly 0 (nothing must trade).
    """
    sheet = sheet_at(sheets, hours.closed - CLOSING_SEC)
    net = None if sheet is None else sheet.get("by_close")
    return sheet, None if net is None or net == 0 else net > 0


def lean_way(
    sheets: Sequence[CallSheet], bars: Sequence[Candle], hours: Hours, close: float | None = None
) -> Way | None:
    """Return the lean said BY_STRIKE_SEC before the close against the move to the close.

    None before the day is over, with no sheet then, or while its lean is not known or even.
    """
    return _way(*_lean_side(sheets, hours), (bars, hours, close))


def into_way(
    sheets: Sequence[CallSheet], bars: Sequence[Candle], hours: Hours, close: float | None = None
) -> Way | None:
    """Return the into-the-close line's side said an hour before the close against that hour.

    None before the day is over, with no sheet then, or when the line took no side.
    """
    return _way(*_into_side(sheets, hours), (bars, hours, close))


def close_way(
    sheets: Sequence[CallSheet], bars: Sequence[Candle], hours: Hours, close: float | None = None
) -> Way | None:
    """Return the net by the close said CLOSING_SEC before the close against those minutes.

    Up when the net is to buy, down when it is to sell. None before the day is over, with no
    sheet then, or when the net is not known or exactly 0 (nothing must trade: no side).
    """
    return _way(*_net_side(sheets, hours), (bars, hours, close))


#: each call of a direction to the close: its name and what reads its sheet and its side
WAY_SIDES = ((WAY_LEAN, _lean_side), (WAY_INTO, _into_side), (WAY_NET, _net_side))


def _kept_way(way_call: str, sheet: CallSheet, said_up: bool) -> CloseWay:
    """Return `sheet`'s issued call of a direction to the close as a session's mark keeps it."""
    return {
        "way_call": way_call,
        "call_ts": sheet["call_ts"],
        "LAST_PRICE": sheet["LAST_PRICE"],
        "said_up": said_up,
    }


def close_ways(sheets: Sequence[CallSheet], hours: Hours) -> list[CloseWay]:
    """Return each issued call of a direction to the close, as the session's mark keeps it.

    The lean, the into-the-close line and the net by the close, each that took a side
    (WAY_SIDES), with the price it was said at: what the verified official close settles
    when it comes. None before the day is over.
    """
    if not hours.day_over:
        return []
    return [
        _kept_way(way_call, sheet, said_up)
        for way_call, side in WAY_SIDES
        for sheet, said_up in (side(sheets, hours),)
        if sheet is not None and said_up is not None
    ]


def lean_right(calls: Iterable[CloseWay], close: float) -> bool | None:
    """Return whether a session's lean pointed the way of its verified official `close`.

    None with no lean said that day, and with a close at the lean's own price (closed_right).
    """
    rights = [
        closed_right(call["said_up"], close - call["LAST_PRICE"])
        for call in calls
        if call["way_call"] == WAY_LEAN
    ]
    return rights[0] if rights else None


def _ratio(top: float, bottom: float) -> float | None:
    """Return `top` over `bottom`; None when `bottom` is 0."""
    return top / bottom if bottom else None


class Tweaks(TypedDict):
    """One day's value of each number the tweak list tests; None where it cannot be measured.

    `moved_ratio`: the move that happened over the move expected, over the hourly sheets;
    `stretch_ratio`: the same move over the one the amplifier at the price said (each reads
    MEAN_ABS_MOVE on average where the move it is over is right); `drift_slope`: the dollars
    the price drifted to the close per dollar the net hedging flow said, the least-squares slope
    through the origin (docs/SOURCES.md ols-through-origin), so hours whose drifts said cancel
    cannot divide by 0;
    `lean_right`: whether the lean pointed the way of the verified official close, None
    while no close is verified (ENDED_PENDING: the last bar scores nothing), so None in the
    record, and read from the mark's lean and the close once it is (settled_day);
    `hold_right_pct`: the
    touches called right; `first_hour_pct`: the first hour's calls of a touch within NEAR_SEC
    whose error was lower than the plain odds'.
    """

    moved_ratio: float | None
    stretch_ratio: float | None
    drift_slope: float | None
    lean_right: bool | None
    hold_right_pct: float | None
    first_hour_pct: float | None


def _moves(read: Sequence[CallSheet], last: float) -> tuple[float | None, float | None]:
    """Return (the move that happened over the move expected, the same over the amplifier's).

    Over the sheets of `read` that say a move left: each one's distance to `last`, the day's
    last price, summed, over their moves left summed; and over their moves left each stretched
    by its amplifier at the price, where the matrix scored with one (under AMPLIFIER_SAID_TO).
    """
    sized = [(abs(last - s["LAST_PRICE"]), s["move_left"], s["amplifier"]) for s in read]
    plain = [(moved, left) for moved, left, _amp in sized if left]
    stretched = [
        (moved, left * amp)
        for moved, left, amp in sized
        if left and amp and amp < AMPLIFIER_SAID_TO
    ]
    return (
        _ratio(sum(m for m, _ in plain), sum(e for _, e in plain)),
        _ratio(sum(m for m, _ in stretched), sum(e for _, e in stretched)),
    )


def _share(part: int, whole: int) -> float | None:
    """Return `part` of `whole` in percent; None of nothing."""
    return 100.0 * part / whole if whole else None


def tweaks(
    sheets: Sequence[CallSheet], bars: Sequence[Candle], hours: Hours, held: Sequence[Touch]
) -> Tweaks:
    """Return the day's value of each number of the method the tweak list tests (Tweaks).

    `held`: the day's touches (touches). Every value but the first hour's needs the close.
    """
    early = hours.opened + FIRST_HOUR_SEC
    first = [j for j in judged_near(sheets, bars, hours)[0] if j.call_ts < early]
    won = sum(j.error(j.said_odds) < j.error(j.plain_odds) for j in first)
    last = _last_price(bars, hours)
    read: list[CallSheet] = hourly(sheets, hours)
    moved, stretched = (None, None) if last is None else _moves(read, last)
    drifts = [
        (last - s["LAST_PRICE"], said)
        for s in read
        if last is not None and (said := s["drift_dollars"])
    ]
    return {
        "moved_ratio": moved,
        "stretch_ratio": stretched,
        "drift_slope": _ratio(sum(d * said for d, said in drifts), sum(s * s for _, s in drifts)),
        "lean_right": None,
        "hold_right_pct": _share(sum(t.right for t in held), len(held)),
        "first_hour_pct": _share(won, len(first)),
    }


class StrikeDay(TypedDict):
    """One strike's calls of a touch on one day, summed: what its grade is read from.

    `calls_marked`: its judged calls (within NEAR_SEC and by the close); `squared_error`,
    `squared_error_baseline`: the matrix's and the plain odds' squared errors over them.
    """

    strikePrice: float
    calls_marked: int
    squared_error: float
    squared_error_baseline: float


class NearGroup(TypedDict):
    """One set of a session's near calls, graded apart from every other (near_group).

    The direction at the window's end summed, each call of it, each strike's calls of a
    touch within the window summed, and the calls of a touch the bars could not tell.
    """

    near_way_day: NearWayDay
    near_ways: list[NearWay]
    strike_days: list[StrikeDay]
    calls_undetermined: int


def settled_group(group: NearGroup, close: float | None) -> NearGroup:
    """Return `group` as the session's verified official `close` settles it; as it was with none.

    Each call that waited for the close is told by it (settled), and the group's calls of
    the direction are summed again, of the calls it said.
    """
    if close is None:
        return group
    ways = [settled(way, close) for way in group["near_ways"]]
    said = group["near_way_day"]["ways_said"]
    return {**group, "near_ways": ways, "near_way_day": near_way_day(ways, said)}


class OfficialClose(TypedDict):
    """A session's verified official close, kept with the mark of the session after it.

    `call_et_date`: the ET date of the session it closed; `CLOSE_PRICE`: Schwab's, as
    LEVELONE_EQUITIES sent it after that session, equal to the session's last regular
    trade (verified_close).
    """

    call_et_date: str
    CLOSE_PRICE: float


class DayMark(TypedDict):
    """One ticker's session, marked once it is over: a row of the record (day_mark).

    `call_et_date`: the ET date of its calls; `scores_judged`: how many of the scores could be
    judged (touch within NEAR_SEC, touch by the close, hold if touched; the direction to the
    close waits for the verified official close and is none of them);
    `scores_beat`: how many of them beat the plain odds, or a coin where there are none;
    `tweaks`: the day's value of each number the tweak list tests; `strike_days`: each strike's
    calls summed, lowest strike first.
    """

    call_et_date: str
    scores_judged: int
    scores_beat: int
    tweaks: Tweaks
    strike_days: list[StrikeDay]
    #: the calls of a touch the bars could not tell (window_touch), and the one version of
    #: the model that made every call of the session (session_version), None when they were
    #: not all of one; a session marked before 2026-12-26 holds neither: its calls were made
    #: by the formulas before calc.read_model
    calls_undetermined: NotRequired[int]
    model_version: NotRequired[str | None]
    #: the session's calls of the direction at the end of NEAR_SEC, summed; a session marked
    #: before 2026-12-27 holds none
    near_way_day: NotRequired[NearWayDay]
    near_ways: NotRequired[list[NearWay]]
    #: graded apart, never summed with the model's whole-window calls; a session marked
    #: before 2026-12-27 holds none. `pressed_near`: the pressure-adjusted forecast of each
    #: whole-window call (pressed_calls), experimental; `closing_near`: the calls of the
    #: time left to the close, one a minute; `closing_pressed_near`: their adjusted forecasts
    pressed_near: NotRequired[NearGroup]
    closing_near: NotRequired[NearGroup]
    closing_pressed_near: NotRequired[NearGroup]
    #: the whole-window calls the model made without the leveraged funds (no_funds_calls),
    #: graded apart; a session marked before 2026-12-28 holds none
    no_funds_near: NotRequired[NearGroup]
    #: the strikes the day's trades moved, kept for the next morning's check, and the check
    #: of the session before against this session's open interest; a session marked before
    #: 2026-12-26, or on a later date than its own, holds neither
    position_marks: NotRequired[list[PositionMark]]
    position_check: NotRequired[PositionCheck]
    #: the same marks and check of each part of the day's signed volume alone: the sides a
    #: trade's own price gave, and the sides estimated over a volume step; a session marked
    #: before 2026-12-28 holds none. What sets each part's trust (side_trust)
    measured_marks: NotRequired[list[PositionMark]]
    measured_check: NotRequired[PositionCheck]
    estimated_marks: NotRequired[list[PositionMark]]
    estimated_check: NotRequired[PositionCheck]
    #: the ticker's leveraged funds as Schwab sent them that day and the session's change on
    #: the day in percent, kept for the next morning's check, and the check of the session
    #: before (calc.leveraged_funds.fund_check); a session marked before 2026-12-28, or of a
    #: ticker whose funds were not all held, holds none. What sets the funds' trust
    fund_marks: NotRequired[list[FundMark]]
    REGULAR_MARKET_CHANGE_PERCENT: NotRequired[float]
    fund_check: NotRequired[FundCheck]
    #: the session's first-touch calls, each and summed (first_calls, first_day); a session
    #: marked before 2026-12-28 holds none
    first_day: NotRequired[FirstDay]
    first_calls: NotRequired[list[FirstCall]]
    #: the session's held and failed READs with what the stock's trades did next, each and
    #: summed (calc.level_read.followed, reads_day); a session marked before 2026-12-28
    #: holds none
    reads_day: NotRequired[ReadsDay]
    reads_followed: NotRequired[list[ReadFollowed]]
    #: each family's part in each score of the session's graded calls: the model with it
    #: against the same run without it (family_days); a session marked before 2026-12-28
    #: holds none
    family_days: NotRequired[list[FamilyDay]]
    #: the session's issued calls of a direction to the close (close_ways); Schwab's last
    #: regular trade of the session as held at the mark, what the next morning's
    #: CLOSE_PRICE is verified against; and the verified official close of the session
    #: before (verified_close), kept once it is; a session marked before 2026-12-28 holds
    #: none, and one whose last regular trade Schwab timed on another date holds no trade
    close_ways: NotRequired[list[CloseWay]]
    REGULAR_MARKET_LAST_PRICE: NotRequired[float]
    official_close: NotRequired[OfficialClose]
    #: the session's own verified official close, set when the mark is read with it
    #: (settled_day); never in the record, which keeps it with the session after
    CLOSE_PRICE: NotRequired[float]


def session_version(sheets: Sequence[CallSheet]) -> str | None:
    """Return the one version of the model that made every call of `sheets`; None with two.

    A session a deploy changed the model inside, or one with a call made before versions
    were kept, is of no one version: it is counted in no grade or average of any.
    """
    versions = {sheet.get("model_version") for sheet in sheets}
    return versions.pop() if len(versions) == 1 else None


def _most(rights: Sequence[bool]) -> bool | None:
    """Return whether more of `rights` are right than a coin would get; None with none."""
    return 2 * sum(rights) > len(rights) if rights else None


def _no_group() -> NearGroup:
    """Return a group with no call: a session that made none of its kind."""
    return {
        "near_way_day": near_way_day([], 0),
        "near_ways": [],
        "strike_days": [],
        "calls_undetermined": 0,
    }


@dataclass(frozen=True)
class Marked:
    """A session's calls against what happened, as far as its hours let them be judged.

    `near_sheets`, `close_sheets`: the sheets read for each touch score, those that said no odds
    (a score the matrix showed as "-") among them, so a score says how many of them it judges.
    `near_undetermined`, `close_undetermined`: the calls of each the bars could not tell.
    `near_ways`: each call of the direction at the end of NEAR_SEC whose window has passed;
    `near_ways_said`: how many such calls the session made, a window not yet over among them.
    `ways_pending`: each issued call of a direction to the close, pending the official close
    or settled by it once it is verified.
    `first_calls`: each first-touch call the bars have answered; `firsts_said`: how many the
    session made, one that still waits among them.
    """

    near_judged: list[Judged]
    close_judged: list[Judged]
    touches_judged: list[Touch]
    ways_pending: list[Way]
    near_sheets: int
    close_sheets: int
    near_undetermined: int = 0
    close_undetermined: int = 0
    near_ways: Sequence[NearWay] = ()
    near_ways_said: int = 0
    #: the groups graded apart (DayMark.pressed_near, closing_near, closing_pressed_near)
    pressed_near: NearGroup = field(default_factory=_no_group)
    closing_near: NearGroup = field(default_factory=_no_group)
    closing_pressed_near: NearGroup = field(default_factory=_no_group)
    no_funds_near: NearGroup = field(default_factory=_no_group)
    first_calls: Sequence[FirstCall] = ()
    firsts_said: int = 0

    @property
    def beats(self) -> list[bool]:
        """Return, for each score that could be judged, whether it beat the plain odds."""
        scored = [score(self.near_judged).beat, score(self.close_judged).beat]
        coin = [
            _most([t.right for t in self.touches_judged]),
        ]
        return [beat for beat in scored + coin if beat is not None]


#: a session with nothing judged: no hours held for it, or bars that do not hold it from its open
NOTHING_MARKED = Marked([], [], [], [], 0, 0)


def from_the_open(bars: Sequence[Candle], hours: Hours) -> bool:
    """Return whether `bars` hold the session from its open: a bar in its first NEAR_SEC.

    Calls read against bars that begin later would count a touch the missing bars held as none.
    """
    return bool(_between(bars, hours.opened, hours.opened + NEAR_SEC))


def marked(
    sheets: Sequence[CallSheet],
    bars: Sequence[Candle],
    hours: Hours | None,
    trades: DayTrades,
    official: float | None = None,
) -> Marked:
    """Return the session's calls against what happened in `bars`, each once its window is over.

    `official`: the session's verified official close, None while it is not verified: with
    it each call that waits for the close is settled (settled, _way).

    The calls of a touch within NEAR_SEC of each quarter hour's first sheet (quarterly);
    those by the close of the hourly sheets; each strike's first touch; and the calls of a
    direction, each of the first sheet at its own time (lean_way, into_way,
    close_way). The direction at the end of NEAR_SEC is read from `trades`, the day's own
    (near_ways). Which of a call's two strikes traded first is read from the bars, of each
    quarter hour's first sheet (first_calls).
    With no hours for the session (`hours` None) nothing can be judged. With bars that do not
    hold it from its open (from_the_open) no grade that reads a bar can be: the touches, and
    the odds of a touch (_judged_on_bars). A grade of a direction reads the issued calls, the
    session's clock and the trades, never a bar, so each is made all the same: the calls to
    the close, pending, and the direction at the end of each near window.
    """
    if hours is None:
        return NOTHING_MARKED
    ways = [_way(*side(sheets, hours), (bars, hours, official)) for _name, side in WAY_SIDES]
    barred = from_the_open(bars, hours)
    each_hour = hourly(sheets, hours) if barred and hours.day_over else []
    closing = minutely(sheet for sheet in sheets if closing_call(sheet))
    sheets = quarterly(sheets)
    whole = [sheet for sheet in sheets if not closing_call(sheet)]
    judging = (bars, hours, trades)
    near, near_unknown = _judged_on_bars(sheets, bars, hours, near_read)
    close, close_unknown = judged_close(each_hour, bars, hours)
    return Marked(
        near_judged=near,
        close_judged=close,
        touches_judged=touches(sheets, bars, hours) if barred else [],
        ways_pending=[way for way in ways if way is not None],
        near_sheets=len(near_read(sheets, hours)) if barred else 0,
        close_sheets=len(each_hour),
        near_undetermined=near_unknown,
        close_undetermined=close_unknown,
        near_ways=[settled(way, official) for way in near_ways(sheets, trades, hours)],
        near_ways_said=sum(sheet.get("lean_near_up") is not None for sheet in whole),
        pressed_near=settled_group(near_group(pressed_calls(whole), judging, near_read), official),
        closing_near=settled_group(near_group(closing, judging, closing_read), official),
        closing_pressed_near=settled_group(
            near_group(pressed_calls(closing), judging, closing_read), official
        ),
        no_funds_near=settled_group(
            near_group(no_funds_calls(whole), judging, near_read), official
        ),
        first_calls=first_calls(sheets, bars, hours) if barred else (),
        firsts_said=firsts_said(sheets),
    )


def _judged_on_bars(
    sheets: Sequence[CallSheet], bars: Sequence[Candle], hours: Hours, read: NearRead
) -> tuple[list[Judged], int]:
    """Return the calls of a touch in the near window judged (judged_near), bars allowing.

    None judged while `bars` do not hold the session from its open (from_the_open): a touch
    the missing bars held would be counted as none.
    """
    if not from_the_open(bars, hours):
        return [], 0
    return judged_near(sheets, bars, hours, read)


def near_group(
    sheets: Sequence[CallSheet],
    judging: tuple[Sequence[Candle], Hours, DayTrades],
    read: NearRead,
) -> NearGroup:
    """Return `sheets`' near calls graded as one group, each to its own window's end."""
    bars, hours, trades = judging
    judged, unknown = _judged_on_bars(sheets, bars, hours, read)
    ways = near_ways(sheets, trades, hours, read)
    said = sum(sheet.get("lean_near_up") is not None for sheet in sheets)
    return {
        "near_way_day": near_way_day(ways, said),
        "near_ways": ways,
        "strike_days": _strike_days(judged),
        "calls_undetermined": unknown,
    }


#: each family's field of a FamilyPoints
FAMILY_POINTS: dict[str, Literal["dealer_points", "realized_points", "funds_points"]] = {
    DEALERS: "dealer_points",
    REALIZED: "realized_points",
    LEVERAGED_FUNDS: "funds_points",
}
#: the scores each family is graded in (family_days): the direction at the near window's end,
#: a touch within the near window, a touch by the close
FAMILY_WAY = "direction at 15 minutes"
FAMILY_NEAR = "touch within 15 minutes"
FAMILY_CLOSE = "touch by the close"
FAMILY_SCORES = (FAMILY_WAY, FAMILY_NEAR, FAMILY_CLOSE)
#: one graded call as a family's grade reads it: the odds said, in percent; each family's
#: points on them, None when the call held none; whether what was called happened
FamilyCall = tuple[float, FamilyPoints | None, bool]


class FamilyDay(TypedDict):
    """One family's part in a session's graded calls of one score: with it against without it.

    `family_graded`: DEALERS, REALIZED or LEVERAGED_FUNDS; `family_score`: one of FAMILY_SCORES;
    `family_calls`: the graded calls that hold the family's points; `family_squared_error`:
    the squared errors of the odds said over them, summed; `family_without_squared_error`:
    those of the same run without the family (the odds said less its points), summed.
    """

    family_graded: str
    family_score: str
    family_calls: int
    family_squared_error: float
    family_without_squared_error: float


def family_day(family: str, score: str, calls: Iterable[FamilyCall]) -> FamilyDay:
    """Return `family`'s part in the graded `calls` of one `score` (FamilyDay).

    A family's points on an odds are the model's less the same draws' without it
    (calc.obligations.family_points), so the odds without it are the odds said less its
    points: each is scored against what happened by the same squared error, over the same
    calls. A call that holds no points of the family (none kept, or the family had no run)
    is no call of its grade.
    """
    key = FAMILY_POINTS[family]
    held = [
        (said, said - own, happened)
        for said, points, happened in calls
        if points is not None
        for own in (points[key],)
        if own is not None
    ]
    return {
        "family_graded": family,
        "family_score": score,
        "family_calls": len(held),
        "family_squared_error": sum((said / 100.0 - happened) ** 2 for said, _, happened in held),
        "family_without_squared_error": sum(
            (without / 100.0 - happened) ** 2 for _, without, happened in held
        ),
    }


def way_family_calls(ways: Iterable[NearWay]) -> list[FamilyCall]:
    """Return the calls of the direction a trade or the close told up or down, as a family's."""
    return [
        (way["lean_near_up"], way.get("lean_near_parts"), way["ended"] == ENDED_UP)
        for way in ways
        if way_judged(way)
    ]


def family_days(done: Marked) -> list[FamilyDay]:
    """Return each family's part in each score of a session's graded calls (family_day).

    The direction at the near window's end, of the calls a trade told up or down; a touch
    within the near window and one by the close, of the calls the bars judged.
    """
    scores: tuple[tuple[str, list[FamilyCall]], ...] = (
        (FAMILY_WAY, way_family_calls(done.near_ways)),
        (FAMILY_NEAR, [(j.said_odds, j.family_points, j.happened) for j in done.near_judged]),
        (FAMILY_CLOSE, [(j.said_odds, j.family_points, j.happened) for j in done.close_judged]),
    )
    return [family_day(family, score, calls) for score, calls in scores for family in FAMILIES]


def _strike_days(judged: Iterable[Judged]) -> list[StrikeDay]:
    """Return each strike's judged calls summed (StrikeDay), lowest strike first."""
    days: dict[float, StrikeDay] = {}
    for j in judged:
        day = days.setdefault(
            j.strikePrice,
            {
                "strikePrice": j.strikePrice,
                "calls_marked": 0,
                "squared_error": 0.0,
                "squared_error_baseline": 0.0,
            },
        )
        day["calls_marked"] += 1
        day["squared_error"] += j.error(j.said_odds)
        day["squared_error_baseline"] += j.error(j.plain_odds)
    return [days[strike] for strike in sorted(days)]


def day_mark(
    call_et_date: str,
    sheets: Sequence[CallSheet],
    bars: Sequence[Candle],
    hours: Hours,
    trades: DayTrades,
    reads: Sequence[ReadFollowed] = (),
) -> DayMark | None:
    """Return the session's row of the record once it is over; None before, or with no call.

    `reads`: the session's held and failed READs with what followed, kept with the row as
    they stood then.

    None too while `bars` do not hold the session's first and last NEAR_SEC: a session marked
    against bars no longer held would read every strike as not touched.
    """
    to_the_close = _between(bars, hours.closed - NEAR_SEC, hours.closed)
    if not sheets or not hours.day_over or not from_the_open(bars, hours) or not to_the_close:
        return None
    done = marked(sheets, bars, hours, trades)
    return {
        "call_et_date": call_et_date,
        "scores_judged": len(done.beats),
        "scores_beat": sum(done.beats),
        "tweaks": tweaks(quarterly(sheets), bars, hours, done.touches_judged),
        "strike_days": _strike_days(done.near_judged + done.close_judged),
        "calls_undetermined": done.near_undetermined + done.close_undetermined,
        "model_version": session_version(sheets),
        "near_way_day": near_way_day(done.near_ways, done.near_ways_said),
        "near_ways": list(done.near_ways),
        "pressed_near": done.pressed_near,
        "closing_near": done.closing_near,
        "closing_pressed_near": done.closing_pressed_near,
        "no_funds_near": done.no_funds_near,
        "first_day": first_day(done.first_calls, done.firsts_said),
        "first_calls": list(done.first_calls),
        "reads_day": reads_day(reads),
        "reads_followed": list(reads),
        "family_days": family_days(done),
        "close_ways": close_ways(sheets, hours),
    }


def verified_close(
    day: DayMark, sent: float | None, sent_ts: float | None, closed: float
) -> float | None:
    """Return a session's official close once Schwab's CLOSE_PRICE verifies it; else None.

    `sent`, `sent_ts`: the CLOSE_PRICE Schwab last sent of the ticker and Schwab's time of
    it; `closed`: when the session's regular hours ended. Schwab moves CLOSE_PRICE to a
    session's close the next morning ("Previous day's closing price", Streamer API
    LEVELONE_EQUITIES field 12). It is this session's once it was sent after the session
    closed and equals the session's last regular trade kept with its mark
    (`REGULAR_MARKET_LAST_PRICE`): two fields of Schwab's, one value. A mark that kept no
    last regular trade is never verified. The caller reads it only while no regular session
    lies between the session and the day CLOSE_PRICE was sent, so it is no later session's.
    """
    kept = day.get("REGULAR_MARKET_LAST_PRICE")
    if kept is None or sent is None or sent_ts is None or sent_ts <= closed or sent != kept:
        return None
    return sent


def settled_day(day: DayMark, close: float | None) -> DayMark:
    """Return a session's mark as its verified official `close` settles it; as kept with none.

    Each call of the direction that waited for the close is told by it and summed with the
    rest again, in the model's whole-window calls and in each group graded apart
    (settled, settled_group); each family's part in the direction is read again over them
    (family_day); and the lean is right or wrong by it (lean_right). The record keeps the
    mark as it was graded: this is read from it and the close each time.
    """
    if close is None:
        return day
    out: DayMark = {**day, "CLOSE_PRICE": close}
    if "near_ways" in day and "near_way_day" in day:
        ways = [settled(way, close) for way in day["near_ways"]]
        out["near_ways"] = ways
        out["near_way_day"] = near_way_day(ways, day["near_way_day"]["ways_said"])
        if "family_days" in day:
            again = {f: family_day(f, FAMILY_WAY, way_family_calls(ways)) for f in FAMILIES}
            out["family_days"] = [
                again[row["family_graded"]] if row["family_score"] == FAMILY_WAY else row
                for row in day["family_days"]
            ]
    if "pressed_near" in day:
        out["pressed_near"] = settled_group(day["pressed_near"], close)
    if "closing_near" in day:
        out["closing_near"] = settled_group(day["closing_near"], close)
    if "closing_pressed_near" in day:
        out["closing_pressed_near"] = settled_group(day["closing_pressed_near"], close)
    if "no_funds_near" in day:
        out["no_funds_near"] = settled_group(day["no_funds_near"], close)
    if "close_ways" in day:
        out["tweaks"] = {**day["tweaks"], "lean_right": lean_right(day["close_ways"], close)}
    return out


@dataclass(frozen=True)
class PositionMatch:
    """The dealer position's morning checks over the record.

    The mornings that checked a strike, the share of their strikes that matched in percent,
    and the 95% limits of the mornings' mean share (None under ACT_FROM_DAYS mornings).
    """

    mornings_checked: int
    matched_pct: float | None
    match_limits: tuple[float, float] | None


def position_match(days: Iterable[DayMark]) -> PositionMatch:
    """Return the morning checks of `days` together (PositionMatch); a coin gives 50%."""
    checks = [day["position_check"] for day in days if "position_check" in day]
    read = [check for check in checks if check["strikes_checked"]]
    shares = [100.0 * c["strikes_matched"] / c["strikes_checked"] for c in read]
    return PositionMatch(
        len(read),
        _share(sum(c["strikes_matched"] for c in read), sum(c["strikes_checked"] for c in read)),
        mean_limits(shares),
    )


def _matched_pcts(checks: Iterable[PositionCheck]) -> list[float]:
    """Return each morning's share of strikes matched, in percent; one that checked none: out."""
    return [
        100.0 * check["strikes_matched"] / check["strikes_checked"]
        for check in checks
        if check["strikes_checked"]
    ]


def side_trust(days: Iterable[DayMark]) -> SideTrust:
    """Return how far each part of today's signed option volume moves the dealers' position.

    Each part's gain (calc.dealer_position.side_gain) on its published prior, counted as
    ACT_FROM_DAYS mornings, the record's own count before a mean is acted on, and the mornings
    of `days` that checked a strike of that part alone. Forward only: a morning checks the
    session before against open interest Schwab had not sent when the estimate was made.
    """
    marked = list(days)
    measured = _matched_pcts(d["measured_check"] for d in marked if "measured_check" in d)
    estimated = _matched_pcts(d["estimated_check"] for d in marked if "estimated_check" in d)
    return SideTrust(
        side_gain(measured, MEASURED_RIGHT_PCT, ACT_FROM_DAYS),
        side_gain(estimated, ESTIMATED_RIGHT_PCT, ACT_FROM_DAYS),
        len(measured),
        len(estimated),
    )


def fund_trust(days: Iterable[DayMark]) -> FundTrust:
    """Return how far the leveraged funds' calculated trade is counted (fund_gain).

    On the mornings of `days` that checked it, the prior counted as ACT_FROM_DAYS mornings.
    Forward only: a morning checks the session before against shares and a close Schwab had
    not sent when the trade was worked out.
    """
    return fund_gain([d["fund_check"] for d in days if "fund_check" in d], ACT_FROM_DAYS)


def standing(scores_beat: int, scores_judged: int) -> int | None:
    """Return how `scores_beat` of `scores_judged` scores stand against the plain odds.

    1 ahead (more of them beaten than not), -1 behind, 0 even; None with none judged.
    """
    if not scores_judged:
        return None
    return (2 * scores_beat > scores_judged) - (2 * scores_beat < scores_judged)


def calls_due(hours: Hours) -> int:
    """Return how many calls a whole session of `hours` holds: one each NEAR_SEC from its open."""
    return math.ceil((hours.closed - hours.opened) / NEAR_SEC)


def mean_limits(values: Sequence[float]) -> tuple[float, float] | None:
    """Return the 95% confidence limits of the mean of `values`, one a full day.

    The mean ± STUDENT_T · s/√n, s their standard deviation over n - 1 (docs/SOURCES.md
    nist-mean-confidence-limits): a zone wholly outside the limits is missed by more than chance.
    None under ACT_FROM_DAYS values.
    """
    if len(values) < ACT_FROM_DAYS:
        return None
    middle = statistics.fmean(values)
    reach = STUDENT_T * statistics.stdev(values) / math.sqrt(len(values))
    return middle - reach, middle + reach


@dataclass(frozen=True)
class Grade:
    """A strike's grade from the whole record: its word, its tone, and what it rests on.

    `record_grade_text`: Proving, Working or Failing; `record_grade_tone`: the chip's tone, empty
    for Proving; `record_grade_reason`: the sessions, wins and losses it rests on.
    """

    record_grade_text: str
    record_grade_tone: str
    record_grade_reason: str


def strike_grades(
    days: Iterable[DayMark], strikes: Iterable[float], version: str
) -> dict[float, Grade]:
    """Return the grade of each of `strikes` from the record of sessions marked under `version`.

    A session whose calls were not all made by this version of the model
    (DayMark.model_version, session_version) grades the formulas that made them, not this
    model: it is counted apart and said, never in the wins or the losses (operator
    2026-12-26).
    A living grade (operator 2026-12-13): a session is a win for a strike when the matrix's
    squared error over its marked calls is under the plain odds', a loss when over, and a tie
    counts as neither. Working when the wins are too many to be chance by the exact sign test,
    one-sided at SIGN_TEST_LEVEL (5 of 5, 7 of 8, 8 of 9, 9 of 10, 15 of 20), Failing when the
    losses are, Proving until then: a strike with no marked session too, from the first day.
    """
    tally: dict[float, list[int]] = {strike: [0, 0, 0, 0] for strike in strikes}
    for day in days:
        marks: list[StrikeDay] = day["strike_days"]
        for mark in marks:
            if not mark["calls_marked"] or mark["strikePrice"] not in tally:
                continue
            held = tally[mark["strikePrice"]]
            if day.get("model_version") != version:
                held[3] += 1
                continue
            held[0] += 1
            held[1] += mark["squared_error"] < mark["squared_error_baseline"]
            held[2] += mark["squared_error"] > mark["squared_error_baseline"]
    return {strike: _graded(*held) for strike, held in tally.items()}


def sign_test_tail(successes: int, trials: int) -> float:
    """Return the chance of `successes` or more in `trials` fair coin tosses (the sign test)."""
    return sum(math.comb(trials, k) for k in range(successes, trials + 1)) / 2**trials


def _graded(sessions: int, wins: int, losses: int, earlier: int = 0) -> Grade:
    """Return a strike's grade from its marked sessions, its wins and its losses.

    `earlier`: its sessions not wholly of this version of the model, said and not counted.
    """
    rests_on = (
        f"{count_noun_text(sessions, 'session', 'sessions')} marked: the matrix beat the plain "
        f"odds on {wins}, lost on {losses}."
    )
    apart = (
        f" Not counted: {count_noun_text(earlier, 'session', 'sessions')} not wholly of the "
        "formulas in force."
        if earlier
        else ""
    )
    decided = wins + losses
    if decided and sign_test_tail(wins, decided) <= SIGN_TEST_LEVEL:
        return Grade("Working", "pos", rests_on + apart)
    if decided and sign_test_tail(losses, decided) <= SIGN_TEST_LEVEL:
        return Grade("Failing", "neg", rests_on + apart)
    return Grade("Proving", "", rests_on + " Not yet enough to tell from chance." + apart)


def mean(values: Iterable[float | None]) -> float | None:
    """Return the mean of the values known; None with none."""
    known = [v for v in values if v is not None]
    return sum(known) / len(known) if known else None
