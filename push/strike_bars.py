"""The per-strike bar panels: Vanna and Charm, each strike's value at the expiry chosen."""

from __future__ import annotations

from typing import Any, Literal

from calc.math_exposure_core import contracts_text
from calc.terrain_engine import LeftOut, nearest_strike
from numeric_contract import count_text
from push.answers import NotAvailable, not_available
from push.spot import resolve_spot
from push.strike_rows import (
    BarView,
    ServedValue,
    expiry_unreadable,
    rows_of,
    served,
    window_asked,
    windowed,
)
from push.verdict import LevelsVerdict, terrain_cache_get

#: a per-strike bar panel's rows in the published levels' per-strike view
type BarKey = Literal["vanna", "charm"]

#: each per-strike bar panel's published rows and how they are made
STRIKE_BAR_METHODS: dict[BarKey, str] = {
    "vanna": "the published levels' exposure book -> call_vanna - put_vanna",
    "charm": "the published levels' charm map -> call_charm - put_charm",
}


class StrikeBarPanel(LevelsVerdict):
    """A per-strike bar panel (strike_bar_payload): Vanna or Charm at the expiry chosen.

    The levels' verdict (the rows are the published levels': their state, time, age and why), the
    window's rows as the page draws them with the window's view and scope, whether there is a bar
    to draw and why not, how the rows are made, and the sentences saying the contracts the sums
    leave out (`left_out`, _left_out).
    """

    ticker: str
    available: bool
    expiry: str | None
    rows: list[ServedValue]
    view: BarView
    scope: str
    reason: str | None
    method: str
    left_out: str | None


def _left_out(key: BarKey, settled: int, left: LeftOut) -> str | None:
    """Return the sentences saying which contracts the sums leave out; None: none.

    A settled contract has no time left, so it holds no vanna or charm; of those with time left,
    one with open interest that cannot be priced from what Schwab sent, with their open interest,
    and one whose open interest Schwab did not send. Each left out of every sum, counted and said
    (AGENTS.md rule 7: nothing left out is silent).
    """
    said: list[str] = []
    if settled:
        said.append(
            f"Leaves out {count_text(settled)} settled contracts: no time left, so no {key}."
        )
    if left.contracts:
        said.append(
            f"Leaves out {contracts_text(left.contracts)} with open interest whose {key} cannot be"
            f" priced from what Schwab sent (open interest {count_text(left.open_interest)})."
        )
    if left.not_known:
        said.append(
            f"Leaves out {contracts_text(left.not_known)} whose open interest Schwab did not send."
        )
    return " ".join(said) if said else None


def strike_bar_payload(
    tk: str,
    key: BarKey,
    scope: str,
    centre: float | None,
    shift: int,
    expiry: str | None,
    now: float,
) -> StrikeBarPanel | NotAvailable:
    """Return a per-strike bar panel's answer at `now` (vanna, charm) of `expiry`.

    The published rows `key` of `expiry` (None: every expiry's, the whole book), windowed for the
    panel (windowed), each as the page draws it (served: delta-shares, compact, the row at the
    live price marked), with the levels' verdict at `now` (terrain_cache_get: the one every
    screen shows). An expiry the published chain does not list is answered with why, never
    another expiry's rows.
    """
    method = STRIKE_BAR_METHODS[key]
    levels, verdict = terrain_cache_get(tk, now)
    if levels is None:
        return not_available(tk, "no levels published for this ticker yet")
    book = rows_of(levels.snap.per_strike, expiry)
    if book is None:
        return not_available(tk, f"the chain lists no contracts for {expiry}")
    rows = book[key]
    spot_strike = nearest_strike([r.strike for r in rows], resolve_spot(tk, now=now)[0])
    win, view = windowed(rows, spot_strike, scope, centre, shift)
    return {
        "ticker": tk,
        "available": bool(rows),
        "expiry": expiry,
        **verdict,
        "rows": [served(r, key, {"spot": spot_strike}) for r in win],
        "view": view,
        "scope": scope,
        "reason": None if rows else "no usable strikes for this chain",
        "method": method,
        "left_out": _left_out(
            key, book["settled"], book["vanna_left_out" if key == "vanna" else "charm_left_out"]
        ),
    }


def strike_bars(
    key: BarKey, tk: str, now: float, params: dict[str, Any]
) -> StrikeBarPanel | NotAvailable:
    """Return the per-strike bar panel `key` of `tk` at `now` in the window `params` ask for.

    "vanna": net_vanna = call_vanna - put_vanna per strike (the Vanna panel). "charm": the charm
    walls' own map, net_charm = call_charm - put_charm per strike, delta-shares/day (the Charm
    panel). Each of the expiry the page chose (`expiry`: an expiry date, or None for every
    expiry).
    """
    asked = window_asked(params)
    if isinstance(asked, str):
        return not_available(tk, asked)
    unreadable = expiry_unreadable(params)
    if unreadable is not None:
        return not_available(tk, unreadable)
    return strike_bar_payload(tk, key, *asked, params["expiry"], now)
