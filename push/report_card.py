"""The `report_card` panel: how the Confluence matrix's calls did, marked against the price.

The calls are the matrix's own (push.confluence.confluence), one sheet a quarter hour
(call_sheet), held and recorded as they are made (state.matrix_record_store); what happened is
the ticker's 1-minute bars (state.bar_store); the scoring is calc.matrix_report's. Every word,
number and place the page draws is made here; a score that cannot be judged yet is "-" with why.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Literal, TypedDict

from calc.matrix_report import (
    ACT_AFTER_DAYS,
    BY_STRIKE_SEC,
    HOUR_SEC,
    NEAR_SEC,
    CallSheet,
    DayMark,
    Grade,
    Hours,
    Judged,
    Touch,
    Way,
    calibration,
    days_outside,
    from_the_open,
    judged_close,
    marked,
    mean,
    score,
    session_hours,
    sheet_at,
    standing,
    strike_grades,
    touches_of,
)
from calc.micro_structure import Candle
from calc.obligations import IMPACT_CONSTANT, lean_down
from numeric_contract import count_noun_text, fixed_text, price_text, strike_text
from push.confluence import confluence_payload
from push.spot import resolve_spot
from state import bar_store, matrix_record_store
from time_et import ct_dated, day_text, expiration_day, session

NO_CALLS = (
    "no call of the matrix is recorded for this ticker yet: one is made each quarter hour of "
    "the regular session"
)
NOT_OVER = "judged once its window has passed"
#: what a score with nothing judged says once the session is over
NOTHING_JUDGED = "the session is over, and it held nothing this score judges"
NO_BARS = "the 1-minute bars of this session are not held from its open: nothing is judged"
NO_SESSION = "Schwab's hours for the session of these calls are not held"
NO_ESTIMATE = (
    "The estimate of the option volume Schwab shows no trade for is not built: nothing to test."
)
#: the look-back the matrix's first view asks for (static/js/ed-confluence.js, load): the calls
#: recorded are the ones that view shows
FIRST_VIEW_LOOKBACK = "open"
TWEAK_RULE = (
    "Each line tests one number inside the method. The green zone is where that number is doing "
    f"its job. A line asks for action only after it has sat outside the zone for {ACT_AFTER_DAYS} "
    "days, so one odd day changes nothing."
)
#: the Brier score of a coin said at 50%: the error bars' full width
COIN_BRIER = 0.25
#: the squares the record's strip holds: a day each, the days not yet marked empty
RECORD_SQUARES = 20


def call_sheet(tk: str, now: datetime) -> CallSheet | None:
    """Return what the matrix says of `tk` at `now`, as the record keeps it; None with none.

    The front expiry's matrix as the page's first view is served it (confluence_payload with
    no expiry picked, its rows around the price, its Bought − sold from the open), at the
    price it reads (resolve_spot). None while no matrix or no live
    price is held: nothing was said.
    """
    answer = confluence_payload(tk, None, now, FIRST_VIEW_LOOKBACK)
    spot, _source, _ts = resolve_spot(tk, now=now.timestamp())
    if answer["available"] is False or spot is None:
        return None
    owed = answer["obligations"]
    return {
        "call_ts": now.timestamp(),
        "expirationDate": answer["expirationDate"],
        "LAST_PRICE": spot,
        "lean_up": owed["lean_up"],
        "drift_dollars": owed["drift_dollars"],
        "move_left": owed["move_left"],
        "amplifier": owed["amplifier"],
        "into_verdict_way": owed["into_verdict_way"],
        "strike_calls": [
            {
                "strikePrice": row["strikePrice"],
                "touch_close": row["touch_close"],
                "touch_near": row["touch_near"],
                "touch_baseline": row["touch_baseline"],
                "touch_near_baseline": row["touch_near_baseline"],
                "hold_if_touched": row["hold_if_touched"],
                "hold_read": row["hold_read"],
                "hold_read_text": row["hold_read_text"],
            }
            for row in answer["rows"]
        ],
    }


class Tile(TypedDict):
    """One score's tile: its title, what it counts, and its verdict or why it has none yet."""

    tile_title: str
    tile_calls_text: str
    #: "9% better", "10 of 14 right"; None before a call is judged, with tile_reason
    tile_value_text: str | None
    #: "pos" ahead of the plain odds or a coin, "neg" behind, "" not judged or even
    tile_tone: str
    tile_reason: str | None


def _tile(title: str, calls: str, said: str | None, tone: str, why: str) -> Tile:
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

    A call not judged says why in way_said_text, and its other four are empty.
    """

    #: "Lean at 01:00 PM CT: up 52 → closed", "Into the close at 02:00 PM CT: took no side"
    way_said_text: str
    way_move_text: str
    way_move_tone: str
    way_right_text: str
    way_right_tone: str


class WayTile(Tile):
    """Direction: the lean and the into-the-close line, each against what the price did."""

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


class StrikeLine(TypedDict):
    """One strike of the sheet shown strike by strike: what was said, and what happened."""

    strikePrice: float
    strikePrice_text: str
    said_touch_text: str
    touched_text: str
    said_hold_text: str
    did_text: str
    #: "right", "wrong", or "" where no hold was called or the strike was not reached
    did_right_text: str
    did_right_tone: str
    hold_read: int | None
    hold_read_text: str | None
    record_grade_text: str | None
    record_grade_tone: str | None
    record_grade_reason: str


class DaySquare(TypedDict):
    """One day of the record: "pos" beat the plain odds, "neg" did not, "" not marked yet."""

    day_tone: str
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
    today_text: str
    record_text: str
    days_outside_text: str
    #: "OK", "Watch", "Act", or "-" while no day has measured it
    tweak_status: str
    #: "pos", "warn", "neg", or "" with no status
    tweak_tone: str
    todo_text: str


class ReportCard(TypedDict):
    """The `report_card` panel: one ticker's session of calls, marked as far as it can be."""

    ticker: str
    #: "Fri Dec 11, after the close", "..., so far at 01:15 PM CT", or why there is no session
    session_text: str
    verdict_lead_text: str
    verdict_tone: str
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
    #: how the tweak list is read, and the sessions outside its zone a line acts after
    tweak_rule_text: str
    tweak_lines: list[TweakLine]


def _tone(good: bool | None) -> str:
    """Return a verdict's tone: "pos" good, "neg" not, "" not judged."""
    return "" if good is None else "pos" if good else "neg"


def _score_tile(
    title: str, judged: Sequence[Judged], read: int, hourly: bool, why: str
) -> ScoreTile:
    """Return a touch score's tile: how much better or worse than the plain odds, both errors.

    Its calls are counted as the agreed report counts them: "286 calls: 26 windows × 11 strikes",
    or for the sheets read each hour (`hourly`) "66 calls: 11 strikes, read each hour"; the
    strikes are named only when every sheet called as many. `read`: the sheets read for it; when
    some of them said no odds, how many did is said: "15 of 26 windows", "3 of 6 hours".
    """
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


def _rights(rights: Sequence[bool]) -> tuple[str | None, str]:
    """Return ("10 of 14 right", its tone against a coin); (None, "") with none judged."""
    if not rights:
        return None, ""
    return f"{sum(rights)} of {len(rights)} right", _tone(2 * sum(rights) > len(rights))


def _hold_tile(held: Sequence[Touch], why: str) -> HoldTile:
    """Return the hold tile: the touches called right, a square each in time order."""
    said, tone = _rights([t.right for t in held])
    calls = f"{count_noun_text(len(held), 'touch', 'touches')} today"
    return {
        **_tile("Hold if touched", calls, said, tone, why),
        # half of an odd count keeps its half: "a coin would get 6.5"
        "tile_sub_text": f"a coin would get {fixed_text(len(held) / 2.0, len(held) % 2)}"
        if held
        else None,
        "touch_tones": [_tone(t.right) for t in held],
    }


def _clock(ts: float) -> str:
    """Return an instant's Central time of day: "01:00 PM CT"."""
    return ct_dated(ts, ts)


def _way_line(said: str, way: Way | None) -> WayLine:
    """Return one direction call in words: `said`, and the move that followed it (`way`).

    With no `way` the call was not judged, and `said` is why: no move and no verdict follow.
    """
    if way is None:
        return {
            "way_said_text": said,
            "way_move_text": "",
            "way_move_tone": "",
            "way_right_text": "",
            "way_right_tone": "",
        }
    side = "unchanged" if way.move_after == 0 else "up" if way.move_after > 0 else "down"
    return {
        "way_said_text": said,
        "way_move_text": f"{side} {fixed_text(abs(way.move_after), 2)}",
        "way_move_tone": _tone(None if way.move_after == 0 else way.move_after > 0),
        "way_right_text": "right" if way.right else "wrong",
        "way_right_tone": _tone(way.right),
    }


#: the two calls of a direction: its name, the seconds before the close it is said, what its
#: move is read to, and whether it says the odds its lean gave the side it took
WAY_CALLS = (
    ("Lean", BY_STRIKE_SEC, "closed", True),
    ("Into the close", HOUR_SEC, "last hour", False),
)


def _way_lines(ways: Sequence[Way], sheets: Sequence[CallSheet], closed: float) -> list[WayLine]:
    """Return the direction tile's lines once the session is over: the lean, then the other.

    Each says the move that followed its call (`ways`, the judged ones), or that the call
    took no side (a lean not known or even, an into-the-close line that named none), or that
    none was recorded then. The lean says the odds of the side it took: "up 52", "down 62".
    """
    judged = {way.call_ts: way for way in ways}
    lines: list[WayLine] = []
    for name, before, then, says_lean in WAY_CALLS:
        sheet = sheet_at(sheets, closed - before)
        if sheet is None:
            said = f"{name}: no call was recorded at {_clock(closed - before)}"
            lines.append(_way_line(said, None))
            continue
        said = f"{name} at {_clock(sheet['call_ts'])}: "
        if sheet["call_ts"] not in judged:
            lines.append(_way_line(said + "took no side", None))
            continue
        way = judged[sheet["call_ts"]]
        said += "up" if way.said_up else "down"
        up = sheet["lean_up"] if says_lean else None
        if up is not None:
            said += f" {fixed_text(up if way.said_up else lean_down(up), 0)}"
        lines.append(_way_line(f"{said} → {then}", way))
    return lines


def _way_tile(
    ways: Sequence[Way], sheets: Sequence[CallSheet], hours: Hours | None, why: str
) -> WayTile:
    """Return the direction tile: the lean and the into-the-close line, each as it was judged.

    `hours`: the session's, as far as its bars are read. Once it is over each call has its line.
    """
    said, tone = _rights([w.right for w in ways])
    calls = "the lean, and the into-the-close line"
    lines = [] if hours is None or not hours.day_over else _way_lines(ways, sheets, hours.closed)
    return {**_tile("Direction", calls, said, tone, why), "way_lines": lines}


def _dots(judged: Sequence[Judged], kind: str, name: str) -> list[ChartDot]:
    """Return `judged`'s dots of said against happened, each sized by its calls."""
    return [
        {
            "at_x_pct": dot.said_pct,
            "at_y_pct": 100.0 - dot.happened_pct,
            "dot_radius": 4.0 + math.sqrt(dot.dot_calls) / 2.0,
            "dot_kind": kind,
            "dot_hover": f"{name}: said about {fixed_text(dot.said_pct, 0)}%, happened "
            f"{fixed_text(dot.happened_pct, 0)}% of "
            f"{count_noun_text(dot.dot_calls, 'call', 'calls')}",
        }
        for dot in calibration(judged)
    ]


def _did(touch: Touch | None, touched: bool) -> tuple[str, str, str]:
    """Return (what the price did at a strike, "right"/"wrong"/"", its tone)."""
    if not touched:
        return "not reached", "", ""
    if touch is None:
        return "touched: no hold was called", "", ""
    did = (
        f"held: turned back at {price_text(touch.price_reached)}"
        if touch.strike_held
        else f"broke: ran to {strike_text(touch.strike_beyond)}"
    )
    return did, "right" if touch.right else "wrong", _tone(touch.right)


def _percent(value: float | None) -> str:
    """Return odds as a line says them: "53%"; "-" when not said."""
    return "-" if value is None else f"{fixed_text(value, 0)}%"


def _strike_lines(
    sheet: CallSheet, bars: Sequence[Candle], hours: Hours, grades: Mapping[float, Grade]
) -> list[StrikeLine]:
    """Return `sheet` strike by strike, highest first: what it said, and what happened.

    What happened is known once the session is over; before, each strike's is a dash.
    """
    touched = {j.strikePrice: j.touch_ts for j in judged_close([sheet], bars, hours)}
    held = touches_of(sheet, bars, hours)
    lines: list[StrikeLine] = []
    for call in sorted(sheet["strike_calls"], key=lambda c: -c["strikePrice"]):
        strike = call["strikePrice"]
        at = touched.get(strike)
        did, right, tone = _did(held.get(strike), at is not None)
        grade = grades[strike]
        lines.append(
            {
                "strikePrice": strike,
                "strikePrice_text": strike_text(strike),
                "said_touch_text": _percent(call["touch_close"]),
                "touched_text": "-"
                if strike not in touched
                else "no"
                if at is None
                else f"yes, {_clock(at)}",
                "said_hold_text": _percent(call["hold_if_touched"]),
                "did_text": did if strike in touched else "-",
                "did_right_text": right,
                "did_right_tone": tone,
                "hold_read": call["hold_read"],
                "hold_read_text": call["hold_read_text"],
                "record_grade_text": grade.record_grade_text,
                "record_grade_tone": grade.record_grade_tone,
                "record_grade_reason": grade.record_grade_reason,
            }
        )
    return lines


def _record_days(days: Sequence[DayMark]) -> list[DaySquare]:
    """Return the record's strip: its newest RECORD_SQUARES days, then empty squares to that."""
    squares: list[DaySquare] = []
    for day in days[-RECORD_SQUARES:]:
        won, judged = day["scores_beat"], day["scores_judged"]
        side = standing(won, judged)
        squares.append(
            {
                "day_tone": _tone(None if side is None else side > 0),
                "day_hover": f"{day_text(expiration_day(day['call_et_date']))}: beat the plain "
                f"odds on {won} of {count_noun_text(judged, 'score', 'scores')}",
            }
        )
    empty: DaySquare = {"day_tone": "", "day_hover": "not marked yet"}
    return squares + [empty] * (RECORD_SQUARES - len(squares))


#: a tested number that is a ratio around 1, drawn from 0.4 to 1.6; one that is a percent
RATIO, SHARE = (0.4, 1.6, 1.0), (0.0, 100.0, 50.0)
#: a tested number's name in a day's record (calc.matrix_report.Tweaks)
type Tested = Literal[
    "moved_ratio",
    "stretch_ratio",
    "drift_ratio",
    "lean_right",
    "hold_right_pct",
    "first_hour_pct",
]
#: each line of the tweak list: the part of the method, the test in words, the day's value it
#: reads (None: no input for it yet), its scale and its green zone, as the agreed report draws
#: them (operator, message 282)
TWEAKS: tuple[tuple[str, str, Tested | None, tuple[float, float, float], float, float], ...] = (
    (
        "Expected move",
        "the move that happened ÷ the move expected",
        "moved_ratio",
        RATIO,
        0.8,
        1.25,
    ),
    ("Amplifier", "the stretch measured ÷ the stretch it said", "stretch_ratio", RATIO, 0.85, 1.15),
    (
        "Net hedging flow, size",
        "cents the price drifted ÷ cents it predicted",
        "drift_ratio",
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
        None,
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


def _measured(day: DayMark, key: Tested | None) -> float | None:
    """Return the day's value of the tested number `key` as a number; None when not measured.

    Whether the lean was right is 100 or 0, a share of one day.
    """
    value = None if key is None else day["tweaks"][key]
    if isinstance(value, bool):
        return 100.0 if value else 0.0
    return value if isinstance(value, float) else None


def _todo(key: Tested | None, outside: int, record: float | None) -> tuple[str, str, str]:
    """Return a tweak line's (status, its tone, what to do) from its days outside its zone.

    The impact constant's new value is said only while the price drifted the way the flow
    said over the record (`record` above 0): against it there is no size to scale by.
    """
    if record is None:
        return "-", "", NO_ESTIMATE if key is None else "No session has measured it yet."
    if not outside:
        return "OK", "pos", "Nothing."
    running = f"Outside its zone {count_noun_text(outside, 'session', 'sessions')} running"
    if outside < ACT_AFTER_DAYS:
        return "Watch", "warn", f"{running}; it asks for action after {ACT_AFTER_DAYS}."
    yes = "A constant changes only on the operator's yes."
    if key == "drift_ratio" and record > 0:
        now, then = fixed_text(IMPACT_CONSTANT, 2), fixed_text(IMPACT_CONSTANT * record, 2)
        return (
            "Act",
            "neg",
            f"{'Lower' if record < 1 else 'Raise'} the impact constant from {now} to {then} "
            f"({now} × "
            f"{fixed_text(record, 2)}). {yes}",
        )
    return "Act", "neg", f"{running}: review this number. {yes}"


def _tweak_lines(today: DayMark | None, days: Sequence[DayMark]) -> list[TweakLine]:
    """Return the tweak list: each tested number today, over the record, and what it asks for."""
    lines: list[TweakLine] = []
    for part, test, key, (low, high, middle), zone_low, zone_high in TWEAKS:
        span = high - low
        values = [_measured(day, key) for day in days]
        record = mean(values)
        now = None if today is None else _measured(today, key)
        outside = days_outside(values, zone_low, zone_high)
        status, tone, todo = _todo(key, outside, record)
        shown = [
            "-"
            if value is None
            else f"×{fixed_text(value, 2)}"
            if middle == 1.0
            else f"{fixed_text(value, 0)}%"
            for value in (now, record)
        ]
        if key == "lean_right" and now is not None:
            shown[0] = "right" if now else "wrong"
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
                "days_outside_text": "-" if record is None else str(outside),
                "tweak_status": status,
                "tweak_tone": tone,
                "todo_text": todo,
            }
        )
    return lines


def verdict(won: int, judged: int, days: Sequence[DayMark], over: bool) -> tuple[str, str, str]:
    """Return the report's one line: (its lead, the lead's tone, the rest of it).

    `won` of the session's `judged` scores beat the plain odds. The rest counts the scores of
    the side the lead names: those beaten when the session is ahead, those lost when it is
    behind, as many each way when it is even; then the record's days, each by the same standing.
    """
    side = standing(won, judged)
    of, so_far = count_noun_text(judged, "score", "scores"), "" if over else " so far"
    if side is None:
        lead, scores = "Not judged yet", "on any score"
    elif side == 0:
        lead, scores = "Even with the plain odds", f"on {won} of {of} each way{so_far}"
    else:
        lead = ("Beat" if side > 0 else "Behind") + " the plain odds"
        scores = f"on {max(won, judged - won)} of {of}{so_far}"
    record = "No session of the record is marked yet."
    if days:
        sides = [standing(day["scores_beat"], day["scores_judged"]) for day in days]
        ahead = count_noun_text(sides.count(1), "day", "days")
        even = f", {sides.count(0)} even" if 0 in sides else ""
        record = f"Day {len(days)} of the record: {ahead} ahead, {sides.count(-1)} behind{even}."
    return f"{lead} today", _tone(None if not side else side > 0), f"{scores}. {record}"


def _session_said(call_et_date: str | None, hours: Hours | None) -> tuple[str, str]:
    """Return (the session as the header says it, what a score with nothing judged says)."""
    if call_et_date is None:
        return NO_CALLS, NO_CALLS
    if hours is None:
        return NO_SESSION, NO_SESSION
    day = day_text(expiration_day(call_et_date))
    if hours.day_over:
        return f"{day}, after the close", NOTHING_JUDGED
    return f"{day}, so far at {_clock(hours.judged_to)}", NOT_OVER


def _strikes_said(hours: Hours | None, shown: CallSheet | None, why: str) -> str:
    """Return the By strike table's heading: the call it shows, or why it shows none.

    The call is the one made BY_STRIKE_SEC before the close (sheet_at: within NEAR_SEC from
    then). Until that stretch has passed it is not made yet; after it, none was recorded.
    """
    if hours is None:
        return why
    made = hours.closed - BY_STRIKE_SEC
    if shown is not None:
        return f"what was called at {_clock(made)}, and what happened"
    if hours.judged_to < made + NEAR_SEC:
        return f"the call of {_clock(made)} is not made yet"
    return f"no call was recorded at {_clock(made)}"


def report_card(tk: str, now: datetime) -> ReportCard:
    """Return `tk`'s report card: its newest session of calls, marked as far as `now` allows.

    Each score is judged over the calls whose window has passed, so the card fills as the
    session goes and is whole after the close; the record is every session marked before.
    With no call recorded yet, or Schwab's hours for the session not held, the card is drawn
    whole with each score a dash that says why.
    """
    call_et_date, sheets = matrix_record_store.calls(tk)
    held = None if call_et_date is None else session(call_et_date)
    hours = None if held is None else session_hours(held.regular_hours, now.timestamp())
    days = matrix_record_store.days(tk)
    bars = [] if hours is None else bar_store.bars_from(tk, hours.opened)
    # bars that begin after the open are read to nowhere: no window of the session is over
    seen = hours is not None and from_the_open(bars, hours)
    read = hours if hours is None or seen else replace(hours, judged_to=hours.opened)
    done = marked(sheets, bars, read)
    shown = None if hours is None else sheet_at(sheets, hours.closed - BY_STRIKE_SEC)
    session_text, why = _session_said(call_et_date, hours)
    if hours is not None and not seen:
        why = NO_BARS
    lead, tone, rest = verdict(
        sum(done.beats), len(done.beats), days, hours is not None and hours.day_over
    )
    strikes = [] if shown is None else [call["strikePrice"] for call in shown["strike_calls"]]
    return {
        "ticker": tk,
        "session_text": session_text,
        "verdict_lead_text": lead,
        "verdict_tone": tone,
        "verdict_rest_text": rest,
        "near_tile": _score_tile(
            "Touch, next 15 minutes", done.near_judged, done.near_sheets, False, why
        ),
        "close_tile": _score_tile(
            "Touch by the close", done.close_judged, done.close_sheets, True, why
        ),
        "hold_tile": _hold_tile(done.touches_judged, why),
        "way_tile": _way_tile(done.ways_judged, sheets, read, why),
        "chart_dots": _dots(done.near_judged, "near", "next 15 minutes")
        + _dots(done.close_judged, "close", "by the close"),
        "strikes_said_text": _strikes_said(hours, shown, why),
        "strike_lines": []
        if shown is None or read is None
        else _strike_lines(shown, bars, read, strike_grades(days, strikes)),
        "record_days": _record_days(days),
        "tweak_rule_text": TWEAK_RULE,
        "tweak_lines": _tweak_lines(
            next((day for day in days if day["call_et_date"] == call_et_date), None), days
        ),
    }
