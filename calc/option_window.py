"""The matrix's look-back: what one option volume step adds, and what a window reads per strike.

Pure functions (a Calculator). The record they read is kept by the order-flow state as each
LEVELONE_OPTIONS message arrives (app.options.order_flow.state.OrderFlowState): each contract's
volume and volatility at each minute's start, and its running totals of the steps below. A window
starts on a whole minute, the way a bar does, and says its own start (docs/derived_register.md
"Look-back window").
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from calc.confluence_composite import NOT_HELD, SIDES, StrikeLookBack, has_bid
from calc.l1_trade_observation import trade_sign
from option_contract import OptionContract

#: the running totals each step adds to, in this order: contracts bought (the last trade above the
#: middle of the quote in force), sold (below it), unknown (on it, or no quote in force), the
#: hedging flow in dollars of stock per share the contract is on (strike_look_back multiplies it
#: by the chain's multiplier), and the contracts whose flow is not known (no delta or no price of
#: the stock on the message, or no side), the premium traded per share the contract is on (the
#: step x the price of the trade it came with: matrix decision T3), and the contracts that came
#: with no trade, whose premium is not known
TOTALS = ("bought", "sold", "unknown", "flow", "unpriced", "premium", "no_trade")
#: the total a step's side adds it to: above the middle bought, below sold, no side unknown
SIDE_TOTAL = {1: 0, -1: 1, None: 2}
FLOW, UNPRICED, PREMIUM, NO_TRADE = 3, 4, 5, 6


def step_totals(
    step: float,
    price: float | None,
    size: float | None,
    bid: float | None,
    ask: float | None,
    delta: float | None,
    underlying: float | None,
) -> tuple[float, ...]:
    """Return what one rise of a contract's TOTAL_VOLUME adds to its running totals (TOTALS).

    Schwab sends a contract's volume about once a second, so a step is often several trades
    and shows only its last (LAST_PRICE, LAST_SIZE): on SPY's same-day expiry of 2026-12-09,
    89% of 7,638,629 contracts came in such steps, and the next trade of a contract was on the
    same side 52.5% of the time, so one trade's side says nothing of the others (operator,
    message 204). The side is read for the contracts of that last trade alone (`size`, at most
    the step): `price` against the middle of the quote in force when it traded (`bid`, `ask`:
    calc.l1_trade_observation.quote_in_force): above, bought; below, sold; on it or with no
    quote, unknown, never the tick test (decision 64, O-4). The step's other contracts, and all
    of it when the trade's size was not sent, are unknown. Its hedging flow per share the
    contract is on is those sided contracts x Schwab's streamed `delta` x the stock price the
    message carried (`underlying`): the stock the dealers on the other side would trade, on the
    convention (confluence_composite.FLOW_ASSUMPTION); contracts with no side, no delta or no
    price are counted apart (`unpriced`), never guessed. Its premium per share is the step x
    `price`, every contract of the step at its last trade's price (est., decision T3); a step
    that came with no trade (`price` None) is counted apart (`no_trade`), never priced.
    """
    side = trade_sign(price, bid, ask, None)
    adds = [0.0] * len(TOTALS)
    seen = 0.0
    if side is not None and size is not None:
        seen = min(size, step)
        adds[SIDE_TOTAL[side]] += seen
    adds[SIDE_TOTAL[None]] += step - seen
    priced = 0.0
    if side is not None and seen > 0 and delta is not None and underlying is not None:
        priced = seen
        adds[FLOW] += side * seen * delta * underlying
    adds[UNPRICED] += step - priced
    if price is None:
        adds[NO_TRADE] += step
    else:
        adds[PREMIUM] += step * price
    return tuple(adds)


@dataclass(frozen=True)
class OptionFlow:
    """The day's option trades of a chain as the stock their hedge is, est. (option_flow).

    `hedge`: the stock the dealers on the other side of the day's trades would have traded, in
    dollars, positive bought; None when a contract that traded has no multiplier. `gross`: the
    sum of each contract's size of it, the scale `hedge` is read on. `sided` of `traded`: the
    contracts whose side is known, of all the day's.
    """

    hedge: float | None
    gross: float
    sided: float
    traded: float


def option_flow(contracts: Iterable[OptionContract], held: Mapping[str, LookBack]) -> OptionFlow:
    """Return the day's hedging flow of `contracts` from each one's record of the day (`held`).

    Each contract's running flow per share (TOTALS, the steps the stream held, each read by its
    last trade against the quote in force) times the chain's multiplier, summed
    (confluence_composite.FLOW_ASSUMPTION). The day's contracts are each contract's newest
    TOTAL_VOLUME, the stream's where it has a record (the chain's is the older), else the
    chain's; those with a side are the steps read as bought or sold, so a contract the stream
    did not hold from its first trade lowers the share.
    """
    hedge: float | None = 0.0
    gross = sided = traded = 0.0
    for c in contracts:
        if c.symbol is None or c.symbol not in held:
            # not on the stream today: its trades count in the day's, none with a side
            if c.TOTAL_VOLUME is not None:
                traded += c.TOTAL_VOLUME
            continue
        look = held[c.symbol]
        if look.volume_ends[1] is not None:
            traded += look.volume_ends[1]
        sided += look.window_totals[0] + look.window_totals[1]
        per_share = look.window_totals[FLOW]
        if per_share == 0:
            continue
        if c.multiplier is None or hedge is None:
            hedge = None
            continue
        gross += abs(c.multiplier * per_share)
        hedge += c.multiplier * per_share
    return OptionFlow(hedge, gross, sided, traded)


@dataclass(frozen=True)
class LookBack:
    """One contract over a window: its values at the window's start and now, and the steps between.

    `volume_ends` and `iv_ends`: its volume and volatility (at the start, now), each None when
    not known; `window_totals`: what its steps added in the window, by TOTALS. Read from the
    order-flow state's record (OrderFlowState.look_back), whose record must have begun before the
    window did.
    """

    volume_ends: tuple[float | None, float | None]
    iv_ends: tuple[float | None, float | None]
    window_totals: tuple[float, ...]


def _iv_change(looks: list[tuple[OptionContract, LookBack]], side: str) -> float | None:
    """Return one side's Schwab volatility now less at the window's start, in vol points.

    The side's contract at the strike (`side`: CALL or PUT); None when it has none, when its
    volatility at either end is not known, when its bid is 0 or not sent (has_bid: the level
    reads "-" then, and so does its change), or when two of its contracts changed by two amounts.
    """
    ends = [look.iv_ends if has_bid(c) else (None, None) for c, look in looks if c.putCall == side]
    changes = {None if start is None or now is None else now - start for start, now in ends}
    return next(iter(changes)) if len(changes) == 1 else None


def _premium(looks: list[tuple[OptionContract, LookBack]], side: str) -> float:
    """Return one side's premium traded in the window, in dollars: per share x the multiplier."""
    return sum(
        c.multiplier * look.window_totals[PREMIUM]
        for c, look in looks
        if c.putCall == side and c.multiplier is not None
    )


def strike_look_back(
    contracts: list[OptionContract], held: Mapping[str, LookBack]
) -> StrikeLookBack:
    """Return one strike's readings over the window from its contracts' look-backs (`held`).

    A reading is known only when every contract at the strike was held over the whole window
    (the stream kept it, its volume with it, from before the window began): a strike missing one
    is "-", never a part, for the steps of a contract whose volume the stream did not hold at the
    start were never read. Each side's volatility change is its own contract's, Schwab's
    volatility at each end (_iv_change). The hedging flow is each contract's per share times the
    shares it is on, the chain's multiplier (a term Schwab sends with the contract); one not sent
    leaves the strike's flow unknown. The premium traded is each contract's per share times its
    multiplier, in dollars, (calls, puts); not known when a multiplier was not sent or a step of
    the window came with no trade to price it. A TOTAL_VOLUME Schwab lowered within the window
    (SPY's 12/07 725 put, 41,400 to 41,398 on 2026-12-07) leaves the strike's volume, sides, flow
    and premium not known, the contracts taken back counted (`lowered`): the steps before the
    fall stand in the totals, and which of them Schwab took back is not known.
    """
    looks = [(c, held[c.symbol]) for c in contracts if c.symbol is not None and c.symbol in held]
    traded = [
        (c, now - start)
        for c, look in looks
        if (start := look.volume_ends[0]) is not None and (now := look.volume_ends[1]) is not None
    ]
    if not looks or len(traded) != len(contracts):
        return NOT_HELD
    changes = tuple(_iv_change(looks, side) for side in SIDES)
    # each rise is a step in exactly one of bought, sold and unknown, so a contract's steps add
    # up to its volume's change unless Schwab lowered the volume within the window; then they
    # exceed it by the contracts taken back, and which trades those were is not known
    lowered = sum(
        sum(look.window_totals[:3]) - step
        for (_c, look), (_held, step) in zip(looks, traded, strict=True)
    )
    if lowered:
        return StrikeLookBack(None, changes, None, None, None, None, None, None, lowered)
    calls = sum(step for c, step in traded if c.putCall == "CALL")
    # a contract sent with neither side is on neither leg, as the exposure book places it
    puts = sum(step for c, step in traded if c.putCall == "PUT")
    flow: float | None = 0.0
    for c, look in looks:
        m = c.multiplier
        flow = None if flow is None or m is None else flow + m * look.window_totals[FLOW]
    sums = [sum(look.window_totals[k] for _c, look in looks) for k in range(len(TOTALS))]
    priced = sums[NO_TRADE] == 0 and all(c.multiplier is not None for c, _look in looks)
    return StrikeLookBack(
        look_volume_legs=(calls, puts),
        iv_change_legs=changes,
        bought=sums[0],
        sold=sums[1],
        unknown=sums[2],
        flow=flow,
        unpriced=sums[UNPRICED],
        premium_legs=(_premium(looks, "CALL"), _premium(looks, "PUT")) if priced else None,
        lowered=0.0,
    )
