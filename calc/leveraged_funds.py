"""What the leveraged and inverse funds must trade by the close, from Schwab's /quotes fields.

A fund that promises `leverage` times its index's return each day ends a day the index moved by
`r` holding leverage x assets x (1 + r) of exposure and needing leverage x assets x
(1 + leverage x r): it trades the difference, assets x (leverage^2 - leverage) x r, near the
close (docs/SOURCES.md cheng-madhavan-2009). The factor is positive for a long fund
and an inverse one alike, so both buy on an up day and sell on a down day. Schwab sends each
fund's leverage (`fundLeverageFactor`, in percent), its shares (`sharesOutstanding`) and its
prior close (`closePrice`); it sends no net asset value (`nAV` is absent, captured 2026-12-11),
so a fund's assets are its shares at that close (est.).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from numeric_contract import schwab_number

#: the daily leveraged and inverse funds on each ticker's index or stock, by the ticker the
#: matrix shows. Schwab names no fund's index, so the list is ours; a symbol counts only once
#: Schwab has sent its leverage, shares and close (read_fund)
FUNDS: Mapping[str, tuple[str, ...]] = {
    "SPY": ("UPRO", "SPXL", "SSO", "SH", "SDS", "SPXU", "SPXS"),
    "$SPX": ("UPRO", "SPXL", "SSO", "SH", "SDS", "SPXU", "SPXS"),
    "QQQ": ("TQQQ", "QLD", "PSQ", "QID", "SQQQ"),
    "IWM": ("TNA", "UWM", "TZA", "TWM"),
    "TSLA": ("TSLL", "TSLQ"),
    "NVDA": ("NVDL", "NVDS"),
}

NO_FUNDS = "no leveraged fund is listed for this ticker"
FUNDS_NOT_SENT = "Schwab has not sent the leveraged funds' shares and leverage yet"
NO_CHANGE = "Schwab has sent no change on the day for this ticker"
SESSION_OVER = "today's regular session has no time left"


@dataclass(frozen=True)
class Fund:
    """One fund as Schwab sent it: its multiple of the index's daily return and its assets.

    `leverage`: Schwab's fundLeverageFactor over 100 (3.0, -2.0); `assets`: sharesOutstanding x
    closePrice, dollars at the prior close (est.: the market's close, not the net asset value).
    """

    symbol: str
    leverage: float
    assets: float


def fund_symbols() -> list[str]:
    """Return every listed fund once, in order: the symbols of the one /quotes request."""
    return sorted({symbol for funds in FUNDS.values() for symbol in funds})


def read_fund(symbol: str, entry: Mapping[str, Any]) -> Fund | None:
    """Return `symbol`'s fund from Schwab's /quotes entry (its fundamental and quote blocks).

    None when Schwab sent no number for its leverage, its shares or its close.
    """
    fundamental: Mapping[str, Any] = entry.get("fundamental", {})
    quote: Mapping[str, Any] = entry.get("quote", {})
    factor = schwab_number(fundamental.get("fundLeverageFactor"))
    shares = schwab_number(fundamental.get("sharesOutstanding"))
    close = schwab_number(quote.get("closePrice"))
    if factor is None or shares is None or close is None:
        return None
    return Fund(symbol, factor / 100.0, shares * close)


def rebalance(
    listed: bool, funds: Iterable[Fund], change_percent: float | None, days_left: float | None
) -> tuple[float | None, str | None]:
    """Return (the funds' net trade by today's close in dollars, positive a buy; why none).

    `listed`: whether the ticker has a fund on FUNDS; `funds`: those Schwab has sent;
    `change_percent`: Schwab's change on the day for the ticker, in percent, which moves the
    trade with every tick; `days_left`: the time left in today's regular session, None when it
    has none (the funds have traded).
    """
    held = list(funds)
    if not listed:
        return None, NO_FUNDS
    if not held:
        return None, FUNDS_NOT_SENT
    if change_percent is None:
        return None, NO_CHANGE
    if days_left is None:
        return None, SESSION_OVER
    moved = change_percent / 100.0
    return sum(f.assets * (f.leverage**2 - f.leverage) * moved for f in held), None
