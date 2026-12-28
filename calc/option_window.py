"""The matrix's look-back: what one option volume step adds, and what a window reads per strike.

Pure functions (a Calculator). The record they read is kept by the order-flow state as each
LEVELONE_OPTIONS message arrives (app.options.order_flow.state.OrderFlowState): each contract's
volume and volatility at each minute's start, and its running totals of the steps below. A window
starts on a whole minute, the way a bar does, and says its own start (docs/derived_register.md
"Look-back window").
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from itertools import pairwise
from statistics import NormalDist

from calc.confluence_composite import NOT_HELD, SIDES, StrikeLookBack, has_bid
from calc.l1_trade_observation import KeptPrint, trade_sign
from calc.order_flow import Book
from option_contract import OptionContract, StreamedTop

#: the running totals each step adds to, in this order: contracts the customer bought (the last
#: trade's side: customer_side), sold, unknown (no side, or no quote in force), the
#: hedging flow in dollars of stock per share the contract is on (strike_look_back multiplies it
#: by the chain's multiplier), and the contracts whose flow is not known (no delta or no price of
#: the stock on the message, or no side), the premium traded per share the contract is on (the
#: step x the price of the trade it came with: matrix decision T3), and the contracts that came
#: with no trade, whose premium is not known
#: then the estimate of the unknown contracts' side (docs/decisions.md: measure first,
#: estimate last): those est. bought and est. sold (_estimated), and the contract's own record of
#: its price moves net of the stock's: their count, their sum and the sum of their squares, whose
#: mean and standard deviation a move is read against
TOTALS = (
    "bought",
    "sold",
    "unknown",
    "flow",
    "unpriced",
    "premium",
    "no_trade",
    "est_bought",
    "est_sold",
    "moves",
    "moves_sum",
    "moves_squared",
)
#: the total a step's side adds it to: the customer bought, sold, no side unknown
SIDE_TOTAL = {1: 0, -1: 1, None: 2}
FLOW, UNPRICED, PREMIUM, NO_TRADE, EST_BOUGHT, EST_SOLD, MOVES = range(3, 10)
MOVES_SUM, MOVES_SQUARED = 10, 11


@dataclass(frozen=True)
class StepQuotes:
    """A contract's quote at its trade before a volume step, and at the step's own trade.

    `top_before`, `top`: Schwab's top of book then and now, each field None when not sent;
    `underlying_before`: Schwab's UNDERLYING_PRICE at the trade before; `moves`,
    `moves_sum`, `moves_squared`: the contract's running count of price moves net of the
    stock's before this step, their sum, and the sum of their squares.
    """

    top_before: StreamedTop
    underlying_before: float | None
    top: StreamedTop
    moves: float
    moves_sum: float
    moves_squared: float


def _taken(
    price_before: float | None,
    size_before: float | None,
    price: float | None,
    size: float | None,
) -> float:
    """Return the contracts a side of the quote lost over a step, est.

    The fall in its size at an unchanged price; 0 when the price changed (a quote that moved
    says nothing of a trade: an option's quote follows its stock, and a same-day option's
    falls all day with no trade, 2026-12-11) or a value was not sent. An upper bound on what
    traded there: a cancelled order lowers a size too.
    """
    if size_before is None or size is None or price_before is None or price != price_before:
        return 0.0
    return max(0.0, size_before - size)


def _estimated(
    rest: float, quotes: StepQuotes, delta: float | None, underlying: float | None
) -> tuple[float, float, float, float, float]:
    """Return a step's unknown contracts est. bought and sold, and its move for the record.

    `rest`: the step's contracts the last trade gave no side. First what the quote itself shows
    (_taken): contracts taken at the ask are bought, at the bid sold, up to `rest` and in their
    proportion. Then, for what is left, bulk volume classification (Easley, López de Prado and
    O'Hara 2012): the share bought is the normal distribution's at the contract's price move
    over the step net of the stock's (the middle of its quote now less before, less `delta` x the
    stock's change), less the mean of its moves before this one (a same-day option's price falls
    all day with no trade), over their standard deviation; with no move known or fewer than
    two moves that differ before it, what is left stays unknown. The move is returned (1.0, the
    move and its square) to join the contract's record, zeros when not known.
    """
    was, now = quotes.top_before, quotes.top
    asks = _taken(was.ASK_PRICE, was.ASK_SIZE, now.ASK_PRICE, now.ASK_SIZE)
    bids = _taken(was.BID_PRICE, was.BID_SIZE, now.BID_PRICE, now.BID_SIZE)
    lost = asks + bids
    covered = min(rest, lost)
    bought = covered * asks / lost if lost else 0.0
    sold = covered - bought
    held = (was.BID_PRICE, was.ASK_PRICE, now.BID_PRICE, now.ASK_PRICE)
    if None in held or delta is None or underlying is None or quotes.underlying_before is None:
        return bought, sold, 0.0, 0.0, 0.0
    bid_before, ask_before, bid, ask = (v for v in held if v is not None)
    move = (bid + ask - bid_before - ask_before) / 2.0 - delta * (
        underlying - quotes.underlying_before
    )
    mean = quotes.moves_sum / quotes.moves if quotes.moves else 0.0
    spread = quotes.moves_squared / quotes.moves - mean * mean if quotes.moves else 0.0
    if spread > 0:
        share = NormalDist().cdf((move - mean) / math.sqrt(spread))
        bought += (rest - covered) * share
        sold += (rest - covered) * (1.0 - share)
    return bought, sold, 1.0, move, move * move


def _whole_quote(price: float | None, size: float | None, quote: StreamedTop) -> int | None:
    """Return the trade size rule's side of a trade: +1 a customer's buy, -1 a sell, else None.

    A trade whose size is the whole size quoted at the bid is a customer's resting order to buy,
    filled by a market maker; the whole size at the ask, a customer's order to sell (Grauer,
    Schuster and Uhrig-Homburg 2026, section 4.1; docs/SOURCES.md grauer-2026). Read only for a
    trade priced at or inside the quote and when the two sizes differ, as the paper refines it;
    None when it does not apply or a value was not sent.
    """
    bid, ask, bid_size, ask_size = quote.BID_PRICE, quote.ASK_PRICE, quote.BID_SIZE, quote.ASK_SIZE
    if price is None or bid is None or ask is None or not bid <= price <= ask:
        return None
    if size is None or bid_size is None or ask_size is None or bid_size == ask_size:
        return None
    return {bid_size: 1, ask_size: -1}.get(size)


def _deeper(quote: StreamedTop) -> int | None:
    """Return the depth rule's side of a trade on the middle: +1 a customer's buy, -1 a sell.

    A buy when more is quoted at the ask than at the bid, a sell when more at the bid (the
    same paper, section 4.4); None when the sizes are equal or one was not sent.
    """
    if quote.BID_SIZE is None or quote.ASK_SIZE is None or quote.BID_SIZE == quote.ASK_SIZE:
        return None
    return 1 if quote.ASK_SIZE > quote.BID_SIZE else -1


def customer_side(price: float | None, size: float | None, quote: StreamedTop) -> int | None:
    """Return the customer's side of an option trade: +1 bought, -1 sold, None not known. est.

    The one producer of this side, for the look-back's bought and sold and for the newest
    trade (the tape's cumulative delta reads the other side, the aggressor's:
    calc.l1_trade_observation.signed_walk).
    Whose position the trade was for, not who crossed the spread: in options a customer often
    rests an order at the bid or the ask and a market maker fills it, and a rule that reads the
    price alone then gives the market maker's side. `quote` is the quote in force when the trade
    was made (calc.l1_trade_observation.quote_in_force). In the paper's order (grauer-2026): the
    trade size rule (_whole_quote); else the quote rule, above the middle of the quote bought,
    below it sold (trade_sign, never the tick test: decision 64, O-4); and on the middle, the
    depth rule (_deeper). The paper scores this order 72.30% right on trades whose customer
    side is known (its Table 9), about 15 points above the quote rule alone (its Table 5).
    """
    whole = _whole_quote(price, size, quote)
    if whole is not None:
        return whole
    bid, ask = quote.BID_PRICE, quote.ASK_PRICE
    if price is not None and bid is not None and ask is not None and price == (bid + ask) / 2.0:
        return _deeper(quote)
    return trade_sign(price, bid, ask, None)


def step_totals(
    step: float,
    price: float | None,
    size: float | None,
    quote: StreamedTop,
    delta: float | None,
    underlying: float | None,
    quotes: StepQuotes | None,
) -> tuple[float, ...]:
    """Return what one rise of a contract's TOTAL_VOLUME adds to its running totals (TOTALS).

    Schwab sends a contract's volume about once a second, so a step is often several trades
    and shows only its last (LAST_PRICE, LAST_SIZE): on SPY's same-day expiry of 2026-12-09,
    89% of 7,638,629 contracts came in such steps, and the next trade of a contract was on the
    same side 52.5% of the time, so one trade's side says nothing of the others (operator,
    message 204). The side is read for the contracts of that last trade alone (`size`, at most
    the step): the customer's side of it against the quote in force when it traded (`quote`:
    calc.l1_trade_observation.quote_in_force; customer_side); with no side or no quote,
    unknown. The step's other contracts, and all
    of it when the trade's size was not sent, are unknown. Its hedging flow per share the
    contract is on is those sided contracts x Schwab's streamed `delta` x the stock price the
    message carried (`underlying`): the stock the dealers on the other side would trade, on the
    convention (confluence_composite.FLOW_ASSUMPTION); contracts with no side, no delta or no
    price are counted apart (`unpriced`), never guessed. Its premium per share is the step x
    `price`, every contract of the step at its last trade's price (est., decision T3); a step
    that came with no trade (`price` None) is counted apart (`no_trade`), never priced. The
    unknown contracts' side is then estimated from the quote over the step (`quotes`, None when
    no version was taken before it: _estimated), est., counted apart from the measured.
    """
    side = customer_side(price, size, quote)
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
    if quotes is not None:
        adds[EST_BOUGHT:] = _estimated(step - seen, quotes, delta, underlying)
    return tuple(adds)


#: how much older than a contract's quote its option book may be timed and still be the book
#: in force, in milliseconds: on 2026-12-24 the newest book before a trade was under 2 seconds
#: old 174,355 times, 2 to 10 seconds 656 times, and older 116,992 times, each of those a
#: contract whose book Schwab was no longer sending
BOOK_IN_FORCE_MS = 10_000.0


def book_in_force(top: StreamedTop, book: Book | None) -> Book | None:
    """Return a contract's option book when it stands beside its quote; None when it does not.

    Schwab sends the books of the contracts asked for and goes on sending every contract's
    quote, so a book held can be of minutes ago: it is in force while Schwab timed it
    (BOOK_TIME) no more than BOOK_IN_FORCE_MS before the quote (QUOTE_TIME_MILLIS), by Schwab's
    two times alone. A book or a quote with no time is compared with nothing: the book stands.
    """
    if book is None or book.BOOK_TIME is None or top.QUOTE_TIME_MILLIS is None:
        return book
    return book if top.QUOTE_TIME_MILLIS - book.BOOK_TIME <= BOOK_IN_FORCE_MS else None


def quoted_net(top: StreamedTop, book: Book | None) -> float | None:
    """Return the contracts quoted to buy less those quoted to sell at a contract's best prices.

    With the option book in force (`book`: book_in_force): every exchange's size at the best
    bid less every exchange's at the best ask, the TOTAL_VOLUME of the book's first level a
    side (a side with no level quotes 0). Schwab's one quote carries one exchange's size a
    side: measured on 2026-12-24, BID_SIZE equalled one exchange's own size in the book 83% of
    161,188 times and their sum 2.4%, the whole market was 5.7 times the quote's size (median),
    and the two nets pointed opposite ways for 17,541 of 119,250 quotes. With no book in force:
    that quote's BID_SIZE less its ASK_SIZE, each as LEVELONE_OPTIONS last sent it; None while
    either was not sent.
    """
    if book is not None:
        return math.fsum(level[1] for level in book.BIDS[:1]) - math.fsum(
            level[1] for level in book.ASKS[:1]
        )
    if top.BID_SIZE is None or top.ASK_SIZE is None:
        return None
    return top.BID_SIZE - top.ASK_SIZE


@dataclass(frozen=True)
class NewestTrade:
    """The trade Schwab timed newest among a strike's contracts (newest_trade).

    `putCall`: its contract's side as Schwab sent it; `LAST_SIZE`, `TRADE_TIME_MILLIS`: the
    trade's, Schwab's; `signed_size`: the size as the customer bought (+) or sold (-) it,
    read against
    the quote in force (customer_side), est.; None when the rules give no side or no quote
    was in force.
    """

    putCall: str | None
    LAST_SIZE: float
    TRADE_TIME_MILLIS: float
    signed_size: float | None


def _timed(p: KeptPrint) -> bool:
    """Return whether a print has both a trade time and a size, as Schwab sent them."""
    return p.TRADE_TIME_MILLIS is not None and p.LAST_SIZE is not None


def _signed(p: KeptPrint) -> float | None:
    """Return a print's size as the customer bought (+) or sold (-) it; None with no side."""
    quote = StreamedTop(p.BID_PRICE, p.ASK_PRICE, p.BID_SIZE, p.ASK_SIZE)
    side = customer_side(p.LAST_PRICE, p.LAST_SIZE, quote)
    return None if side is None or p.LAST_SIZE is None else side * p.LAST_SIZE


def _tape(prints: list[KeptPrint]) -> list[tuple[float, float | None, float | None]]:
    """Return each print with a size and a trade time: (size, customer's signed size, volume)."""
    return [
        (p.LAST_SIZE, _signed(p), p.TOTAL_VOLUME)
        for p in prints
        if p.TRADE_TIME_MILLIS is not None and p.LAST_SIZE is not None
    ]


def customer_net(prints: list[KeptPrint]) -> float | None:
    """Return the contracts the customers bought less those they sold over a contract's tape. est.

    Each print with a size and a trade time, read as the customer's side (customer_side): the
    prints the tape's cumulative delta sums (calc.l1_trade_observation.cum_delta_window), read
    for the other side of the trade. None when no print has a side: nothing read is no value.
    """
    sides = [signed for _size, signed, _volume in _tape(prints) if signed is not None]
    return sum(sides) if sides else None


def customer_unsigned(prints: list[KeptPrint]) -> float | None:
    """Return the share of the tape's traded size that customer_side gave no side; 0 to 1.

    None when no size traded on it.
    """
    tape = _tape(prints)
    total = sum(size for size, _signed, _volume in tape)
    if total <= 0:
        return None
    return sum(size for size, signed, _volume in tape if signed is None) / total


def tape_seen_share(prints: list[KeptPrint]) -> float | None:
    """Return the share of a tape's traded contracts that came as a trade of their own; 0 to 1.

    Schwab sends a contract's volume about once a second with its last trade alone, so a rise of
    TOTAL_VOLUME is often several trades and the tape holds one. From the tape's first print to
    its last: each print's size, at most the rise of TOTAL_VOLUME since the print before it
    (step_totals reads a step's last trade the same way), over the whole rise. None when the
    volume was not sent with a print or did not rise.
    """
    volumes = [(size, volume) for size, _signed, volume in _tape(prints) if volume is not None]
    if len(volumes) != len(_tape(prints)) or len(volumes) < 2:
        return None
    rise = volumes[-1][1] - volumes[0][1]
    if rise <= 0:
        return None
    return (
        sum(
            min(size, max(volume - before, 0.0))
            for (_s, before), (size, volume) in pairwise(volumes)
        )
        / rise
    )


def newest_trade(tapes: Iterable[tuple[OptionContract, list[KeptPrint]]]) -> NewestTrade | None:
    """Return the trade Schwab timed newest among the contracts' tapes; None when none traded."""
    trades = [
        NewestTrade(c.putCall, p.LAST_SIZE, p.TRADE_TIME_MILLIS, _signed(p))
        for c, prints in tapes
        # a tape is in receive order: its newest print with a size and a time, read from its end
        for p in [next((p for p in reversed(prints) if _timed(p)), None)]
        if p is not None and p.TRADE_TIME_MILLIS is not None and p.LAST_SIZE is not None
    ]
    return max(trades, key=lambda t: t.TRADE_TIME_MILLIS, default=None)


@dataclass(frozen=True)
class OptionFlow:
    """The day's option trades of a chain as the stock their hedge is, est. (option_flow).

    `hedge`: the stock the dealers on the other side of the day's trades would have traded, in
    dollars, positive bought; None when a contract that traded has no multiplier. `gross`: the
    sum of each contract's size of it, the scale `hedge` is read on. `sided` of `traded`: the
    contracts whose side a trade showed, of all the day's; `est_sided`: those of the rest whose
    side is estimated from the quote over their step (EST_BOUGHT, EST_SOLD).
    """

    hedge: float | None
    gross: float
    sided: float
    est_sided: float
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
    gross = sided = est_sided = traded = 0.0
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
        est_sided += look.window_totals[EST_BOUGHT] + look.window_totals[EST_SOLD]
        per_share = look.window_totals[FLOW]
        if per_share == 0:
            continue
        if c.multiplier is None or hedge is None:
            hedge = None
            continue
        gross += abs(c.multiplier * per_share)
        hedge += c.multiplier * per_share
    return OptionFlow(hedge, gross, sided, est_sided, traded)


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


def _bought_less_sold(looks: list[tuple[OptionContract, LookBack]], side: str) -> float:
    """Return the contracts bought less those sold in the window on one side of a strike."""
    return sum(
        look.window_totals[0] - look.window_totals[1] for c, look in looks if c.putCall == side
    )


#: the minutes of option trades a READ at a strike is said over (est., ours: a design
#: assumption, a strike's contracts trade too seldom for the stock's one minute)
RECENT_MINUTES = 5
#: one side's contracts over a window: those the customers bought, sold, and traded with no
#: side (TOTALS' first three)
type LegTotals = tuple[float, float, float]
#: of a side's contracts traded with no side, those estimated bought and those estimated
#: sold over their volume step (EST_BOUGHT, EST_SOLD), est.; what is left stays unknown
type LegEstimate = tuple[float, float]


def _leg(looks: list[LookBack]) -> tuple[LegTotals, LegEstimate] | None:
    """Return one side's LegTotals and LegEstimate over its look-backs; None when not known.

    Not known when a contract's volume at either end is not held, or Schwab lowered its
    TOTAL_VOLUME within the window (its steps then exceed its volume's change, and which
    trades were taken back is not known: strike_look_back).
    """
    for look in looks:
        start, now = look.volume_ends
        if start is None or now is None or sum(look.window_totals[:3]) != now - start:
            return None
    bought, sold, unknown, est_bought, est_sold = (
        sum(look.window_totals[k] for look in looks) for k in (0, 1, 2, EST_BOUGHT, EST_SOLD)
    )
    return (bought, sold, unknown), (est_bought, est_sold)


def _legs(
    contracts: Iterable[OptionContract], held: Mapping[str, LookBack]
) -> list[tuple[LegTotals, LegEstimate] | None]:
    """Return a strike's calls and its puts apart over the window of `held`, by SIDES (est.).

    None for a side with no contract at the strike, or with one not held over the whole
    window (a part is never said), or whose totals are not known (_leg).
    """
    listed = [(c.putCall, c.symbol) for c in contracts if c.symbol is not None]
    legs: list[tuple[LegTotals, LegEstimate] | None] = []
    for side in SIDES:
        symbols = [symbol for put_call, symbol in listed if put_call == side]
        looks = [held[symbol] for symbol in symbols if symbol in held]
        whole = bool(symbols) and len(looks) == len(symbols)
        legs.append(_leg(looks) if whole else None)
    return legs


def leg_totals(
    contracts: Iterable[OptionContract], held: Mapping[str, LookBack]
) -> tuple[LegTotals | None, ...]:
    """Return a strike's calls and its puts apart over the window of `held`, by SIDES (est.).

    Each side's contracts the customers bought, those they sold, and those that traded with
    no side (customer_side gave none), never one summed into another. None for a side with
    no contract at the strike, or with one not held over the whole window (a part is never
    said), or whose totals are not known (_legs).
    """
    return tuple(None if leg is None else leg[0] for leg in _legs(contracts, held))


def leg_estimates(
    contracts: Iterable[OptionContract], held: Mapping[str, LookBack]
) -> tuple[LegEstimate | None, ...]:
    """Return, by SIDES, a strike's contracts of no side as their volume steps estimate them.

    Of each side's contracts leg_totals counts with no side: those estimated bought and
    those estimated sold (step_totals: EST_BOUGHT, EST_SOLD), est.; what is left of them
    stays unknown. None for a side as leg_totals has it None.
    """
    return tuple(None if leg is None else leg[1] for leg in _legs(contracts, held))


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
        est_bought=sums[EST_BOUGHT],
        est_sold=sums[EST_SOLD],
        bought_sold_legs=(_bought_less_sold(looks, "CALL"), _bought_less_sold(looks, "PUT")),
    )
