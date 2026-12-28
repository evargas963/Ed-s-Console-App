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

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import TypedDict

from numeric_contract import count_noun_text, fixed_text, signed_dollars_text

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
NOT_SENT_HEAD = "Schwab has not sent today "
#: what is said of a fund Schwab has not answered for today: which field is not known
NOT_SENT_FIELDS = "the shares, leverage or close"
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


#: no fund answered for without a field
NONE_LACKING: Mapping[str, Sequence[str]] = MappingProxyType({})


def funds_not_sent(
    missing: Iterable[str],
    lacking: Mapping[str, Sequence[str]] = NONE_LACKING,
    sent: tuple[Sequence[str], float] | None = None,
) -> str:
    """Return why the funds' trade is not known while Schwab has not sent `missing` today.

    `lacking`: of them, the funds Schwab answered for without a number for a field, with
    Schwab's names of those fields: each is named with its fields; the rest, not answered
    for, are named together. `sent`: the funds it did send and the trade they alone work out
    to (dollars, positive a buy), said beside the reason and counted nowhere: a part of the
    funds is never the funds' trade. None when none was sent or the day's change is not known.
    """
    missing = sorted(missing)
    whole = [symbol for symbol in missing if symbol not in lacking]
    said = [f"{NOT_SENT_FIELDS} of {', '.join(whole)}"] if whole else []
    said += [f"the {', '.join(lacking[s])} of {s}" for s in missing if s in lacking]
    reason = f"{NOT_SENT_HEAD}{'; '.join(said)}"
    if sent is None:
        return reason
    symbols, part = sent
    return (
        f"{reason} (the funds it has sent, {', '.join(sorted(symbols))}, alone work out to "
        f"{signed_dollars_text(part)}: not counted)"
    )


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


class FundMark(TypedDict):
    """One fund as a session's mark keeps it for the next morning's check, as Schwab sent it."""

    symbol: str
    fundLeverageFactor: float
    sharesOutstanding: float
    closePrice: float


class FundCheck(TypedDict):
    """A morning's check of the funds' trade of the session before, in dollars (est.).

    `calculated_trade`: what the rule said they owed at that session's change on the day
    (owed, summed); `actual_trade`: what holding their multiple took, from the shares and
    close Schwab sent the next morning (fund_check).
    """

    calculated_trade: float
    actual_trade: float


@dataclass(frozen=True)
class FundTrust:
    """How far the funds' calculated trade is counted (est.).

    `gain`: the share of it counted, 0 to 1; `mornings`: the mornings of the record that
    checked it.
    """

    gain: float
    mornings: int


def fund_marks(funds: Iterable[Fund]) -> list[FundMark]:
    """Return each of `funds` as a session's mark keeps it, Schwab's fields as sent."""
    return [
        {
            "symbol": f.symbol,
            "fundLeverageFactor": f.fundLeverageFactor,
            "sharesOutstanding": f.sharesOutstanding,
            "closePrice": f.closePrice,
        }
        for f in funds
    ]


def fund_check(
    marks: Sequence[FundMark], change_percent: float, after: Iterable[Fund]
) -> FundCheck | None:
    """Return the check of a session's `marks` against the funds Schwab sent the next morning.

    A fund of leverage m that began the session with assets A (its shares x its prior close)
    ends it, the index having returned r, holding m x A x (1 + r) of exposure; the next
    morning Schwab sends its shares and that session's close, so its assets then, money in
    and out included, and the exposure it needs is m x those. What it traded is the
    difference; with no money in or out that is the rule's own A x (m^2 - m) x r, and the
    money in or out is what the rule does not see (docs/SOURCES.md ivanov-lenkey-2014).
    `change_percent`: the session's change on the day of the ticker, in percent. None when a
    marked fund is not among `after`: a part sum checks nothing.
    """
    sent = {f.symbol: f for f in after}
    if any(mark["symbol"] not in sent for mark in marks):
        return None
    moved = change_percent / 100.0
    calculated = 0.0
    actual = 0.0
    for mark in marks:
        leverage = mark["fundLeverageFactor"] / 100.0
        began = mark["sharesOutstanding"] * mark["closePrice"]
        now = sent[mark["symbol"]]
        calculated += began * (leverage**2 - leverage) * moved
        actual += leverage * (now.sharesOutstanding * now.closePrice - began * (1.0 + moved))
    return {"calculated_trade": calculated, "actual_trade": actual}


def fund_gain(checks: Sequence[FundCheck], prior_mornings: int) -> FundTrust:
    """Return how far the calculated trade is counted, from the mornings that checked it.

    The share of the calculated trade the actual one bore out: the mornings' least-squares
    slope of actual on calculated through nothing, held to 0 to 1 (the rule is never counted
    past whole nor turned over), beside the prior that the published rule is right (1),
    counted as `prior_mornings` mornings. A morning whose calculated trade was $0 checks
    nothing. With no morning the prior stands: the trade is counted whole, and that is said.
    """
    told = [c for c in checks if c["calculated_trade"] != 0]
    if not told:
        return FundTrust(1.0, 0)
    slope = sum(c["actual_trade"] * c["calculated_trade"] for c in told) / sum(
        c["calculated_trade"] ** 2 for c in told
    )
    borne = min(1.0, max(0.0, slope))
    return FundTrust((prior_mornings + len(told) * borne) / (prior_mornings + len(told)), len(told))


def trusted_trade(
    funds: tuple[float | None, str | None], trust: FundTrust
) -> tuple[float | None, str | None]:
    """Return the funds' trade (rebalance) counted at its trust; one not known stays so."""
    due, reason = funds
    if due is None:
        return funds
    return trust.gain * due, reason


def funds_trust_words(trust: FundTrust, prior_mornings: int) -> str:
    """Return how far the funds' calculated trade is counted, in words (est.)."""
    return (
        f"counted at {fixed_text(100.0 * trust.gain, 0)}% of the trade worked out from "
        "Schwab's fields as sent for the funds listed here (the published rule counted as "
        f"{count_noun_text(prior_mornings, 'morning', 'mornings')}, with {trust.mornings} of "
        "our own mornings checked against the funds' shares and close the next morning; money "
        "moving in and out of the funds is published to cut the trade by up to 74% on "
        "large-move days), or $0 while they are at rest (no regular trade yet today, or the "
        "session over); a fund not in the list is not counted."
    )


def rebalance(
    listed: Iterable[str] | None,
    funds: Iterable[Fund],
    change_percent: float | None,
    traded_today: bool,
    days_left: float | None,
    lacking: Mapping[str, Sequence[str]] = NONE_LACKING,
) -> tuple[float | None, str | None]:
    """Return (the funds' net trade by today's close in dollars, positive a buy; why none).

    `listed`: the ticker's funds, None for a ticker whose funds have not been checked
    (COVERAGE_UNKNOWN: not known, never $0); `funds`: those of them Schwab has sent today,
    and with one missing there is no trade, never a part sum, and the missing are named,
    each with the fields Schwab sent no number for (`lacking`), beside what the funds it
    did send alone work out to (funds_not_sent); `change_percent`: Schwab's regular-session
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
    if missing and (change_percent is None or not held):
        return None, funds_not_sent(missing, lacking)
    if change_percent is None:
        return None, NO_CHANGE
    due = sum(owed(f, change_percent / 100.0) for f in held)
    if missing:
        return None, funds_not_sent(missing, lacking, ([f.symbol for f in held], due))
    return due, None
