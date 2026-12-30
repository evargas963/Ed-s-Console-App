"""Every per-strike panel's rows: the window a page asks for, and each row as the page draws it."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import TypedDict, overload

from calc.math_exposure_core import contracts_text, strike_of_largest
from calc.terrain_engine import (
    OPTION_LEVELS,
    SCOPES,
    LeftOut,
    StrikeRow,
    StrikeRows,
    StrikeValue,
    TerrainSnapshot,
    expiry_strike_rows,
    strike_window,
)
from numeric_contract import compact_text, count_text, dollars_text, strike_text
from push.asked import PanelAsk
from time_et import expiration_text

#: why a strike window is not around the price
WINDOW_NO_PRICE = "no live price: the middle strikes of the chain"

#: a per-strike bar's row: each strike's value, with the GEX rows' volume beside it
type BarRow = StrikeValue | StrikeRow

#: each per-strike value as the screen shows it: GEX and DEX in dollars; open interest a count;
#: vanna and charm (delta-shares) compact
VALUE_TEXT = {
    "gex": dollars_text,
    "dex": dollars_text,
    "oi": count_text,
    "vanna": compact_text,
    "charm": compact_text,
}

#: each mark a strike row can carry, as the screen names it: the listed strike nearest the live
#: price, and the published levels' Gamma Call and Gamma Put, by their names in the one list
MARK_LABELS = {
    "spot": "SPOT",
    "call": dict(OPTION_LEVELS)["call_wall"],
    "put": dict(OPTION_LEVELS)["put_wall"],
}


class WindowView(TypedDict):
    """A strike window's view (window).

    Its centre strike, with that strike as the screen shows it, and why the rows are not around
    the price (None when they are).
    """

    centre: float | None
    centre_text: str | None
    note: str | None


class BarView(WindowView):
    """A bar panel's view (windowed): its window's, and the largest |value| in the window."""

    max_abs: float | None


class Mark(TypedDict):
    """One mark a strike row carries: its kind (a key of MARK_LABELS) and its label on screen."""

    kind: str
    label: str


class ServedValue(TypedDict):
    """A bar's row as the page draws it (served): a strike's DEX, open interest, vanna or charm.

    Its fields by name, the strike and the value as the screen shows them (None: not known), and
    its marks.
    """

    strikePrice: float
    value: float | None
    strikePrice_text: str
    text: str | None
    marks: list[Mark]


class ServedRow(TypedDict):
    """A GEX-by-strike row as the page draws it (served).

    Its fields by name, the strike, the value and the volume as the screen shows them, and its
    marks.
    """

    strikePrice: float
    value: float | None
    strike_volume: float | None
    strikePrice_text: str
    text: str | None
    marks: list[Mark]
    strike_volume_text: str | None


def window(
    strikes: Collection[float],
    spot_strike: float | None,
    scope: str,
    centre: float | None,
    shift: int,
) -> tuple[int, int, WindowView]:
    """Every per-strike panel's rows.

    strike_window around the operator's panned `centre`, else the strike nearest the live price
    (`spot_strike`), moved `shift` rows. Returns (first index,
    last index, the view's {centre, note}): `note` says why the rows are not around the price
    (no price and no pan), else None.
    """
    lo, hi, c = strike_window(strikes, spot_strike if centre is None else centre, scope, shift)
    note = WINDOW_NO_PRICE if centre is None and spot_strike is None and strikes else None
    return lo, hi, {"centre": c, "centre_text": strike_text(c), "note": note}


def windowed[R: BarRow](
    rows: Sequence[R],
    spot_strike: float | None,
    scope: str,
    centre: float | None,
    shift: int,
) -> tuple[Sequence[R], BarView]:
    """`rows` (ascending by strike) as a panel draws them.

    window's rows, with its view {centre, note, max_abs}: the centre strike (send it back to pan
    from it), why the rows are not around the price, and the largest |value| in the window (the
    bar and colour scale), None when no value is known.
    """
    lo, hi, view = window([r.strikePrice for r in rows], spot_strike, scope, centre, shift)
    win = rows[lo : hi + 1]
    known = [abs(r.value) for r in win if r.value is not None]
    return win, {**view, "max_abs": max(known) if known else None}


@overload
def max_abs_served(
    rows: Sequence[StrikeRow], measure: str, marks: Mapping[str, float | None]
) -> ServedRow | None: ...
@overload
def max_abs_served(
    rows: Sequence[StrikeValue], measure: str, marks: Mapping[str, float | None]
) -> ServedValue | None: ...
def max_abs_served(
    rows: Sequence[BarRow], measure: str, marks: Mapping[str, float | None]
) -> ServedRow | ServedValue | None:
    """Return the row with the largest |value| of every strike, served; None with none above 0.

    The one ranking of a largest at a strike (strike_of_largest: above 0, the lower strike on a
    tie). Every row is looked at, on screen or not: the chart labels it.
    """
    by_strike = {r.strikePrice: r for r in rows}
    strike, _size = strike_of_largest(
        by_strike, lambda r: None if r.value is None else abs(r.value)
    )
    return None if strike is None else served(by_strike[strike], measure, marks)


@overload
def served(row: StrikeRow, measure: str, marks: Mapping[str, float | None]) -> ServedRow: ...
@overload
def served(row: StrikeValue, measure: str, marks: Mapping[str, float | None]) -> ServedValue: ...
def served(row: BarRow, measure: str, marks: Mapping[str, float | None]) -> ServedRow | ServedValue:
    """Return a per-strike row as the page draws it: its fields by name, its value's text.

    A GEX row's volume is served with its text too, and its marks: each kind of `marks` (kind ->
    its strike, None not known) whose strike is the row's, with its label (MARK_LABELS). The page
    draws the texts and the marks; it formats and compares none.
    """
    text = VALUE_TEXT[measure](row.value)
    on_row: list[Mark] = [
        {"kind": kind, "label": MARK_LABELS[kind]}
        for kind, at in marks.items()
        if at == row.strikePrice
    ]
    if isinstance(row, StrikeRow):
        return {
            "strikePrice": row.strikePrice,
            "value": row.value,
            "strike_volume": row.strike_volume,
            "strikePrice_text": strike_text(row.strikePrice),
            "text": text,
            "marks": on_row,
            "strike_volume_text": count_text(row.strike_volume),
        }
    return {
        "strikePrice": row.strikePrice,
        "value": row.value,
        "strikePrice_text": strike_text(row.strikePrice),
        "text": text,
        "marks": on_row,
    }


def left_out_said(term: str, settled: int, left: LeftOut) -> str | None:
    """Return the sentences saying which contracts a per-strike sum of `term` leaves out, or None.

    A settled contract has no time left, so it holds no vanna or charm (`settled`, 0 for a sum
    that keeps it); one with open interest that cannot be priced from what Schwab sent, with
    their open interest; and one whose open interest Schwab did not send. Each left out of every
    sum, counted and said (AGENTS.md rule 7: nothing left out is silent).
    """
    said: list[str] = []
    if settled:
        said.append(
            f"Leaves out {count_text(settled)} settled contracts: no time left, so no {term}."
        )
    if left.left_out_count:
        said.append(
            f"Leaves out {contracts_text(left.left_out_count)} with open interest whose {term}"
            f" cannot be priced from what Schwab sent (open interest"
            f" {count_text(left.left_out_oi)})."
        )
    if left.not_known:
        said.append(
            f"Leaves out {contracts_text(left.not_known)} whose open interest Schwab did not send."
        )
    return " ".join(said) if said else None


@dataclass(frozen=True)
class ExpiryChoice:
    """The expiry a panel's `params` choose: Schwab's expirationDate, or None for no one expiry."""

    expirationDate: str | None


def expiry_chosen(params: PanelAsk) -> ExpiryChoice | str:
    """Return the expiry `params` choose; the words saying why when they name none.

    The page sends `expirationDate`: one of Schwab's expirationDate instants as served, or None
    (null) for the panel's own choice of no one expiry (All Expirations; the chain's front one).
    One not sent is not one of None: the request names none. Every panel that takes an expiry
    reads it by this one rule, and only here.
    """
    if "expirationDate" not in params:
        return "the request names no expirationDate"
    expiration = params["expirationDate"]
    if not (expiration is None or isinstance(expiration, str)):
        return f"expirationDate {expiration!r} is not an expirationDate or null"
    return ExpiryChoice(expiration)


#: the expiry choice of every expiry (None), as the expiry dropdown names it
ALL_EXPIRATIONS = "All Expirations"


def expiry_named(expiration: str | None) -> str:
    """Return the expiry choice as the screen names it: its date, or All Expirations for None."""
    return ALL_EXPIRATIONS if expiration is None else expiration_text(expiration)


def rows_of(snap: TerrainSnapshot, expiration: str | None) -> StrikeRows | None:
    """Return the levels' rows of `expiration` (None: the whole book's); None when not listed."""
    return snap.per_strike if expiration is None else expiry_strike_rows(snap, expiration)


def window_asked(params: PanelAsk) -> tuple[str, float | None, int] | str:
    """Return the window a page's panel parameters ask for: (scope, centre, shift).

    The page sends all three: the scope, one of SCOPES; the centre, a strike or None (follow the
    price); the shift, a whole number of rows. Parameters that ask for none of these: the words
    saying which. A centre not sent is not a centre of None: the window names none.
    """
    scope, shift = params.get("scope"), params.get("shift")
    if scope not in SCOPES:
        return f"scope {scope!r} is not one of {', '.join(SCOPES)}"
    centre = centre_asked(params)
    if isinstance(centre, str):
        return centre
    if isinstance(shift, bool) or not isinstance(shift, int):
        return f"shift {shift!r} is not a whole number of rows"
    return scope, centre, shift


def centre_asked(params: PanelAsk) -> float | None | str:
    """Return the strike a page's panel parameters centre its rows on: a strike, or None.

    None: around the price. The words saying why when they name none: a centre not sent is not
    a centre of None. Every panel that takes a centre reads it by this one rule.
    """
    if "centre" not in params:
        return "the window names no centre"
    centre = params["centre"]
    if centre is not None and (isinstance(centre, bool) or not isinstance(centre, int | float)):
        return f"centre {centre!r} is not a strike"
    return None if centre is None else float(centre)
