"""What the leveraged and inverse funds must trade by the close, from Schwab's /quotes fields.

A fund that promises `leverage` times its index's return each day ends a day the index moved by
`r` holding leverage x assets x (1 + r) of exposure and needing leverage x assets x
(1 + leverage x r): it trades the difference, assets x (leverage^2 - leverage) x r, near the
close (docs/SOURCES.md cheng-madhavan-2009). The factor is positive for a long fund and an
inverse one alike, so both buy on an up day and sell on a down day. Schwab sends each fund's
leverage (`fundLeverageFactor`, in percent), its shares (`sharesOutstanding`) and its prior
close (`closePrice`); it sends no net asset value (`nAV` is absent, captured 2026-12-11), so a
fund's assets are its shares at that close (est.).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

#: the daily leveraged and inverse funds on each ticker's index or stock, by the ticker the
#: matrix shows. Schwab names no fund's index, so the list is ours, from the issuers' product
#: lists (ProShares, Direxion, MAX exchange-traded notes; read 2026-12-25, when Schwab's
#: fundLeverageFactor matched the issuer's multiple for every one); a symbol counts only once
#: Schwab has sent its leverage, shares and close (Fund). AMZN's three are Schwab's own
#: answer (/quotes, 2026-12-27: fundLeverageFactor AMZU 200.0, AMZZ 200.0, AMZD -100.0; AMZZ
#: named by its issuer's page, GraniteShares, read by the outside audit that day); Schwab's
#: instrument search names no fund's stock, so the list is the funds counted, not a proof
#: that there is no other
_SP500 = ("UPRO", "SPXL", "SSO", "SH", "SDS", "SPXU", "SPXS", "SPUU", "SPDN", "SPYU")
FUNDS: Mapping[str, tuple[str, ...]] = {
    "SPY": _SP500,
    "$SPX": _SP500,
    "QQQ": ("TQQQ", "QLD", "PSQ", "QID", "SQQQ"),
    "IWM": ("TNA", "UWM", "TZA", "TWM", "URTY", "SRTY", "RWM"),
    "TSLA": ("TSLL", "TSLQ"),
    "NVDA": ("NVDL", "NVDS"),
    "AMZN": ("AMZU", "AMZZ", "AMZD"),
}
#: the tickers checked and found to have no daily leveraged or inverse fund of their own, each
#: with why: a fund of VIX futures follows the futures, whose day's return Schwab's change of
#: $VIX is not, so it rebalances on a number the matrix does not hold for the index
NO_FUND_FOLLOWS: Mapping[str, str] = {
    "$VIX": (
        "no leveraged fund follows the VIX index itself: the funds of VIX futures follow the "
        "futures"
    ),
}

#: a ticker in neither list: whether a leveraged fund follows it has not been checked, so its
#: funds' trade is not known (never $0)
COVERAGE_UNKNOWN = "leveraged-fund coverage has not been checked for this ticker"
NOT_SENT_HEAD = "Schwab has not sent today the shares, leverage or close of "
NO_CHANGE = "Schwab has sent no regular-session change on the day for this ticker"
SESSION_OVER = "no regular session is left today"
NOT_TRADED_TODAY = (
    "no regular trade today yet: Schwab's change on the day is the last session's, which the funds "
    "rebalanced at its close"
)
#: the reasons that say the funds' trade is a worked-out $0: their day's return is still 0,
#: or they have traded
FUNDS_AT_REST = frozenset({NOT_TRADED_TODAY, SESSION_OVER})
#: the reasons that say the funds owe nothing by the close: at rest, or no fund follows the
#: ticker. Any other reason says their trade is not known
FUNDS_OWE_NOTHING = FUNDS_AT_REST | frozenset(NO_FUND_FOLLOWS.values())


def funds_not_sent(missing: Iterable[str]) -> str:
    """Return why the funds' trade is not known while Schwab has not sent `missing` today."""
    return f"{NOT_SENT_HEAD}{', '.join(sorted(missing))}"


@dataclass(frozen=True)
class Fund:
    """One fund as Schwab's /quotes sent it, each field under Schwab's name, as sent.

    `fundLeverageFactor`: its multiple of the index's daily return in percent (300.0, -200.0);
    `sharesOutstanding`: its shares; `closePrice`: its prior close.
    """

    symbol: str
    fundLeverageFactor: float
    sharesOutstanding: float
    closePrice: float


def fund_symbols() -> list[str]:
    """Return every listed fund once, in order: the symbols of the one /quotes request."""
    return sorted({symbol for funds in FUNDS.values() for symbol in funds})


def owed(fund: Fund, moved: float) -> float:
    """Return `fund`'s trade by the close in dollars on a day its index returned `moved`.

    Its assets, shares x the prior close (est.), x (leverage^2 - leverage) x `moved`.
    """
    leverage = fund.fundLeverageFactor / 100.0
    return fund.sharesOutstanding * fund.closePrice * (leverage**2 - leverage) * moved


def rebalance(
    listed: Iterable[str] | None,
    funds: Iterable[Fund],
    change_percent: float | None,
    traded_today: bool,
    days_left: float | None,
) -> tuple[float | None, str | None]:
    """Return (the funds' net trade by today's close in dollars, positive a buy; why none).

    `listed`: the ticker's funds, None for a ticker whose funds have not been checked
    (COVERAGE_UNKNOWN: not known, never $0); `funds`: those of them Schwab has sent today,
    and with one missing there is no trade, never a part sum, and the missing are named
    (funds_not_sent); `change_percent`: Schwab's regular-session
    change on the day for the ticker, in percent, which moves the trade with every tick;
    `traded_today`: whether that change is today's (the regular session has traded since today's
    open; before it the change is the last session's, which the funds traded at its close);
    `days_left`: the time left in today's regular session, None when it has none (the funds
    have traded).

    The reasons that say the funds are at rest (FUNDS_AT_REST) are read first: with no
    regular trade today or no session left their trade is $0 whatever Schwab has sent of them
    and whichever funds there are, and only a day that has traded can lack a fund or its change.
    """
    if not traded_today:
        return None, NOT_TRADED_TODAY
    if days_left is None:
        return None, SESSION_OVER
    if listed is None:
        return None, COVERAGE_UNKNOWN
    held = list(funds)
    missing = set(listed) - {f.symbol for f in held}
    if missing:
        return None, funds_not_sent(missing)
    if change_percent is None:
        return None, NO_CHANGE
    return sum(owed(f, change_percent / 100.0) for f in held), None
