"""Numeric parsing.

Schwab fields: `schwab_number`, `schwab_count` and `schwab_time_ms` only (AGENTS.md rule 2).
"""

from __future__ import annotations

import math
import numbers
from decimal import ROUND_HALF_UP, Decimal
from typing import (
    Any,
    overload,
)


def float_finite_or_none(value: Any) -> float | None:
    """Return a number of ours as a float.

    None when it is not a number (None, text, a bool) or not finite. Text is never read as a
    number.
    """
    if isinstance(value, float):  # a float, numpy's float64 included: one C type check
        return float(value) if math.isfinite(value) else None
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        return None
    v = float(value)
    return v if math.isfinite(v) else None


#: Schwab's own "no value" marker (greeks, IV, and any field Schwab could not fill).
SCHWAB_NO_VALUE: float = -999


def schwab_number(value: Any) -> float | None:
    """Return a Schwab field as sent (AGENTS.md rule 2).

    None when absent, -999, text, a bool, NaN or infinity; every other number exactly as sent, a
    reported 0 included.
    """
    if isinstance(value, float):
        return value if math.isfinite(value) and value != SCHWAB_NO_VALUE else None
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return None
    if isinstance(value, int):
        return None if value == SCHWAB_NO_VALUE else float(value)
    return None  # a list or an object: JSON's other kinds are not a number


def schwab_count(value: Any) -> float | None:
    """Return a Schwab volume, size, open interest or strike as sent.

    schwab_number, and None when negative (Schwab's field definition excludes it: a count is
    never negative, none was sent in 108 million captured messages, measured; a strike is
    written unsigned in the option symbol, Streamer API §3.2); a reported 0 is 0.
    """
    v = schwab_number(value)
    return v if v is not None and v >= 0.0 else None


def schwab_time_ms(value: Any) -> float | None:
    """Return a Schwab time, milliseconds since the epoch, as sent.

    schwab_number, and None at 0 or before. Each of Schwab's times is when an event occurred
    (Streamer API §3.1, field 34: "Last time a bid or ask updated"), and Schwab sends 0 where none
    has: an index, which has no bid or ask, is sent a quote time of 0. A time of 0 is not one.
    """
    v = schwab_number(value)
    return v if v is not None and v > 0.0 else None


def float_positive_or_none(value: Any) -> float | None:
    """Parse float; require finite value strictly greater than zero."""
    v = float_finite_or_none(value)
    return v if v is not None and v > 0.0 else None


def _rounded(value: float, places: int, scale: int = 0) -> Decimal:
    """Return `value` times 10**`scale` to `places` decimals: THE rounding of every number shown.

    From the decimal digits the value was sent with (its shortest repr, so Schwab's 0.595 is
    0.595, never the binary 0.594999...), a half rounded away from zero, as a bank rounds
    (operator, message 28: "the most precise data from Schwab but then on the screen only two
    decimal points"). Binary rounding showed 0.595 as 0.59 and 757.075 as 757.08: a half went
    up or down by the float under it. The value itself keeps every digit; only its text rounds.
    """
    exact = Decimal(repr(float(value))).scaleb(scale)
    return exact.quantize(Decimal(10) ** -places, ROUND_HALF_UP)


@overload
def price_text(value: float) -> str: ...
@overload
def price_text(value: None) -> None: ...
@overload
def price_text(value: float | None) -> str | None: ...
def price_text(value: float | None) -> str | None:
    """Return a price as the screen shows it: two decimals.

    The value keeps every digit; only this text rounds. None when there is no price, which the
    page draws as missing.
    """
    if value is None:
        return None
    return format(_rounded(value, 2), "f")


def dte_text(days: float | None) -> str | None:
    """Return Schwab's daysToExpiration as the screen shows it: 18DTE, 0DTE; None when unknown."""
    if days is None:
        return None
    return f"{days:g}DTE"


@overload
def strike_text(value: float) -> str: ...
@overload
def strike_text(value: None) -> None: ...
@overload
def strike_text(value: float | None) -> str | None: ...
def strike_text(value: float | None) -> str | None:
    """Return a strike as the heatmap lists it: to the cent, no trailing zeros (397.5, 400).

    None when there is no strike.
    """
    if value is None:
        return None
    return price_text(value).rstrip("0").rstrip(".")


def iv_text(value: float | None) -> str | None:
    """Return an implied volatility (a percent) as the screen shows it: two decimals, as a price.

    None when there is none.
    """
    return price_text(value)


def greek_text(value: float | None) -> str | None:
    """Return a Greek as the screen shows it: every digit Schwab sent, as a plain decimal.

    The shortest digits that read back as the same number, never rounded and never in exponent
    form: 0.00000001, 0.5123, -1. None when there is none.
    """
    if value is None:
        return None
    return format(Decimal(repr(float(value))).normalize(), "f")


def fixed_text(value: float | None, places: int) -> str | None:
    """Return a measure with no unit of its own as the screen shows it: `places` decimals.

    A ratio, an imbalance, a pressure or a share. None when there is none.
    """
    if value is None:
        return None
    return format(_rounded(value, places), "f")


def count_text(value: float | None) -> str | None:
    """Return a count (shares, contracts, open interest, volume) as the screen shows it.

    Whole, with thousands separators, so every unit it moves by shows: 20,010, -1,200, 950.
    None when there is no count.
    """
    if value is None:
        return None
    return format(_rounded(value, 0), ",f")


def count_noun_text(value: float, one: str, many: str) -> str:
    """Return a count with its noun as the screen says it: "1 session", "3 sessions", "1,204 calls".

    `one` is the noun for exactly one, `many` for every other count.
    """
    return f"{count_text(value)} {one if value == 1 else many}"


#: compact_text's units, each its power of ten and decimals: whole below a thousand, then two
_COMPACT_UNITS = ((0, "", 0), (3, "K", 2), (6, "M", 2), (9, "B", 2))


def compact_text(value: float | None) -> str | None:
    """Return an estimate (an exposure in delta-shares) as the screen shows it, compact.

    Two decimals in thousands, millions and billions, whole below a thousand: 1.23B, -4.56M,
    7.89K, 950. The unit is the first whose rounded value is under a thousand (999,999 is
    1.00M, never 1000.00K), billions past that. None when there is none.
    """
    if value is None:
        return None
    v = float(value)
    shown, unit = _compact(abs(v))
    return f"{'-' if v < 0 else ''}{shown}{unit}"


def _compact(size_of: float) -> tuple[str, str]:
    """Return a value of no sign as compact_text writes it, with its unit (_COMPACT_UNITS)."""
    for power, unit, places in _COMPACT_UNITS[:-1]:
        shown = _rounded(size_of, places, -power)
        if shown < 1000:
            return format(shown, "f"), unit
    power, unit, places = _COMPACT_UNITS[-1]
    return format(_rounded(size_of, places, -power), "f"), unit


@overload
def dollars_text(value: float) -> str: ...
@overload
def dollars_text(value: None) -> None: ...
@overload
def dollars_text(value: float | None) -> str | None: ...
def dollars_text(value: float | None) -> str | None:
    """Return dollars as the screen shows them, compact as compact_text: $1.23B, -$4.56M, $950.

    None when there is no amount.
    """
    text = compact_text(value)
    if text is None:
        return None
    return f"-${text[1:]}" if text.startswith("-") else f"${text}"


def signed_dollars_text(value: float | None) -> str | None:
    """Return a signed amount of dollars as the screen shows it, compact: +$1.23B, -$4.56M, $0.

    dollars_text with the sign of a change: an amount above 0 carries "+", exactly 0 none. None
    when there is no amount.
    """
    text = dollars_text(value)
    if text is None or value is None:
        return None
    return f"+{text}" if value > 0 else text


def _signed(value: float, places: int, separator: str = "") -> str:
    """Return a change to `places` decimals with its sign: THE rule of every signed change.

    Rounded by _rounded; `separator` "," groups thousands. A change keeps its true direction
    when it rounds to zero: -0.004 is "-0.00", never "+0.00" or "0.00" (operator, message 461:
    "a bank never shows a debit as +0.00"). A change of exactly 0 has no direction, so it
    carries no sign: "0.00".
    """
    shown = format(_rounded(abs(value), places), separator + "f")
    return shown if value == 0 else ("-" if value < 0 else "+") + shown


def change_percent_text(value: float | None) -> str | None:
    """Return a percent change as the screen shows it: signed, two decimals (+0.57%, -1.25%).

    Its sign by _signed. None when there is none.
    """
    if value is None:
        return None
    return f"{_signed(value, 2)}%"


def signed_count_text(value: float | None) -> str | None:
    """Return a change in a count as the screen shows it: whole, separated, signed (+1,200, -35).

    Its sign by _signed. None when there is none.
    """
    if value is None:
        return None
    return _signed(value, 0, ",")


@overload
def signed_text(value: float, places: int) -> str: ...
@overload
def signed_text(value: None, places: int) -> None: ...
@overload
def signed_text(value: float | None, places: int) -> str | None: ...
def signed_text(value: float | None, places: int) -> str | None:
    """Return a change or a lean as the screen shows it: signed, `places` decimals (+0.23, -1.20).

    Its sign by _signed. None when there is none.
    """
    if value is None:
        return None
    return _signed(value, places)


@overload
def share_text(fraction: float) -> str: ...
@overload
def share_text(fraction: None) -> None: ...
@overload
def share_text(fraction: float | None) -> str | None: ...
def share_text(fraction: float | None) -> str | None:
    """Return a share of a whole, a fraction from 0 to 1, as the screen shows it: whole ("62%").

    None when there is none.
    """
    if fraction is None:
        return None
    return f"{_rounded(fraction, 0, 2)}%"


def percent_text(value: float | None) -> str | None:
    """Return a signed percentage as the screen shows it, whole (+22%, -21%, 0%).

    None when there is none.
    """
    if value is None:
        return None
    whole = _rounded(abs(value), 0)
    return "0%" if whole == 0 else f"{'+' if value > 0 else '-'}{whole}%"
