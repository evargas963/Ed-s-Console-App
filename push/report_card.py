"""The `report_card` panel: how the Confluence matrix's calls did, marked against the price.

The calls are the matrix's own (push.confluence.confluence): each forecast a page is sent
(sent_matrix), and one sheet a quarter hour where no page was sent one (call_sheet), held and
recorded as they are made (state.matrix_record_store); what happened is
the ticker's 1-minute bars (state.bar_store); the scoring is calc.matrix_report's. Every word,
number and place the page draws is made here; a score that cannot be judged yet is "-" with why.
"""

from __future__ import annotations

import logging
import threading
from collections import Counter, deque
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import date, datetime
from typing import Literal, TypedDict

from app.options.order_flow.state import day_trades, prior_close, reads_followed
from app.options.order_flow.streaming import price_state
from calc.level_read import READ_VERSION, ReadFollowed, ReadsDay, reads_day
from calc.matrix_report import (
    ACT_FROM_DAYS,
    BY_STRIKE_SEC,
    CLOSE_VERIFY_DAYS,
    CLOSING_SEC,
    ENDED_DOWN,
    ENDED_MISSING,
    ENDED_PENDING,
    ENDED_STALE,
    ENDED_TIED,
    ENDED_UNDETERMINED,
    ENDED_UP,
    FAMILY_SCORES,
    FIRST_NEITHER,
    FIRST_TARGET,
    FIRST_UNTOLD,
    FIRST_WRONG,
    MEAN_ABS_MOVE,
    NEAR_SEC,
    NOTHING_MARKED,
    WAY_INTO,
    WAY_LEAN,
    WAY_NET,
    CallSheet,
    CloseWay,
    DayMark,
    FamilyDay,
    FirstCall,
    FirstDay,
    Grade,
    Hours,
    Judged,
    Marked,
    NearGroup,
    NearWay,
    NearWayDay,
    OfficialClose,
    StrikeCall,
    Touch,
    Way,
    calibration,
    calls_due,
    close_lapsed,
    close_outcome,
    closed_right,
    family_days,
    first_day,
    from_the_open,
    lapsed_ways,
    lean_errors,
    marked,
    mean,
    mean_limits,
    near_way_day,
    position_match,
    score,
    session_hours,
    settled_day,
    sheet_at,
    sign_test_tail,
    standing,
    strike_grades,
    strike_of,
    strikes_of,
    touched_at,
    touches_of,
    verified_close,
)
from calc.micro_structure import Candle
from calc.obligations import (
    FAMILIES,
    FAMILY_SAID,
    IMPACT_CONSTANT,
    OPTIONS_OWN,
    TRADE_AGED_SEC,
    lean_down,
)
from calc.read_model import MODEL_VERSION
from live_market_plane import LIVE
from numeric_contract import (
    count_noun_text,
    dollars_text,
    fixed_text,
    price_text,
    strike_text,
)
from push.asked import PanelAsk
from push.confluence import (
    FIRST_VIEW_LOOKBACK,
    MatrixAnswer,
    MatrixUnavailable,
    TaggedRow,
    confluence,
    confluence_payload,
    expiry_after,
    first_view,
)
from push.spot import resolve_spot
from push.verdict import terrain_cache_get
from state import bar_store, matrix_record_store
from time_et import (
    ct_dated,
    ct_time,
    day_text,
    et_date,
    expiration_day,
    no_session_between,
    session,
)

NO_CALLS = (
    "no call of the matrix is recorded for this ticker yet: one is made each quarter hour of "
    "the regular session"
)
NOT_OVER = "judged once its window has passed"
#: what a score with nothing judged says once the session is over
NOTHING_JUDGED = "the session is over, and it held nothing this score judges"
NO_BARS = "the 1-minute bars of this session are not held from its open: no touch or hold is judged"
NO_SESSION = "Schwab's hours for the session of these calls are not held"
#: what a tweak line with an input says to do while no full day holds its number
NOT_MEASURED = "No full day has measured it yet."
#: the verdict's lead for each standing of the session against the plain odds
#: (calc.matrix_report.standing): ahead, even, behind, and None with no score judged
LEADS: Mapping[int | None, str] = {
    1: "Beat the plain odds",
    0: "Even with the plain odds",
    -1: "Behind the plain odds",
    None: "Not judged yet",
}
TWEAK_RULE = (
    "Each line tests one number inside the method. The green zone is where that number is doing "
    f"its job. A line asks for action only when its average over at least {ACT_FROM_DAYS} full "
    "days is outside the zone by more than chance. A day with a call missing is partial: it stays "
    "in the record and is left out of the averages."
)
#: the Brier score of a coin said at 50%: the error bars' full width
COIN_BRIER = 0.25
#: the squares the record's strip holds: a day each, the days not yet marked empty
RECORD_SQUARES = 20


#: the Obligations fields that say why an input the matrix reads is missing; each one said is
#: kept with the call (CallSheet.inputs_missing)
INPUT_REASONS = (
    "lean_reason",
    "lean_near_reason",
    "target_reason",
    "by_close_reason",
    "into_funds_reason",
    "option_flow_reason",
    "gamma_regime_reason",
    "realized_reason",
    "quote_flow_reason",
    "price_response_reason",
    "book_reason",
)


def call_sheet(tk: str, now: datetime, commit: str | None = None) -> CallSheet | None:
    """Return what the matrix says of `tk` at `now`, as the record keeps it; None with none.

    The price is read once, with Schwab's time of it, and the matrix is said at that same
    read: the record's starting price is the model's (operator 2026-12-26). `commit`: the
    commit the program runs, kept with the call.

    The front expiry's matrix as the page's first view is served it (confluence_payload with
    no expiry picked, its rows around the price, its Bought − sold from the open), at the
    price it reads (resolve_spot). None while no matrix, no live price (price_state, the one
    live rule: the last price stands through an outage) or no live levels are held
    (call_session): nothing was said.
    """
    of = call_session(tk, now)
    if of is None:
        return None
    read = resolve_spot(tk, now=now.timestamp())
    answer = confluence_payload(tk, None, now, FIRST_VIEW_LOOKBACK, priced=read)
    return call_of(tk, now, answer, read, commit, of[2], followed=False)


log = logging.getLogger(__name__)

#: (the ticker, the instant, the answer, the price it was said at, whether it is of the first
#: view: push.confluence.first_view, its session's close) of a call a page was sent, each as
#: it was when the answer was sent
Sent = tuple[str, datetime, MatrixAnswer, tuple[float | None, str, float | None], bool, datetime]
#: each answer a page was sent that issued a new forecast, in the order sent, until the
#: record's thread takes it (every_sent), which _arrived wakes
_sent: deque[Sent] = deque()
_arrived = threading.Condition()
#: what the last answer sent to a page issued, by the view it is of (issued; _view)
_said: dict[tuple[str, str, tuple[str, ...]], Mapping[str, object]] = {}
_said_lock = threading.Lock()


def sent_matrix(tk: str, now: datetime, params: PanelAsk) -> MatrixAnswer | MatrixUnavailable:
    """Return the `confluence` panel a page asks for; a forecast it issues is a call to record.

    The price is read once and the matrix said at it (push.confluence.confluence). An answer
    that issues another forecast than the last one sent of its view (issued, _view) waits
    for the record's thread (every_sent),
    which records that same answer whole: what the page showed is what the record holds,
    never a second run of it. Every view is recorded, the first
    (push.confluence.first_view: the front expiry) for the report card and a picked expiry
    beside it. One answer sent to two pages, or sent again, issues nothing new and writes
    nothing (guideline v1.1, operator 2026-12-26). Outside the regular session, or while the
    price or the levels are not live, an answer is no call (call_session), as the quarter
    hour's is none.
    The page is never held for the Recorder, and no answer is dropped for it: each waits
    until the record's thread takes it, as the Recorder holds a message it cannot write yet.
    """
    read = resolve_spot(tk, now=now.timestamp())
    answer = confluence(tk, now, params, read)
    of = call_session(tk, now)
    if answer["available"] is not True or read[0] is None or of is None:
        return answer
    view, said = _view(tk, answer), issued(answer)
    with _said_lock:
        if _said.get(view) == said:
            return answer
        _said[view] = said
    with _arrived:
        _sent.append((tk, now, answer, read, first_view(tk, now, params), of[2]))
        _arrived.notify()
    return answer


#: how long the newest answer sent of a ticker's view waits for a newer one before its call is
#: made as one that may be its session's last (answers_due)
NEWEST_WAITS_SEC = 5.0


def answers_due(sent: list[Sent], *, every: bool) -> tuple[list[Sent], list[Sent], list[Sent]]:
    """Split the answers `sent`, oldest first: those followed, the last, and those that wait.

    An answer a newer one of its ticker and view follows is no session's last call: its call is
    made at once (the first list). The newest of its ticker and view may be the last a page
    reads once the session is over, and call_of keeps the next expiry's strikes with that one, a
    second whole matrix (all the record's thread did, 152 of its 152 samples, measured
    2026-12-28). So the newest waits for a newer answer (the third list) and is made as the last
    (the second) once any answer was said NEWEST_WAITS_SEC after it, or with `every`: none was
    sent for that long (after a session's close none is), or the program stops.
    """
    newest = {(tk, first_view): at for at, (tk, _n, _a, _r, first_view, _c) in enumerate(sent)}
    said_last = max((said for _tk, said, *_rest in sent), default=None)
    followed: list[Sent] = []
    last: list[Sent] = []
    waits: list[Sent] = []
    for at, answer in enumerate(sent):
        tk, said, _answer, _read, first_view, _closes = answer
        if newest[(tk, first_view)] != at:
            followed.append(answer)
        elif every or (
            said_last is not None and (said_last - said).total_seconds() >= NEWEST_WAITS_SEC
        ):
            last.append(answer)
        else:
            waits.append(answer)
    return followed, last, waits


def every_sent(wait_sec: float) -> list[Sent]:
    """Return every call a page was sent that no one has taken, oldest first.

    Waits up to `wait_sec` for the first; none after it.
    """
    with _arrived:
        _arrived.wait_for(lambda: len(_sent) > 0, wait_sec)
        taken = list(_sent)
        _sent.clear()
        return taken


def not_recorded(tk: str, why: str) -> None:
    """Log that a forecast `tk`'s page was sent is not in the record; the next one is new."""
    log.warning("matrix call of %s sent to a page is not recorded: %s", tk, why)
    with _said_lock:
        for view in [view for view in _said if view[0] == tk]:
            del _said[view]


def _view(tk: str, answer: MatrixAnswer) -> tuple[str, str, tuple[str, ...]]:
    """Return the view `answer` is of: the ticker, its expiry and the strikes its rows show."""
    return tk, answer["expirationDate"], tuple(row["strikePrice_text"] for row in answer["rows"])


def issued(answer: MatrixAnswer) -> Mapping[str, object]:
    """Return the forecast `answer` issues: what tells two answers of a view apart.

    The answer itself, every number at the precision it was computed, each driver, reading,
    level and word the page shows, none chosen (the record once compared a selection of it,
    and a target's odds changed from 61.678% to 55% alone wrote no row: measured 2026-12-27),
    less the words that state an age, which change each second with nothing received: the
    chain's (`status_text`: on SPY's capture of 2026-10-07 the one value of an answer and
    its refresh a second later that differs), the stock book's (OWED_AGES, and the size said
    beside each reading of `agree`, the book's with its age) and each strike's option book's
    and last trade's (ROW_AGES). The numbers those words say are compared. Two answers that
    issue the same are one forecast, whoever was sent them; a change of anything else in it
    is another (guideline v1.1). A word of an age this leaves in costs a row a second, never
    a forecast.
    """
    owed = answer["obligations"]
    return {
        **{key: value for key, value in answer.items() if key != "status_text"},
        "obligations": {
            **{key: value for key, value in owed.items() if key not in OWED_AGES},
            "agree": [
                {key: value for key, value in part.items() if key != "agree_amount_text"}
                for part in owed["agree"]
            ],
        },
        "rows": [
            {key: value for key, value in row.items() if key not in ROW_AGES}
            for row in answer["rows"]
        ],
    }


#: the obligations' words that state the stock book's age (push.confluence._at_the_price)
OWED_AGES = frozenset({"book_age_text", "book_text"})
#: a row's words that state the age of its option books and of its last trade
#: (push.confluence: BookCells)
ROW_AGES = frozenset({"option_book_hover", "traded_now_age_text"})


def call_session(tk: str, now: datetime) -> tuple[str, datetime, datetime] | None:
    """Return (the ET date, the open, the close) of the session a call of `tk` at `now` is of.

    The one rule of when the matrix's answer is a call, for a page's and the quarter hour's:
    inside the regular session Schwab answered for the day (time_et.session), while the price
    is live (price_state, the one live rule) and the levels are (terrain_staleness, their one
    verdict: a matrix said on the last close's chain, as in the day's first round and after
    a start, or on an overdue one, is shown and is no forecast to grade). None otherwise:
    nothing is said as a call.
    """
    at = now.timestamp()
    if price_state(tk, at)[0] != LIVE or terrain_cache_get(tk, at)[1]["levels_state"] != LIVE:
        return None
    return regular_session(now)


def regular_session(now: datetime) -> tuple[str, datetime, datetime] | None:
    """Return (the ET date, the open, the close) of the regular session `now` is in; else None.

    The session is the one Schwab answered for the day (time_et.session).
    """
    today = et_date(now).isoformat()
    held = session(today)
    if held is None or not held.regular_hours:
        return None
    opened, closed = held.regular_hours[0][0], held.regular_hours[-1][1]
    if not opened <= now < closed:
        return None
    return today, opened, closed


def call_of(
    tk: str,
    now: datetime,
    answer: MatrixAnswer | MatrixUnavailable,
    read: tuple[float | None, str, float | None],
    commit: str | None,
    closes: datetime,
    *,
    followed: bool,
) -> CallSheet | None:
    """Return the call `answer` is: the matrix of its expiry said at `now` at the price `read`.

    The one producer of a call's record, for the answer a page was sent and for the quarter
    hour's (call_sheet): the record holds the answer itself, never a second run of it.
    `closes`: the close of the session the answer was a call of when it was said
    (call_session, asked once, then: the record's thread makes the call of an answer after
    newer prices have arrived, and what was issued stays a call). `followed`: a newer answer
    of its view was sent after it, so it is not the last call a page reads once the session is
    over, and the next expiry's strikes are not kept with it (answers_due). None when the answer
    is none.
    """
    spot, _source, traded = read
    if answer["available"] is False or spot is None:
        return None
    sheet: CallSheet = {
        **_sheet(answer, spot, now.timestamp()),
        "TRADE_TIME_MILLIS": None if traded is None else traded * 1000.0,
        "horizon_sec": (closes - now).total_seconds(),
        "model_version": MODEL_VERSION,
        "program_commit": commit,
        "inputs_missing": _inputs_missing(answer),
    }
    # an expiry that settles today is not the one the page reads once the session is over: the
    # next one's strikes are kept beside it, so their last values stand then
    later = expiry_after(tk, sheet["expirationDate"])
    if followed or later is None or expiration_day(sheet["expirationDate"]) != et_date(now):
        return sheet
    after = confluence_payload(tk, later, now, FIRST_VIEW_LOOKBACK, priced=read)
    if after["available"] is False:
        return sheet
    return {
        **sheet,
        "next_expiry": {
            "expirationDate": later,
            "strike_calls": [_strike_call(row) for row in after["rows"]],
        },
    }


def _inputs_missing(matrix: MatrixAnswer) -> list[str]:
    """Return why each input `matrix` reads is missing or partial, as it said it; none: whole."""
    owed = matrix["obligations"]
    said = [f"{key}: {owed[key]}" for key in INPUT_REASONS if owed[key]]
    shares = owed["by_close_shares_text"]
    if shares and "left out" in shares:
        said.append(f"by_close_shares_text: {shares}")
    return said


def _sheet(matrix: MatrixAnswer, spot: float, said_at: float) -> CallSheet:
    """Return what `matrix` says at the price `spot`, as the record keeps a call of `said_at`."""
    owed = matrix["obligations"]
    return {
        "call_ts": said_at,
        "expirationDate": matrix["expirationDate"],
        "LAST_PRICE": spot,
        "lean_up": owed["lean_up"],
        "lean_near_up": owed["lean_near_up"],
        "lean_priced_up": owed["lean_priced_up"],
        "lean_near_priced_up": owed["lean_near_priced_up"],
        "near_seconds": owed["near_seconds"],
        "near_end_ts": owed["near_end_ts"],
        "lean_without_said": owed["lean_without_said"],
        "lean_near_parts": owed["lean_near_parts"],
        "target_strike": owed["target_strike"],
        "wrong_if_strike": owed["wrong_if_strike"],
        "target_odds": owed["target_odds"],
        "target_priced_odds": owed["target_priced_odds"],
        "flow_push": owed["flow_push"],
        "flow_push_reason": owed["flow_push_reason"],
        "drift_dollars": owed["drift_dollars"],
        "move_left": owed["move_left"],
        "amplifier": owed["amplifier"],
        "into_verdict_way": owed["into_verdict_way"],
        "by_close": owed["by_close"],
        "by_close_share": owed["by_close_share"],
        "strike_calls": [_strike_call(row) for row in matrix["rows"]],
        "last_now": {
            "quote_flow": owed["quote_flow"],
            "quote_flow_text": owed["quote_flow_text"],
            "quote_flow_from_pct": owed["quote_flow_from_pct"],
            "quote_flow_width_pct": owed["quote_flow_width_pct"],
            "price_response": owed["price_response"],
            "price_response_text": owed["price_response_text"],
            "into_funds_said": owed["into_funds_said"],
            "into_funds_text": owed["into_funds_text"],
            "into_funds_tone": owed["into_funds_tone"],
            "into_funds_share": owed["into_funds_share"],
            "into_funds_share_text": owed["into_funds_share_text"],
            "day_move_ratio": owed["day_move_ratio"],
            "day_move_ratio_text": owed["day_move_ratio_text"],
            "opening_straddle_said": owed["opening_straddle_said"],
        },
    }


def _strike_call(row: TaggedRow) -> StrikeCall:
    """Return one row's odds as the record keeps them."""
    return {
        "strikePrice": row["strikePrice"],
        "touch_close": row["touch_close"],
        "touch_near": row["touch_near"],
        "touch_baseline": row["touch_baseline"],
        "touch_near_baseline": row["touch_near_baseline"],
        "touch_near_parts": row["touch_near_parts"],
        "touch_close_parts": row["touch_close_parts"],
        "hold_if_touched": row["hold_if_touched"],
        "hold_beyond": row["hold_beyond"],
        "hold_read": row["hold_read"],
        "hold_read_text": row["hold_read_text"],
        "last_row": {
            "touch_near": row["touch_near"],
            "touch_near_text": row["touch_near_text"],
            "bought_sold": row["bought_sold"],
            "bought_sold_text": row["bought_sold_text"],
            "bought_sold_from_pct": row["bought_sold_from_pct"],
            "bought_sold_width_pct": row["bought_sold_width_pct"],
            "bought_sold_est": row["bought_sold_est"],
            "bought_sold_est_text": row["bought_sold_est_text"],
            "bought_sold_est_from_pct": row["bought_sold_est_from_pct"],
            "bought_sold_est_width_pct": row["bought_sold_est_width_pct"],
        },
    }


class Tile(TypedDict):
    """One score's tile: its title, what it counts, and its verdict or why it has none yet."""

    tile_title: str
    tile_calls_text: str
    #: "9% better", "10 of 14 right"; None before a call is judged, with tile_reason
    tile_value_text: str | None
    #: "pos" ahead of the plain odds or a coin, "neg" behind; None not judged
    tile_tone: str | None
    tile_reason: str | None


def _tile(title: str, calls: str, said: str | None, tone: str | None, why: str) -> Tile:
    """Return a tile's head; a verdict not judged yet (`said` None) says `why`."""
    return {
        "tile_title": title,
        "tile_calls_text": calls,
        "tile_value_text": said,
        "tile_tone": tone,
        "tile_reason": None if said is not None else why,
    }


class ScoreTile(Tile):
    """A score of touch odds against the plain odds: both Brier scores, and each bar's width."""

    #: None, like its width, while no call is judged
    brier_text: str | None
    brier_width_pct: float | None
    brier_baseline_text: str | None
    brier_baseline_width_pct: float | None


class HoldTile(Tile):
    """Hold if touched: the touches called right of those there were, one square a touch."""

    #: what a coin would get: "a coin would get 7"
    tile_sub_text: str | None
    #: each touch in time order: "pos" called right, "neg" called wrong
    touch_tones: list[str]


class WayLine(TypedDict):
    """One call of a direction against the move that followed, in words.

    A call not judged says why in way_said_text, and its other four are None.
    """

    #: "Lean at 01:00 PM CT: up 52 → closed", "Into the close at 02:00 PM CT: took no side"
    way_said_text: str
    way_move_text: str | None
    #: "pos" up, "neg" down; None for a move of exactly 0
    way_move_tone: str | None
    way_right_text: str | None
    way_right_tone: str | None
    #: of the direction at 15 minutes: each call with the trade that graded it, a line each;
    #: None for any other line
    way_hover: str | None


class WayTile(Tile):
    """Direction: the lean, the into-the-close line and the net by the close, each as judged."""

    way_lines: list[WayLine]


class ChartDot(TypedDict):
    """One dot of said against happened: its place on both axes, its size and its score."""

    #: the odds said, from the plot's left
    at_x_pct: float
    #: the percent that happened, as a place from the plot's top: 0 is 100% happened
    at_y_pct: float
    dot_radius: float
    #: "near": within 15 minutes; "close": by the close
    dot_kind: str
    dot_hover: str


class Happened(TypedDict):
    """What the price did at one strike of a call after it; each None until the session is over."""

    #: "no", "yes, " and when the price first traded there, or "not known" (UNDETERMINED)
    touched_text: str | None
    #: "not reached", "held: turned back at 706.81", "broke: ran to 705.00", touched with no
    #: verdict and why (TOUCHED_UNJUDGED), or why the bars cannot tell (UNDETERMINED)
    did_text: str | None
    #: "right" or "wrong"; None where no hold was called or the strike was not reached
    did_right_text: str | None
    did_right_tone: str | None


class StrikeLine(Happened):
    """One strike of the sheet shown strike by strike: what was said, and what happened."""

    strikePrice: float
    strikePrice_text: str
    #: each None where the sheet said no odds
    said_touch_text: str | None
    said_hold_text: str | None
    hold_read: int | None
    hold_read_text: str | None
    record_grade_text: str
    record_grade_tone: str
    record_grade_reason: str


class DaySquare(TypedDict):
    """One day of the record: "pos" beat the plain odds, "neg" did not, "part" a partial day.

    None: even or not judged, or not marked yet.
    """

    day_tone: str | None
    day_hover: str


class TweakLine(TypedDict):
    """One number of the method tested: today's value, the record's, and what it asks for."""

    tweak_part: str
    tweak_test: str
    #: the green zone, the middle mark and the two dots along the gauge, each 0 to 100
    zone_from_pct: float
    zone_width_pct: float
    middle_at_pct: float
    today_at_pct: float | None
    record_at_pct: float | None
    #: each None while not measured: today's value, the full days' mean, and how many they are
    today_text: str | None
    record_text: str | None
    full_days_text: str | None
    #: "Proving", "OK", "Watch" or "Act"; None while no full day has measured it
    tweak_status: str | None
    #: "pos", "warn" or "neg"; None with no status, or Proving
    tweak_tone: str | None
    todo_text: str


class ReportCard(TypedDict):
    """The `report_card` panel: one ticker's session of calls, marked as far as it can be."""

    ticker: str
    #: "Fri Dec 11, after the close", "..., so far at 01:15 PM CT", or why there is no session
    session_text: str
    verdict_lead_text: str
    #: "pos" ahead today, "neg" behind; None even, or not judged
    verdict_tone: str | None
    verdict_rest_text: str
    near_tile: ScoreTile
    close_tile: ScoreTile
    hold_tile: HoldTile
    way_tile: WayTile
    chart_dots: list[ChartDot]
    #: "what was called at 01:00 PM CT, and what happened"; why when no sheet was said then
    strikes_said_text: str
    strike_lines: list[StrikeLine]
    record_days: list[DaySquare]
    #: how the tweak list is read, and the full days a line needs before it can ask for action
    tweak_rule_text: str
    tweak_lines: list[TweakLine]
    #: the dealer position's morning checks: "61% of strikes matched"; None with none yet
    position_match_text: str | None
    #: "chance alone gives 50% · range 55% to 67% · 6 mornings", or why there is no check
    position_match_said: str
    #: how each family's forward grade is read, or why no call holds one yet; and a line a
    #: family a score, this model's record with the session shown, each session on its hover
    family_rule_text: str
    family_lines: list[WayLine]


def _right(right: bool) -> str:
    """Return a judged verdict's tone: "pos" right, "neg" wrong."""
    return "pos" if right else "neg"


def _tone(good: bool | None) -> str | None:
    """Return a verdict's tone: "pos" good, "neg" not; None not judged."""
    return None if good is None else _right(good)


def _right_said(right: bool | None) -> str | None:
    """Return a call's verdict in a word: "right" or "wrong"; None not judged."""
    return None if right is None else "right" if right else "wrong"


def _score_tile(
    title: str, judged: Sequence[Judged], sheets: tuple[int, int], hourly: bool, why: str
) -> ScoreTile:
    """Return a touch score's tile: how much better or worse than the plain odds, both errors.

    Its calls are counted as the agreed report counts them: "286 calls: 26 windows × 11 strikes",
    or for the sheets read each hour (`hourly`) "66 calls: 11 strikes, read each hour"; the
    strikes are named only when every sheet called as many. `sheets`: the sheets read for it; when
    some of them said no odds, how many did is said: "15 of 26 windows", "3 of 6 hours"; and
    the calls the bars could not tell, said after the count and never scored:
    "· 4 undetermined".
    """
    read, unknown = sheets
    scored = score(judged)
    a_sheet = Counter(j.call_ts for j in judged)
    said_odds, sizes = len(a_sheet), set(a_sheet.values())
    even = count_noun_text(min(sizes), "strike", "strikes") if len(sizes) == 1 else ""
    some = "" if said_odds == read else f"{said_odds} of "
    if hourly:
        hours = some + count_noun_text(read, "hour", "hours") if some else "read each hour"
        made_up = ", ".join(part for part in (even, hours) if part)
    else:
        windows = some + count_noun_text(read, "window", "windows")
        made_up = " × ".join(part for part in (windows, even) if part)
    calls = count_noun_text(scored.calls_judged, "call", "calls")
    if read:
        calls += ": " + made_up
    if unknown:
        calls += f" · {unknown} undetermined"
    better = scored.better_pct
    said = None
    if better is not None:
        said = f"{fixed_text(abs(better), 0)}% {'better' if better >= 0 else 'worse'}"

    def width(brier: float | None) -> float | None:
        return None if brier is None else min(100.0, 100.0 * brier / COIN_BRIER)

    return {
        **_tile(title, calls, said, _tone(scored.beat), why),
        "brier_text": fixed_text(scored.brier, 3),
        "brier_width_pct": width(scored.brier),
        "brier_baseline_text": fixed_text(scored.brier_baseline, 3),
        "brier_baseline_width_pct": width(scored.brier_baseline),
    }


def _rights(rights: Sequence[bool]) -> tuple[str | None, str | None]:
    """Return ("10 of 14 right", its tone against a coin); (None, None) with none judged."""
    if not rights:
        return None, None
    return f"{sum(rights)} of {len(rights)} right", _right(2 * sum(rights) > len(rights))


def _hold_tile(held: Sequence[Touch], why: str) -> HoldTile:
    """Return the hold tile: the touches called right, a square each in time order."""
    said, tone = _rights([t.right for t in held])
    calls = f"{count_noun_text(len(held), 'touch', 'touches')} this session"
    return {
        **_tile("Hold if touched", calls, said, tone, why),
        # half of an odd count keeps its half: "a coin would get 6.5"
        "tile_sub_text": f"a coin would get {fixed_text(len(held) / 2.0, len(held) % 2)}"
        if held
        else None,
        "touch_tones": [_right(t.right) for t in held],
    }


def _clock(ts: float) -> str:
    """Return an instant's Central time of day: "01:00 PM CT"."""
    return ct_dated(ts, ts)


#: an issued call of the direction to the close, on its hover and on the tile
WAY_PENDING = (
    "pending the official close, which is not verified: the move shown is to the session's last "
    f"bar, a candidate, never scored; undetermined {CLOSE_VERIFY_DAYS} days after the session if "
    "still not verified"
)


def _way_line(said: str) -> WayLine:
    """Return a line of the direction tile that is `said` alone: no move and no standing."""
    return {
        "way_said_text": said,
        "way_move_text": None,
        "way_move_tone": None,
        "way_right_text": None,
        "way_right_tone": None,
        "way_hover": None,
    }


def _pending_line(said: str, way: Way, now: float) -> WayLine:
    """Return an issued call of a direction to the close in words: `said`, and where it stands.

    Its move to the session's last bar is shown as a candidate; it is pending the verified
    official close, undetermined past the deadline at `now`
    (calc.matrix_report.close_lapsed), and never right or wrong by that bar.
    """
    moved = way.move_after
    lapsed = close_lapsed(way.call_ts, now)
    return {
        "way_said_text": said,
        "way_move_text": None if moved is None else _moved_text(moved),
        "way_move_tone": _tone(None if not moved else moved > 0),
        "way_right_text": ENDED_UNDETERMINED if lapsed else ENDED_PENDING,
        "way_right_tone": None,
        "way_hover": CLOSE_LAPSED if lapsed else WAY_PENDING,
    }


#: an issued call of the direction to the close the verified official close settled
WAY_SETTLED = (
    "settled by the session's official close: Schwab's closing price of the session, sent the "
    "next morning and equal to the close of Schwab's daily candle of the session"
)


def _closed_line(said: str, said_up: bool, moved: float) -> WayLine:
    """Return an issued call of a direction the official close settled in words: `said`, then.

    Its move to the verified official close, and whether its side was the side the price
    ended (calc.matrix_report.closed_right); at the call's own price it is tied: counted,
    never scored.
    """
    right = closed_right(said_up, moved)
    return {
        "way_said_text": said,
        "way_move_text": _moved_text(moved),
        "way_move_tone": _tone(None if not moved else moved > 0),
        "way_right_text": ENDED_SAID[ENDED_TIED] if right is None else _right_said(right),
        "way_right_tone": _tone(right),
        "way_hover": WAY_SETTLED,
    }


def _moved_text(moved: float) -> str:
    """Return a move in words: "up 0.48", "down 4.02", "unchanged 0.00"."""
    side = "unchanged" if moved == 0 else "up" if moved > 0 else "down"
    return f"{side} {fixed_text(abs(moved), 2)}"


def _lean_said(sheet: CallSheet, said_up: bool) -> str | None:
    """Return the odds the lean gave the side it took: "52", "62"; None when not known."""
    up = sheet["lean_up"]
    return None if up is None else fixed_text(up if said_up else lean_down(up), 0)


def _net_said(sheet: CallSheet, _said_up: bool) -> str | None:
    """Return the net's size: its dollars, then its share of a normal close when known."""
    net, share = sheet.get("by_close"), sheet.get("by_close_share")
    parts = [
        None if net is None else dollars_text(abs(net)),
        None if share is None else f"{fixed_text(share, 0)}% of a normal close",
    ]
    return ", ".join(part for part in parts if part is not None) or None


def _no_more(_sheet: CallSheet, _said_up: bool) -> str | None:
    """Return nothing: the call says its side alone."""
    return None


#: the calls of a direction: its name, the seconds before the close it is said, what its move
#: is read to, and what it says after its side (the lean its odds, the net its size)
WAY_CALLS = (
    (WAY_LEAN, BY_STRIKE_SEC, "closed", _lean_said),
    (WAY_INTO, CLOSING_SEC, "last half hour", _no_more),
    (WAY_NET, CLOSING_SEC, "last half hour", _net_said),
)


def _way_lines(
    ways: Sequence[Way], sheets: Sequence[CallSheet], closed: float, now: float
) -> list[WayLine]:
    """Return the direction tile's lines once the session is over: the lean, then the other.

    Each says its issued call (`ways`) settled by the verified official close (_closed_line) or
    pending it (_pending_line), or that the call
    took no side (a lean not known or even, an into-the-close line that named none, a net not
    known or 0), or that none was recorded then. The lean says the odds of the side it took
    ("up 52", "down 62"), the net its dollars and their share of a normal close.
    """
    judged = {way.call_ts: way for way in ways}
    lines: list[WayLine] = []
    for name, before, then, more in WAY_CALLS:
        sheet = sheet_at(sheets, closed - before)
        if sheet is None:
            said = f"{name}: no call was recorded at {_clock(closed - before)}"
            lines.append(_way_line(said))
            continue
        said = f"{name} at {_clock(sheet['call_ts'])}: "
        if sheet["call_ts"] not in judged:
            lines.append(_way_line(said + "took no side"))
            continue
        way = judged[sheet["call_ts"]]
        words = ["up" if way.said_up else "down", more(sheet, way.said_up)]
        said += " ".join(word for word in words if word is not None)
        said = f"{said} → {then}"
        moved = way.move_after
        if way.close_verified and moved is not None:
            lines.append(_closed_line(said, way.said_up, moved))
        else:
            lines.append(_pending_line(said, way, now))
    return lines


def _close_way_stands(call: CloseWay, close: float | None, now: float) -> str:
    """Return where a call of a direction to the close stands at `now`, in a word.

    Right or wrong by the verified official `close` (calc.matrix_report.closed_right), tied
    at the call's own price; with no close verified, pending, and undetermined past the
    deadline (calc.matrix_report.close_lapsed).
    """
    if close is None:
        return ENDED_UNDETERMINED if close_lapsed(call["call_ts"], now) else ENDED_PENDING
    right = closed_right(call["said_up"], close - call["LAST_PRICE"])
    return ENDED_TIED if right is None else "right" if right else "wrong"


def _close_way_said(call: CloseWay, close: float | None, stands: str) -> str:
    """Return one session's call of a direction to the close with what settled it, in words.

    With no close verified it says so and where the call `stands`: pending, or undetermined.
    """
    side = "up" if call["said_up"] else "down"
    odds = [
        f"{said} {fixed_text(up, 0)}% up"
        for said, up in (
            ("the lean", call.get("lean_up")),
            (OPTIONS_OWN, call.get("lean_priced_up")),
        )
        if up is not None
    ]
    said = (
        f"{day_text(et_date(call['call_ts']))}: said {side} from {price_text(call['LAST_PRICE'])}"
    )
    if odds:
        said += f" ({', '.join(odds)})"
    if close is None:
        return f"{said}: the official close is not verified, {stands}"
    return f"{said} → official close {price_text(close)}: {stands}"


def _close_way_lines(days: Sequence[DayMark], now: float) -> list[WayLine]:
    """Return each call of a direction to the close over the record, a line a call; none unsaid.

    Of the sessions marked under the model's version that kept their calls
    (DayMark.close_ways), each as its verified official close settles it (`CLOSE_PRICE`,
    calc.matrix_report.settled_day): those right, of those the close told, with what a coin
    gives (sign_test_tail); those tied at the call's price; those pending the close; and those
    past the deadline, undetermined. Each session's call is on the line's hover.
    """
    lines: list[WayLine] = []
    for name in (WAY_LEAN, WAY_INTO, WAY_NET):
        calls = [
            (call, day.get("CLOSE_PRICE"))
            for day in days
            if "close_ways" in day
            for call in day["close_ways"]
            if call["way_call"] == name
        ]
        if not calls:
            continue
        stood = [(call, close, _close_way_stands(call, close, now)) for call, close in calls]
        count = Counter(stands for _call, _close, stands in stood)
        told = count["right"] + count["wrong"]
        said = [f"{count_noun_text(len(calls), 'call', 'calls')} said"]
        if told:
            chance = fixed_text(100.0 * sign_test_tail(count["right"], told), 0)
            said.append(
                f"{told} graded · {count['right']} right (a coin gives {count['right']} or "
                f"more {chance}% of the time)"
            )
        kept, squared, priced = lean_errors(
            (call, stands == "right")
            for call, _close, stands in stood
            if stands in ("right", "wrong")
        )
        if kept:
            of = "" if kept == told else f", of the {kept} whose odds the mark kept"
            said.append(_error_said(squared, priced, kept) + of)
        said += [
            f"{count[key]} {what}"
            for key, what in (
                (ENDED_TIED, ENDED_SAID[ENDED_TIED]),
                (ENDED_PENDING, "pending the official close"),
                (ENDED_UNDETERMINED, CLOSE_LAPSED),
            )
            if count[key]
        ]
        sessions = count_noun_text(len(calls), "session", "sessions")
        line = _way_line(f"{name}, this model's record ({sessions}): " + " · ".join(said))
        hover = "\n".join(_close_way_said(call, close, stands) for call, close, stands in stood)
        lines.append({**line, "way_hover": hover})
    return lines


#: a call that waited for the official close past the deadline (calc.matrix_report.close_outcome)
CLOSE_LAPSED = (
    f"undetermined (the official close was not verified within {CLOSE_VERIFY_DAYS} days of the "
    "session): never scored"
)

#: a call of the direction not scored, in words, by why (calc.matrix_report._near_way)
ENDED_SAID = {
    ENDED_UP: "up",
    ENDED_DOWN: "down",
    ENDED_TIED: "tied at the call's price: counted, never scored",
    ENDED_STALE: (
        f"stale, more than {fixed_text(TRADE_AGED_SEC, 0)} s old at the end: counted, never scored"
    ),
    ENDED_MISSING: "no trade of the day is held at or before the end: counted, never scored",
    ENDED_PENDING: (
        "pending the official close, which is not verified: that trade is a candidate, never "
        f"scored; undetermined {CLOSE_VERIFY_DAYS} days after the session if still not verified"
    ),
    ENDED_UNDETERMINED: CLOSE_LAPSED,
}


#: the first-touch call (the setup) on the report card, and a call the bars cannot tell
FIRST_NAME = "Setup: the target strike traded before the strike that proves it wrong"
FIRST_UNTOLD_SAID = (
    "the 1-minute bars cannot tell (both strikes in one bar, the call's own minute, or a "
    "minute not held): counted, never scored"
)

#: why a call is not read yet, by its window: a whole 15 minutes, or the time left to the close
UNREAD_QUARTER = (
    "not scored (its 15 minutes are not over, run past the close, or end at the close: pending "
    "the official close, not verified)"
)
UNREAD_CLOSING = (
    "pending the official close (not verified: none is scored by the last trade; undetermined "
    f"{CLOSE_VERIFY_DAYS} days after the session if still not verified)"
)


def _error_said(squared: float, priced: float | None, graded: int) -> str:
    """Return the Brier score of `graded` calls beside the baseline's on the same calls.

    `squared`, `priced`: the calls' squared errors summed, and the options' own odds' of
    the same calls; with none (None) the baseline is what 50% said of each scores,
    COIN_BRIER.
    """
    beside = (
        f"{fixed_text(COIN_BRIER, 3)} for 50% said of the same calls"
        if priced is None
        else f"{fixed_text(priced / graded, 3)} for the options' own odds of the same calls"
    )
    return f"error {fixed_text(squared / graded, 3)} against {beside}"


def _ways_words(day: NearWayDay, unread: str = UNREAD_QUARTER, lapsed: int = 0) -> str:
    """Return a NearWayDay in words: said, graded with its coverage, right, error, the rest.

    The error is the Brier score of the graded calls beside the options' own odds' of the
    same calls (the smile alone, NearWayDay.ways_priced_squared_error), or, where a graded
    call holds no such odds, what 50% said of each scores, COIN_BRIER. Those not scored are
    counted by why; `lapsed` of them waited for the official close past the deadline and are
    undetermined; the rest are not read, in `unread`'s words: a window not yet over, or one
    that runs past the close.
    """
    said, graded = day["ways_said"], day["ways_marked"]
    left = [
        (day["ways_tied"], "tied at the call's price"),
        (
            day["ways_stale"],
            f"stale (the latest trade over {fixed_text(TRADE_AGED_SEC, 0)} s old at the end)",
        ),
        (day["ways_missing"], "with no trade held at the end"),
    ]
    left.append((lapsed, CLOSE_LAPSED))
    waiting = said - graded - sum(n for n, _what in left)
    scored = (
        [
            f"{graded} graded ({fixed_text(100.0 * graded / said, 0)}% of them)",
            f"{day['ways_right']} right",
            _error_said(day["ways_squared_error"], day.get("ways_priced_squared_error"), graded),
        ]
        if graded
        else ["none graded yet"]
    )
    rest = [f"{n} {what}" for n, what in [*left, (waiting, unread)] if n]
    return " · ".join([f"{count_noun_text(said, 'call', 'calls')} said", *scored, *rest])


def _near_way_said(way: NearWay, now: float) -> str:
    """Return one call of the direction with what graded it: the trade, its time and its age.

    As it stands at `now`: one that waited for the official close past the deadline is
    undetermined (calc.matrix_report.close_outcome).
    """
    up = way["lean_near_up"]
    side = "up" if up > 50.0 else "down" if up < 50.0 else "even"
    trade = [
        f"{price_text(price)} traded {ct_time(at_ms / 1000.0)}, {fixed_text(age, 1)} s "
        "before the end"
        for price, at_ms, age in [(way["ended_price"], way["ended_trade_ms"], way["ended_age_sec"])]
        if price is not None and at_ms is not None and age is not None
    ]
    if "CLOSE_PRICE" in way:  # settled by the verified official close, never by that trade
        trade = [f"official close {price_text(way['CLOSE_PRICE'])}"]
    return (
        f"{ct_time(way['call_ts'])}: said {side} {fixed_text(max(up, lean_down(up)), 1)}% from "
        f"{price_text(way['LAST_PRICE'])} → "
        + ": ".join([*trade, ENDED_SAID[close_outcome(way, now)]])
    )


def _ways_summed(days: Sequence[NearWayDay]) -> NearWayDay:
    """Return `days` summed, field by field: several sessions as one.

    The options' own odds' error is summed only when every session with a marked call holds
    it: a baseline over some of the calls is not the baseline of all of them.
    """
    summed: NearWayDay = {
        "ways_said": sum(day["ways_said"] for day in days),
        "ways_marked": sum(day["ways_marked"] for day in days),
        "ways_right": sum(day["ways_right"] for day in days),
        "ways_squared_error": sum(day["ways_squared_error"] for day in days),
        "ways_tied": sum(day["ways_tied"] for day in days),
        "ways_stale": sum(day["ways_stale"] for day in days),
        "ways_missing": sum(day["ways_missing"] for day in days),
    }
    marked = [day for day in days if day["ways_marked"]]
    priced = [
        day["ways_priced_squared_error"] for day in marked if "ways_priced_squared_error" in day
    ]
    if marked and len(priced) == len(marked):
        summed["ways_priced_squared_error"] = sum(priced)
    return summed


#: the near calls graded apart from the model's whole 15 minutes: each mark's field, its name
NEAR_GROUPS: tuple[tuple[str, str, str], ...] = (
    ("closing_near", "Direction to the close, called inside the last 15 minutes", UNREAD_CLOSING),
    ("part_out_near", "Direction at 15 minutes, the model run with a part out", UNREAD_QUARTER),
)


def _groups_apart(day: DayMark) -> dict[str, NearGroup]:
    """Return a mark's near groups graded apart, by field; a mark made before one holds none."""
    held: dict[str, NearGroup] = {}
    if "closing_near" in day:
        held["closing_near"] = day["closing_near"]
    if "part_out_near" in day:
        held["part_out_near"] = day["part_out_near"]
    return held


def _group_lines(
    said_of: tuple[str, str],
    today: tuple[NearWayDay, Sequence[NearWay]],
    before: Sequence[tuple[NearWayDay, Sequence[NearWay]]],
    now: float,
    counted: bool = True,
) -> list[WayLine]:
    """Return one group of near calls as two lines, this session and the record; none unsaid.

    The session's line sums its calls (_ways_words), each call on the line's hover with the
    trade that graded it, Schwab's time of it and its age at the end (_near_way_said). The
    record is that session, while it is `counted` (_shown_mark), with every other marked
    under the model's version, as one; a session that said no such call is none of it, and
    with none in it the record has no line. Each as it stands at `now`: a call that waited
    for the official close past the deadline is counted undetermined (lapsed_ways).
    """
    name, unread = said_of
    summed, ways = today
    of_record = (*before, today) if counted else before
    said = [(day, its) for day, its in of_record if day["ways_said"]]
    if not said and not summed["ways_said"]:
        return []
    session: WayLine = {
        **_way_line(
            f"{name}, this session: " + _ways_words(summed, unread, lapsed_ways(ways, now))
        ),
        "way_hover": "\n".join(_near_way_said(way, now) for way in ways) if ways else None,
    }
    if not said:
        return [session]
    sessions = count_noun_text(len(said), "session", "sessions")
    record = _ways_words(
        _ways_summed([day for day, _its in said]),
        unread,
        sum(lapsed_ways(its, now) for _day, its in said),
    )
    return [session, _way_line(f"{name}, this model's record ({sessions}): {record}")]


def _shown_mark(
    record: tuple[Sequence[DayMark], str | None, float],
) -> tuple[list[DayMark], DayMark | None, bool]:
    """Return (the model's other marked sessions, the shown session's own mark, if it counts).

    `record`: every marked session, the ET date of the session shown, and the instant the
    card is read. The session shown is read from its own mark once it has one, as it was
    graded, whatever version of the model made its calls: the day's trades are held only for
    the day, so graded again on a later day none of its calls has a trade at its end. It is
    of the model's record while it has no mark yet or its mark is of the model's version now;
    a session another version made grades the formulas that made its calls (operator
    2026-12-26) and is none of this model's record. The others of the record are the
    sessions marked under the model's version now.
    """
    days, shown, _read_at = record
    own = next((day for day in days if day["call_et_date"] == shown), None)
    others = [day for day in days if day is not own and day.get("model_version") == MODEL_VERSION]
    return others, own, own is None or own.get("model_version") == MODEL_VERSION


def _near_way_lines(
    done: Marked, record: tuple[Sequence[DayMark], str | None, float]
) -> list[WayLine]:
    """Return the near calls of the direction as lines of the direction tile, group by group.

    `record`: every marked session, the ET date of the session shown, and the instant the
    card is read. That session is read from its own mark once it has one, as it was graded,
    and is of the record while it counts (_shown_mark). Before it has one it is graded now,
    from the trades held (`done`). First the model's calls of a whole 15 minutes; then, each
    apart and never
    summed with them (NEAR_GROUPS): the same calls with the order flow's push, the calls of
    the time left inside the last 15 minutes, graded to the close, and those with the push.
    """
    others, own, counted = _shown_mark(record)
    read_at = record[2]
    marks = [
        (day["near_way_day"], day["near_ways"])
        for day in others
        if "near_way_day" in day and "near_ways" in day
    ]
    graded = (near_way_day(done.near_ways, done.near_ways_said), done.near_ways)
    if own is not None and "near_way_day" in own and "near_ways" in own:
        graded = (own["near_way_day"], own["near_ways"])
    lines = _group_lines(
        ("Direction at 15 minutes", UNREAD_QUARTER), graded, marks, read_at, counted
    )
    apart = [_groups_apart(day) for day in others]
    now: dict[str, NearGroup] = {
        "closing_near": done.closing_near,
        "part_out_near": done.part_out_near,
    }
    if own is not None:
        now.update(_groups_apart(own))
    for key, name, unread in NEAR_GROUPS:
        lines += _group_lines(
            (name, unread),
            (now[key]["near_way_day"], now[key]["near_ways"]),
            [(held[key]["near_way_day"], held[key]["near_ways"]) for held in apart if key in held],
            read_at,
            counted,
        )
    return lines


def _firsts_words(day: FirstDay) -> str:
    """Return a FirstDay in words: said, graded with its coverage, right, error, the rest.

    The error is the Brier score of the graded calls beside the options' own odds' of the
    same calls (the smile alone, FirstDay.firsts_priced_squared_error), or, where a graded
    call holds no such odds, what 50% said of each scores, COIN_BRIER. Those not scored are
    counted by why; the rest still wait for a touch.
    """
    said, graded = day["firsts_said"], day["firsts_marked"]
    left = [
        (day["firsts_neither"], "with neither strike traded by the close (counted, never scored)"),
        (day["firsts_untold"], FIRST_UNTOLD_SAID),
    ]
    waiting = said - graded - sum(n for n, _what in left)
    scored = (
        [
            f"{graded} graded ({fixed_text(100.0 * graded / said, 0)}% of them)",
            f"{day['firsts_right']} right",
            _error_said(
                day["firsts_squared_error"], day.get("firsts_priced_squared_error"), graded
            ),
        ]
        if graded
        else ["none graded yet"]
    )
    rest = [f"{n} {what}" for n, what in [*left, (waiting, "waiting for a touch")] if n]
    return " · ".join([f"{count_noun_text(said, 'call', 'calls')} said", *scored, *rest])


def _first_said(call: FirstCall) -> str:
    """Return one first-touch call with what graded it: the strike traded first and when."""
    target, wrong = strike_text(call["target_strike"]), strike_text(call["wrong_if_strike"])
    touched = [ct_time(at) for at in (call["first_touch_ts"],) if at is not None]
    ended = {
        FIRST_TARGET: f"{target} traded first: right",
        FIRST_WRONG: f"{wrong} traded first: wrong",
        FIRST_NEITHER: "neither traded by the close: counted, never scored",
        FIRST_UNTOLD: FIRST_UNTOLD_SAID,
    }[call["first_touched"]]
    return (
        f"{ct_time(call['call_ts'])}: said {target} before {wrong} "
        f"{fixed_text(call['target_odds'], 1)}% from {price_text(call['LAST_PRICE'])} → "
        + ", ".join([*touched, ended])
    )


def _firsts_summed(days: Sequence[FirstDay]) -> FirstDay:
    """Return `days` summed, field by field: several sessions as one.

    The options' own odds' error is summed only when every session with a marked call holds
    it: a baseline over some of the calls is not the baseline of all of them.
    """
    summed: FirstDay = {
        "firsts_said": sum(day["firsts_said"] for day in days),
        "firsts_marked": sum(day["firsts_marked"] for day in days),
        "firsts_right": sum(day["firsts_right"] for day in days),
        "firsts_squared_error": sum(day["firsts_squared_error"] for day in days),
        "firsts_neither": sum(day["firsts_neither"] for day in days),
        "firsts_untold": sum(day["firsts_untold"] for day in days),
    }
    marked = [day for day in days if day["firsts_marked"]]
    priced = [
        day["firsts_priced_squared_error"] for day in marked if "firsts_priced_squared_error" in day
    ]
    if marked and len(priced) == len(marked):
        summed["firsts_priced_squared_error"] = sum(priced)
    return summed


def _first_lines(
    done: Marked, record: tuple[Sequence[DayMark], str | None, float]
) -> list[WayLine]:
    """Return the first-touch calls (the setup) as two lines: this session and the record.

    `record`: as _near_way_lines reads it. The session shown is read from its own mark once
    it has one, as it was graded; before then it is graded now, from the bars held (`done`).
    Each call is on the session line's hover with the strike that traded first and when
    (_first_said). The record is that session, while it counts (_shown_mark), with every
    other marked under the model's version, as one; a session that said no such call is none
    of it, and with none in it the record has no line.
    """
    others, own, counted = _shown_mark(record)
    summed, calls = first_day(done.first_calls, done.firsts_said), done.first_calls
    if own is not None and "first_day" in own and "first_calls" in own:
        summed, calls = own["first_day"], own["first_calls"]
    said = [day["first_day"] for day in others if "first_day" in day and "first_calls" in day]
    said = [day for day in (*said, *([summed] if counted else [])) if day["firsts_said"]]
    if not said and not summed["firsts_said"]:
        return []
    session: WayLine = {
        **_way_line(f"{FIRST_NAME}, this session: " + _firsts_words(summed)),
        "way_hover": "\n".join(_first_said(call) for call in calls) if calls else None,
    }
    if not said:
        return [session]
    sessions = count_noun_text(len(said), "session", "sessions")
    record_line = _way_line(
        f"{FIRST_NAME}, this model's record ({sessions}): " + _firsts_words(_firsts_summed(said))
    )
    return [session, record_line]


#: the READ's forward grade on the report card (calc.level_read.followed)
READ_NAME = "READ, held or failed at a level"
READ_RULE = (
    "went on = a trade as far again beyond the quote's middle as the middle stood from the "
    "level, before any trade back across the level; equally far each way, so a coin gives half"
)


def _reads_words(day: ReadsDay) -> str:
    """Return a ReadsDay in words: said, told each way, the chance of that many by a coin.

    The chance is the sign test's (calc.matrix_report.sign_test_tail): of the READs told, that
    many or more going on by a fair coin. Those neither way yet are counted as open.
    """
    said, on, back = day["reads_said"], day["reads_went_on"], day["reads_came_back"]
    told = on + back
    scored = (
        [
            f"{on} went on",
            f"{back} came back across the level first",
            f"a coin gives {on} or more of {told} "
            f"{fixed_text(100.0 * sign_test_tail(on, told), 0)}% of the time",
        ]
        if told
        else ["none told yet"]
    )
    rest = [f"{n} {what}" for n, what in [(said - told, "still open")] if n]
    return " · ".join([f"{count_noun_text(said, 'READ', 'READs')} said", *scored, *rest])


def _read_said(read: ReadFollowed) -> str:
    """Return one held or failed READ with what followed: the trade that told it and when."""
    said = (
        f"{ct_time(read['read_ts'])}: {strike_text(read['read_level'])} {read['read_state']}, "
        f"price {read['read_side']}, middle {price_text(read['read_mid'])} → "
    )
    price, at_ms = read["read_followed_price"], read["read_followed_ms"]
    if price is None or at_ms is None:
        return said + "still open"
    return said + f"{price_text(price)} traded {ct_time(at_ms / 1000.0)}: {read['read_followed']}"


def _reads_summed(days: Sequence[ReadsDay]) -> ReadsDay:
    """Return `days` summed, field by field: several sessions of one rule's version as one."""
    return {
        "read_version": READ_VERSION,
        "reads_said": sum(day["reads_said"] for day in days),
        "reads_went_on": sum(day["reads_went_on"] for day in days),
        "reads_came_back": sum(day["reads_came_back"] for day in days),
    }


def _read_lines(tk: str, days: Sequence[DayMark], shown: str | None) -> list[WayLine]:
    """Return the READ's forward grade as two lines: this session and the record.

    The session shown is read from its own mark once it has one, as it stood then; before
    then from the READs and trades the program holds of it now
    (app.options.order_flow.state.reads_followed). Each READ is on the session line's hover
    with the trade that told it. The record is that session with every other marked under
    the READ's version now, as one; with no READ said in any, no line.
    """
    marks = [
        (day["call_et_date"], day["reads_day"], day["reads_followed"])
        for day in days
        if "reads_day" in day
        and "reads_followed" in day
        and day["reads_day"]["read_version"] == READ_VERSION
    ]
    kept = [(summed, reads) for call_et_date, summed, reads in marks if call_et_date == shown]
    live = [reads_followed(tk, day) for day in (shown,) if day is not None and not kept]
    summed, reads = kept[0] if kept else (reads_day(live[0]), live[0]) if live else (None, [])
    said = [day for call_et_date, day, _reads in marks if call_et_date != shown]
    said = [day for day in [*said, summed] if day is not None and day["reads_said"]]
    if summed is None or not said:
        return []
    sessions = count_noun_text(len(said), "session", "sessions")
    return [
        {
            **_way_line(f"{READ_NAME}, this session ({READ_RULE}): " + _reads_words(summed)),
            "way_hover": "\n".join(_read_said(read) for read in reads) if reads else None,
        },
        _way_line(
            f"{READ_NAME}, this rule's record ({sessions}): " + _reads_words(_reads_summed(said))
        ),
    ]


FAMILY_RULE = (
    "Each family of the model against the same run without it, on the same calls and the "
    "same draws (est.): the error is the Brier score, lower is better, so a family earns its "
    "place where the error is lower with it. Graded forward, never fitted; a call holds a "
    "family's points from 2026-12-28."
)
NO_FAMILY_GRADED = (
    "No graded call of this model's version holds a family's points yet: they are kept with "
    "each call from 2026-12-28 and graded as its window passes, and a session another version "
    "of the model made is none of this record."
)


def _family_session(day: FamilyDay) -> str:
    """Return one session's FamilyDay in words: its calls, the error with and without."""
    calls = day["family_calls"]
    return (
        f"{count_noun_text(calls, 'call', 'calls')} · error "
        f"{fixed_text(day['family_squared_error'] / calls, 3)} with it, "
        f"{fixed_text(day['family_without_squared_error'] / calls, 3)} without it"
    )


def _family_words(graded: Sequence[FamilyDay]) -> str:
    """Return a family's sessions of one score as one record, in words.

    The calls and both errors summed over `graded` (each with a call), then the sessions the
    error was lower with the family, of those it differed in, with what a coin gives
    (sign_test_tail); the sessions it was the same in are counted after.
    """
    calls = sum(day["family_calls"] for day in graded)
    with_it = sum(day["family_squared_error"] for day in graded)
    without = sum(day["family_without_squared_error"] for day in graded)
    lower = sum(day["family_squared_error"] < day["family_without_squared_error"] for day in graded)
    higher = sum(
        day["family_squared_error"] > day["family_without_squared_error"] for day in graded
    )
    told = lower + higher
    said = [
        f"{count_noun_text(calls, 'graded call', 'graded calls')}",
        f"error {fixed_text(with_it / calls, 3)} with it, {fixed_text(without / calls, 3)} "
        "without it",
    ]
    if told:
        said.append(
            f"lower with it on {lower} of {count_noun_text(told, 'session', 'sessions')} (a "
            f"coin gives {lower} or more {fixed_text(100.0 * sign_test_tail(lower, told), 0)}% "
            "of the time)"
        )
    same = len(graded) - told
    if same:
        said.append(f"the same on {same}")
    return " · ".join(said)


def _family_lines(
    done: Marked, record: tuple[Sequence[DayMark], str | None, float]
) -> list[WayLine]:
    """Return each family's forward grade, a line a family a score; none with no call of it.

    `record`: as _near_way_lines reads it. The session shown is read from its own mark once
    it holds its families, as it was graded; before then from the calls graded now (`done`).
    Each line is the record with that session, while it counts (_shown_mark), as one; each
    session of it on the hover.
    """
    others, own, counted = _shown_mark(record)
    shown = record[1]
    sessions = [(day["call_et_date"], day["family_days"]) for day in others if "family_days" in day]
    if shown is not None and counted:
        graded = family_days(done)
        if own is not None and "family_days" in own:
            graded = own["family_days"]
        sessions.append((shown, graded))
    lines: list[WayLine] = []
    for graded_in in FAMILY_SCORES:
        for family in FAMILIES:
            graded = [
                (call_et_date, day)
                for call_et_date, its in sessions
                for day in its
                if (day["family_graded"], day["family_score"]) == (family, graded_in)
                and day["family_calls"]
            ]
            if not graded:
                continue
            name = f"{FAMILY_SAID[family][:1].upper()}{FAMILY_SAID[family][1:]}"
            line = _way_line(
                f"{name}, {graded_in}, this model's record "
                f"({count_noun_text(len(graded), 'session', 'sessions')}): "
                + _family_words([day for _, day in graded])
            )
            hover = "\n".join(
                f"{day_text(date.fromisoformat(day_of))}: {_family_session(day)}"
                for day_of, day in graded
            )
            lines.append({**line, "way_hover": hover})
    return lines


def _way_tile(
    done: Marked,
    sheets: Sequence[CallSheet],
    read: tuple[Hours | None, str],
    record: tuple[Sequence[DayMark], str | None, float],
    reads: list[WayLine],
) -> WayTile:
    """Return the direction tile: the lean, the into-the-close line and the net by the close.

    `read`: the session's hours by its own clock, bars held or not, and why nothing is judged
    when they are not. Once it is over each call has its line. The direction at 15 minutes has its
    own lines as its calls' windows pass (_near_way_lines, from `record`), and the setup
    its own as its strikes trade (_first_lines); `reads`: the READ's own lines, last
    (_read_lines). The tile counts the calls by the close the verified official close has
    settled (WAY_SETTLED), a tie among none of them; until then each is pending (WAY_PENDING)
    and none is counted. How they stand stays on the count's hover, and their record over the
    sessions has its own lines (_close_way_lines).
    """
    hours, why = read
    ways = done.ways_pending
    calls = "the lean, the into-the-close line, and the net by the close"
    lines = (
        []
        if hours is None or not hours.day_over
        else _way_lines(ways, sheets, hours.closed, record[2])
    )
    settled = [
        closed_right(way.said_up, way.move_after)
        for way in ways
        if way.close_verified and way.move_after is not None
    ]
    said, tone = _rights([right for right in settled if right is not None])
    stands = WAY_SETTLED if any(way.close_verified for way in ways) else WAY_PENDING
    return {
        **_tile("Direction", calls, said, tone, why),
        "tile_reason": stands if ways else why,
        "way_lines": lines
        + _close_way_lines(
            [day for day in record[0] if day.get("model_version") == MODEL_VERSION], record[2]
        )
        + _near_way_lines(done, record)
        + _first_lines(done, record)
        + reads,
    }


def _dots(judged: Sequence[Judged], kind: str, name: str) -> list[ChartDot]:
    """Return `judged`'s dots of said against happened, each sized by its calls."""
    return [
        {
            "at_x_pct": dot.said_pct,
            "at_y_pct": 100.0 - dot.happened_pct,
            "dot_radius": dot.dot_radius,
            "dot_kind": kind,
            "dot_hover": f"{name}: said about {fixed_text(dot.said_pct, 0)}%, happened "
            f"{fixed_text(dot.happened_pct, 0)}% of "
            f"{count_noun_text(dot.dot_calls, 'call', 'calls')}",
        }
        for dot in calibration(judged)
    ]


#: a strike's line before the session is over: what happened is not known yet
NOT_KNOWN_YET: Happened = {
    "touched_text": None,
    "did_text": None,
    "did_right_text": None,
    "did_right_tone": None,
}


#: what a touched strike with no verdict says, by whether the call said its odds of a hold: with
#: them said, the call lists no strike past this one, so a break cannot be told from a hold
TOUCHED_UNJUDGED = {
    False: "touched: no hold was called",
    True: "touched: not judged (the call's last strike, or a minute after the touch is not held)",
}
#: what a strike says where the bars cannot tell whether it was touched (window_touch): the
#: score counts the same call undetermined
UNDETERMINED: Happened = {
    "touched_text": "not known",
    "did_text": "undetermined: a minute is not held, or the minute at the call traded here",
    "did_right_text": None,
    "did_right_tone": None,
}


def _happened(
    call: StrikeCall, told: tuple[Mapping[float, float], frozenset[float]], touch: Touch | None
) -> Happened:
    """Return what the price did at `call`'s strike once the session is over.

    `told`: the strikes the price traded at, each with when, and those the bars cannot tell
    (touched_at); `touch`: this strike's touch where its hold could be judged (touches_of),
    else None: no verdict.
    """
    touched, undetermined = told
    strike = call["strikePrice"]
    if strike in undetermined:
        return UNDETERMINED
    if strike not in touched:
        did = "not reached"
    elif touch is not None:
        did = (
            f"held: turned back at {price_text(touch.price_reached)}"
            if touch.strike_held
            else f"broke: ran to {strike_text(touch.strike_beyond)}"
        )
    else:
        did = TOUCHED_UNJUDGED[call["hold_if_touched"] is not None]
    right = None if touch is None else touch.right
    return {
        "touched_text": f"yes, {_clock(touched[strike])}" if strike in touched else "no",
        "did_text": did,
        "did_right_text": _right_said(right),
        "did_right_tone": _tone(right),
    }


def _percent(value: float | None) -> str | None:
    """Return odds as a line says them: "53%"; None when not said."""
    text = fixed_text(value, 0)
    return None if text is None else f"{text}%"


def _strike_lines(
    sheet: CallSheet, bars: Sequence[Candle], hours: Hours, grades: Mapping[float, Grade]
) -> list[StrikeLine]:
    """Return `sheet` strike by strike, highest first: what it said, and what happened.

    What happened is known once the session is over; before, each strike's is None.
    """
    touched = touched_at(sheet, bars, hours)
    held = touches_of(sheet, bars, hours)
    lines: list[StrikeLine] = []
    highest_first: list[StrikeCall] = sorted(sheet["strike_calls"], key=strike_of, reverse=True)
    for call in highest_first:
        strike = call["strikePrice"]
        grade = grades[strike]
        lines.append(
            {
                "strikePrice": strike,
                "strikePrice_text": strike_text(strike),
                "said_touch_text": _percent(call["touch_close"]),
                "said_hold_text": _percent(call["hold_if_touched"]),
                **(
                    NOT_KNOWN_YET if touched is None else _happened(call, touched, held.get(strike))
                ),
                "hold_read": call["hold_read"],
                "hold_read_text": call["hold_read_text"],
                "record_grade_text": grade.record_grade_text,
                "record_grade_tone": grade.record_grade_tone,
                "record_grade_reason": grade.record_grade_reason,
            }
        )
    return lines


def _quarters(tk: str, day: DayMark, now: float) -> tuple[int, int | None]:
    """Return (the quarter hours of `day` that hold a call of `tk`, how many it had).

    How many it had is calls_due of Schwab's regular session of the day; None while Schwab's
    hours for it are not held.
    """
    held = session(day["call_et_date"])
    hours = held and session_hours(held.regular_hours, now)
    called = matrix_record_store.quarters_called(tk, day["call_et_date"])
    return called, calls_due(hours) if hours else None


def _full_days(tk: str, days: Sequence[DayMark], now: float) -> list[DayMark]:
    """Return the days of `days` known to be full: a call in each quarter hour (_quarters).

    A quarter hour the program did not run for, or whose price was not live, has no call. A day
    Schwab's hours are not held for is not known to be full. The others are the partial days.
    A day whose calls another version of the model made is left out as they are: it grades
    the formulas that made its calls (operator 2026-12-26).
    """
    full: list[DayMark] = []
    for day in days:
        called, due = _quarters(tk, day, now)
        if due is not None and called >= due and day.get("model_version") == MODEL_VERSION:
            full.append(day)
    return full


def _record_days(
    tk: str, days: Sequence[DayMark], full: Sequence[DayMark], now: float
) -> list[DaySquare]:
    """Return the record's strip: its newest RECORD_SQUARES days, then empty squares to that.

    A day not among the `full` ones (_full_days) is a partial day: its square says how many of
    its quarter hours hold a call where Schwab's hours for it are held (_quarters), how many
    calls it made, and that the averages leave it out.
    """
    squares: list[DaySquare] = []
    for day in days[-RECORD_SQUARES:]:
        won, judged = day["scores_beat"], day["scores_judged"]
        side = standing(won, judged)
        square: DaySquare = {
            "day_tone": _tone(None if side is None else side > 0),
            "day_hover": f"{day_text(date.fromisoformat(day['call_et_date']))}: beat the plain "
            f"odds on {won} of {count_noun_text(judged, 'score', 'scores')}",
        }
        if day.get("model_version") != MODEL_VERSION:
            square["day_tone"] = "part"
            square["day_hover"] += (
                "; not every call of it was made by the formulas in force, left out of the averages"
            )
        elif day not in full:
            made = matrix_record_store.calls_made(tk, day["call_et_date"])
            called, due = _quarters(tk, day, now)
            square["day_tone"] = "part"
            if due is not None:
                square["day_hover"] += f"; a call in {called} of {due} quarter hours"
            square["day_hover"] += (
                f"; a partial day, {count_noun_text(made, 'call', 'calls')} made, left out of the "
                "averages"
            )
        squares.append(square)
    empty: DaySquare = {"day_tone": None, "day_hover": "not marked yet"}
    return squares + [empty] * (RECORD_SQUARES - len(squares))


#: a tested number that is a ratio around 1, drawn from 0.4 to 1.6; one that is a move's size
#: over the move expected, drawn on the same scale around MEAN_ABS_MOVE, where a right one reads on
#: average; one that is a percent
RATIO, MOVE, SHARE = (0.4, 1.6, 1.0), (0.4, 1.6, MEAN_ABS_MOVE), (0.0, 100.0, 50.0)
#: a tested number's name in a day's record (calc.matrix_report.Tweaks), or the share of
#: strikes its morning check of the dealer position matched (position_match)
type Tested = Literal[
    "moved_ratio",
    "stretch_ratio",
    "drift_slope",
    "lean_right",
    "hold_right_pct",
    "first_hour_pct",
    "position_matched_pct",
]
#: each line of the tweak list: the part of the method, the test in words, the day's value it
#: reads, its scale and its green zone, as the agreed report draws them (operator, message 282)
TWEAKS: tuple[tuple[str, str, Tested, tuple[float, float, float], float, float], ...] = (
    (
        "Expected move",
        "the move that happened ÷ the move expected",
        "moved_ratio",
        MOVE,
        0.8 * MEAN_ABS_MOVE,
        1.25 * MEAN_ABS_MOVE,
    ),
    (
        "Amplifier",
        "the stretch measured ÷ the stretch it said",
        "stretch_ratio",
        MOVE,
        0.85 * MEAN_ABS_MOVE,
        1.15 * MEAN_ABS_MOVE,
    ),
    (
        "Net hedging flow, size",
        "cents the price drifted per cent it predicted, the best-fit slope",
        "drift_slope",
        RATIO,
        0.75,
        1.3,
    ),
    (
        "Net hedging flow, direction",
        "days the lean pointed the right way",
        "lean_right",
        SHARE,
        55.0,
        100.0,
    ),
    (
        "Dealer position",
        "strikes where the estimate agreed with the next day's change in open interest",
        "position_matched_pct",
        SHARE,
        60.0,
        100.0,
    ),
    ("Hold if touched", "touches called right", "hold_right_pct", SHARE, 55.0, 100.0),
    (
        "First hour",
        "first-hour calls that beat the plain odds",
        "first_hour_pct",
        SHARE,
        50.0,
        100.0,
    ),
)


def _measured(day: DayMark, key: Tested) -> float | None:
    """Return the day's value of the tested number `key` as a number; None when not measured.

    Whether the lean was right is 100 or 0, a share of one day. A session the record kept before
    a number was measured holds none of it: before 2026-12-15 the drift was a ratio of the sums
    (`drift_ratio`), not the slope, and is no value of this line. The dealer position's is
    the day's own morning check, of the session before it.
    """
    if key == "position_matched_pct":
        return position_match([day]).matched_pct
    value = day["tweaks"].get(key)
    if isinstance(value, bool):
        return 100.0 if value else 0.0
    return value if isinstance(value, float) else None


def _todo(
    key: Tested, values: Sequence[float], zone_low: float, zone_high: float
) -> tuple[str | None, str | None, str]:
    """Return a tweak line's (status, its tone, what to do) from its full days' `values`.

    With none there is no status: what to do says why. Under ACT_FROM_DAYS it is Proving.
    From then on the mean inside the zone is OK; outside it, Watch while the mean's 95% limits
    (mean_limits) still reach the zone, and Act once they do not. The impact constant's new
    value is said only while the price drifted the way the flow said over the record (a mean
    above 0): against it there is no size to scale by.
    """
    record, limits = mean(values), mean_limits(values)
    if record is None:
        return None, None, NOT_MEASURED
    if limits is None:
        return (
            "Proving",
            None,
            f"{len(values)} of {ACT_FROM_DAYS} full days: too few to ask for a change.",
        )
    if zone_low <= record <= zone_high:
        return "OK", "pos", "Nothing."
    if limits[0] <= zone_high and limits[1] >= zone_low:
        return "Watch", "warn", "Its average is outside the zone, but by no more than chance."
    yes = "A constant changes only on the operator's yes."
    if key == "drift_slope" and record > 0:
        now, then = fixed_text(IMPACT_CONSTANT, 2), fixed_text(IMPACT_CONSTANT * record, 2)
        return (
            "Act",
            "neg",
            f"{'Lower' if record < 1 else 'Raise'} the impact constant from {now} to {then} "
            f"({now} × "
            f"{fixed_text(record, 2)}). {yes}",
        )
    over = f"Its average over {len(values)} full days is outside the zone by more than chance"
    return "Act", "neg", f"{over}: review this number. {yes}"


def _tweak_lines(today: DayMark | None, days: Sequence[DayMark]) -> list[TweakLine]:
    """Return the tweak list: each tested number today, over the full `days`, and what it asks."""
    lines: list[TweakLine] = []
    for part, test, key, scale, zone_low, zone_high in TWEAKS:
        low, high, middle = scale
        span = high - low
        values = [value for day in days if (value := _measured(day, key)) is not None]
        record = mean(values)
        now = None if today is None else _measured(today, key)
        status, tone, todo = _todo(key, values, zone_low, zone_high)
        shown = [
            None
            if value is None
            else f"×{fixed_text(value, 2)}"
            if scale != SHARE
            else f"{fixed_text(value, 0)}%"
            for value in (now, record)
        ]
        if key == "lean_right" and now is not None:
            shown[0] = _right_said(now > 0)
        at = [
            None if value is None else 100.0 * (min(high, max(low, value)) - low) / span
            for value in (now, record)
        ]
        lines.append(
            {
                "tweak_part": part,
                "tweak_test": test,
                "zone_from_pct": 100.0 * (zone_low - low) / span,
                "zone_width_pct": 100.0 * (min(high, zone_high) - zone_low) / span,
                "middle_at_pct": 100.0 * (middle - low) / span,
                "today_at_pct": at[0],
                "record_at_pct": at[1],
                "today_text": shown[0],
                "record_text": shown[1],
                "full_days_text": str(len(values)) if values else None,
                "tweak_status": status,
                "tweak_tone": tone,
                "todo_text": todo,
            }
        )
    return lines


def verdict(
    won: int, judged: int, days: Sequence[DayMark], over: bool, left: tuple[int, int] = (0, 0)
) -> tuple[str, str | None, str]:
    """Return the report's one line: (its lead, the lead's tone, the rest of it).

    `won` of the session's `judged` scores beat the plain odds; the lead has no tone when the
    session is even or not judged. The rest counts the scores of the side the lead names: those
    beaten when the session is ahead, those lost when it is behind, as many each way when it is
    even; then the record's full `days`, each by the same standing, and the days `left` out
    of it (_full_days): how many are partial, a call missing, and how many had their calls
    not all made by the formulas in force.
    """
    side = standing(won, judged)
    of, so_far = count_noun_text(judged, "score", "scores"), "" if over else " so far"
    if not judged:
        scores = "on any score"
    elif side == 0:
        scores = f"on {won} of {of} each way{so_far}"
    else:
        scores = f"on {max(won, judged - won)} of {of}{so_far}"
    record = "No session of the record is marked yet."
    partial, earlier = left
    if partial or earlier:
        record = "No full day is in the record yet."
    if days:
        sides = [standing(day["scores_beat"], day["scores_judged"]) for day in days]
        ahead = count_noun_text(sides.count(1), "day", "days")
        even = f", {sides.count(0)} even" if 0 in sides else ""
        record = f"Day {len(days)} of the record: {ahead} ahead, {sides.count(-1)} behind{even}."
    if partial:
        record += f" Left out: {count_noun_text(partial, 'partial day', 'partial days')}."
    if earlier:
        record += (
            f" Left out: {count_noun_text(earlier, 'day', 'days')} not wholly of the formulas "
            "in force."
        )
    return (
        f"{LEADS[side]} this session",
        _tone(None if not side else side > 0),
        f"{scores}. {record}",
    )


def _session_said(call_et_date: str | None, hours: Hours | None) -> tuple[str, str]:
    """Return (the session as the header says it, what a score with nothing judged says)."""
    if call_et_date is None:
        return NO_CALLS, NO_CALLS
    if hours is None:
        return NO_SESSION, NO_SESSION
    day = day_text(date.fromisoformat(call_et_date))
    if hours.day_over:
        return f"{day}, after the close", NOTHING_JUDGED
    return f"{day}, so far at {_clock(hours.judged_to)}", NOT_OVER


def _by_strike(
    sheets: Sequence[CallSheet],
    bars: Sequence[Candle],
    hours: Hours,
    read: Hours,
    days: Sequence[DayMark],
) -> tuple[str, list[StrikeLine]]:
    """Return the By strike table: its heading, and its lines.

    It shows the call made BY_STRIKE_SEC before the close (sheet_at: within NEAR_SEC from
    then), judged as far as `read` goes. Until that stretch of `hours` has passed the call is
    not made yet; after it, none was recorded: the heading says which, over no line.
    """
    made = hours.closed - BY_STRIKE_SEC
    shown = sheet_at(sheets, made)
    if shown is not None:
        grades = strike_grades(days, strikes_of(shown), MODEL_VERSION)
        return (
            f"what was called at {_clock(made)}, and what happened",
            _strike_lines(shown, bars, read, grades),
        )
    if hours.judged_to < made + NEAR_SEC:
        return f"the call of {_clock(made)} is not made yet", []
    return f"no call was recorded at {_clock(made)}", []


#: what the dealer position's box says before a morning has checked a strike
NO_MORNING_CHECKED = (
    "no morning checked yet: a session's estimate is checked against the next session's open "
    "interest, once both are marked"
)


def _position_said(days: Sequence[DayMark]) -> tuple[str | None, str]:
    """Return the dealer position's morning checks in words: (the share matched, the rest).

    The rest: what chance gives, the 95% limits of the mornings' mean once ACT_FROM_DAYS
    mornings are held, how many mornings checked a strike, and the share matched by the sides a
    trade's own price gave and by the sides estimated, each alone, once a morning checked it.
    """
    match = position_match(days)
    if match.matched_pct is None:
        return None, NO_MORNING_CHECKED
    limits = match.match_limits
    parts = [
        "chance alone gives 50%",
        None
        if limits is None
        else f"range {fixed_text(limits[0], 0)}% to {fixed_text(limits[1], 0)}%",
        count_noun_text(match.mornings_checked, "morning", "mornings"),
        *(
            f"{said} alone {fixed_text(alone, 0)}%"
            for said, alone in (
                (
                    "sides the trade's price gave",
                    position_match(days, "measured_check").matched_pct,
                ),
                ("sides estimated", position_match(days, "estimated_check").matched_pct),
            )
            if alone is not None
        ),
    ]
    return (
        f"{fixed_text(match.matched_pct, 0)}% of strikes matched",
        " · ".join(part for part in parts if part is not None),
    )


def official_close_now(tk: str, day: DayMark) -> float | None:
    """Return the verified official close of `tk`'s marked session `day` as held now; else None.

    Schwab's CLOSE_PRICE as LEVELONE_EQUITIES last sent it, at Schwab's time of it
    (prior_close), read only while no regular session lies between the session and that
    time's ET date (time_et.no_session_between), so it is no later session's close, and
    verified against the daily candles Schwab's /pricehistory holds of the session's date
    (state.bar_store's 1d series; calc.matrix_report.verified_close). None while Schwab's
    hours of the session are not held, and while Schwab has sent no CLOSE_PRICE.
    """
    held = session(day["call_et_date"])
    sent = prior_close(tk)
    if held is None or not held.regular_hours or sent.schwab_ts is None:
        return None
    if not no_session_between(day["call_et_date"], et_date(sent.schwab_ts).isoformat()):
        return None
    closed = held.regular_hours[-1][1].timestamp()
    candle_closes = {
        candle.CLOSE_PRICE
        for candle in bar_store.series(tk, "1d")
        if et_date(candle.bar_start_ts).isoformat() == day["call_et_date"]
    }
    return verified_close(candle_closes, sent.sent_value, sent.schwab_ts, closed)


def close_record(tk: str, day: DayMark, before: DayMark | None) -> None:
    """Keep in a session's mark `day` the verified official close of the session before.

    `official_close`: that of `before`, the session marked before it (official_close_now),
    kept once it is verified: Schwab moves CLOSE_PRICE on at the next morning, and the
    record keeps what settled the calls.
    """
    close = None if before is None else official_close_now(tk, before)
    if before is not None and close is not None:
        day["official_close"] = {"call_et_date": before["call_et_date"], "CLOSE_PRICE": close}


def official_closes(tk: str, days: Sequence[DayMark]) -> dict[str, float]:
    """Return each of `tk`'s marked sessions' verified official close, by the session's ET date.

    Each as the mark of the session after it kept it (DayMark.official_close), and the newest
    session's as Schwab's stream holds it now (official_close_now) until a later mark keeps
    it. A session with none is pending its close.
    """
    kept: list[OfficialClose] = [day["official_close"] for day in days if "official_close" in day]
    closes = {close["call_et_date"]: close["CLOSE_PRICE"] for close in kept}
    if days and days[-1]["call_et_date"] not in closes:
        close_now = official_close_now(tk, days[-1])
        if close_now is not None:
            closes[days[-1]["call_et_date"]] = close_now
    return closes


def report_card(tk: str, now: datetime) -> ReportCard:
    """Return `tk`'s report card: its newest session of calls, marked as far as `now` allows.

    Each score is judged over the calls whose window has passed, so the card fills as the
    session goes and is whole after the close; the record is every session marked before.
    With no call recorded yet, or Schwab's hours for the session not held, nothing is read: the
    card is drawn whole with each score a dash that says why.
    """
    call_et_date, sheets = matrix_record_store.calls(tk)
    held = None if call_et_date is None else session(call_et_date)
    hours = None if held is None else session_hours(held.regular_hours, now.timestamp())
    kept = matrix_record_store.days(tk)
    closes = official_closes(tk, kept)
    # each session as its verified official close settles it; the record keeps it as graded
    days = [settled_day(day, closes.get(day["call_et_date"])) for day in kept]
    full = _full_days(tk, days, now.timestamp())
    current = [day for day in days if day.get("model_version") == MODEL_VERSION]
    session_text, why = _session_said(call_et_date, hours)
    # what a grade that reads a bar says with nothing judged; a direction reads none (`why`)
    bars_why = why
    by_strike: tuple[str, list[StrikeLine]]
    if hours is None or call_et_date is None:
        done, read = NOTHING_MARKED, None
        by_strike = (why, [])
    else:
        bars = bar_store.bars_from(tk, hours.opened)
        seen = from_the_open(bars, hours)
        # bars that begin after the open are read to nowhere: no window of the session is over
        read = hours if seen else replace(hours, judged_to=hours.opened)
        bars_why = why if seen else NO_BARS
        # the session's own clock: an issued call to the close needs no bar to be pending
        done = marked(sheets, bars, hours, day_trades(tk, call_et_date), closes.get(call_et_date))
        by_strike = _by_strike(sheets, bars, hours, read, days)
    position_text, position_said = _position_said(days)
    family_lines = _family_lines(done, (days, call_et_date, now.timestamp()))
    lead, tone, rest = verdict(
        sum(done.beats),
        len(done.beats),
        full,
        read is not None and read.day_over,
        (len(current) - len(full), len(days) - len(current)),
    )
    return {
        "ticker": tk,
        "session_text": session_text,
        "verdict_lead_text": lead,
        "verdict_tone": tone,
        "verdict_rest_text": rest,
        "near_tile": _score_tile(
            "Touch, next 15 minutes",
            done.near_judged,
            (done.near_sheets, done.near_undetermined),
            False,
            bars_why,
        ),
        "close_tile": _score_tile(
            "Touch by the close",
            done.close_judged,
            (done.close_sheets, done.close_undetermined),
            True,
            bars_why,
        ),
        "hold_tile": _hold_tile(done.touches_judged, bars_why),
        "way_tile": _way_tile(
            done,
            sheets,
            (hours, why),
            (days, call_et_date, now.timestamp()),
            _read_lines(tk, days, call_et_date),
        ),
        "chart_dots": _dots(done.near_judged, "near", "next 15 minutes")
        + _dots(done.close_judged, "close", "by the close"),
        "strikes_said_text": by_strike[0],
        "strike_lines": by_strike[1],
        "record_days": _record_days(tk, days, full, now.timestamp()),
        "tweak_rule_text": TWEAK_RULE,
        "tweak_lines": _tweak_lines(
            next((day for day in days if day["call_et_date"] == call_et_date), None), full
        ),
        "position_match_text": position_text,
        "position_match_said": position_said,
        "family_rule_text": FAMILY_RULE if family_lines else NO_FAMILY_GRADED,
        "family_lines": family_lines,
    }
