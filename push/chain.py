"""The `chain` panel: one expiry of a ticker's full chain, as the chain screens show it.

Read from State: the published levels' priced chain and heatmap (state.level_store), each
contract's newest streamed values (app.options.order_flow.state) and the live price. Sent again on
each streamed quote of the ticker (server.FLOW_PANELS). The Chain ladder, Strike Detail and
Structures each ask it with their own expiry.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, TypedDict

import live_market_plane as lmp
from app.options.order_flow.state import rest_quotes, streamed_values
from calc.math_exposure_core import overlay_sources
from calc.terrain_engine import LadderRow, chain_ladder, front_expiry
from numeric_contract import (
    count_text,
    dollars_text,
    greek_text,
    iv_text,
    price_text,
    schwab_time_ms,
    strike_text,
)
from option_contract import ChainRow, OptionContract, Streamed, chain_row
from push.asked import PanelAsk
from push.spot import resolve_spot
from push.strike_rows import expiry_chosen
from push.verdict import LevelsVerdict, terrain_cache_get
from state import level_store, overlay_store
from state.level_store import GammaSurface, ProjectedCell, PublishedLevels, SurfaceColumn
from time_et import ET, et_date, expiration_text, option_close_product, sessions

# the program's one log (capture._start_log: the day's file and the window)
log = logging.getLogger("ed_server")

#: the chain panel's reason while no chain of the ticker is held and no chain error is recorded
NO_CHAIN_YET = "the daemon has not delivered this ticker's chain yet"
#: a chain answer's scope (its `chain_scope.kind`): every contract of one expiry, or no chain to
#: answer from; and each as the chain's badge says it (`chain_scope.kind_text`)
COMPLETE_SINGLE_EXPIRY, SCOPE_UNAVAILABLE = "complete_single_expiry", "unavailable"
SCOPE_TEXT = {COMPLETE_SINGLE_EXPIRY: "complete (ALL)", SCOPE_UNAVAILABLE: "unavailable"}
#: what every chain screen says with no row to draw and no reason for it (AGENTS.md rule 4)
NO_CHAIN_FOR_EXPIRY = "no chain for this expiry"


class ChainLeg(ChainRow):
    """A contract as the chain screens show it (_shown).

    Its fields under Schwab's names (option_contract.chain_row), and its open interest, volume,
    IV, bid, ask, delta and gamma as the screen shows them: None where Schwab sent no value.
    """

    openInterest_text: str | None
    TOTAL_VOLUME_text: str | None
    VOLATILITY_text: str | None
    BID_PRICE_text: str | None
    ASK_PRICE_text: str | None
    DELTA_text: str | None
    GAMMA_text: str | None


class Series(TypedDict):
    """A ladder row's contract-level fields, each once, as Structures shows them (_series).

    Each as Schwab sent it to every leg of the row, under Schwab's name; the last trading day as
    its date in ET. None where the legs differ or Schwab sent none.
    """

    multiplier: object
    settlementType: object
    exerciseType: object
    expirationType: object
    nonStandard: object
    pennyPilot: object
    last_trading_day_et: str | None


#: a Series field read from a leg under Schwab's own name
type SeriesField = Literal[
    "multiplier", "settlementType", "exerciseType", "expirationType", "nonStandard", "pennyPilot"
]


class ServedLadderRow(LadderRow[ChainLeg]):
    """A ladder row as the chain panel serves it (_served_ladder).

    The row, its strike as the screen shows it, its net GEX in this expiry (None with no surface
    value at the strike) with that as text, and its contract-level fields.
    """

    strikePrice_text: str
    net_gex: float | None
    net_gex_text: str | None
    series: Series


class ChainScope(TypedDict):
    """A chain answer's scope: its kind, and the kind as the chain's badge says it."""

    kind: str
    kind_text: str


class NoChainScope(ChainScope):
    """The scope of an answer with no chain: why there is none."""

    reason: str | None


class ChainPanel(LevelsVerdict):
    """The `chain` panel (chain): one expiry of the ticker's chain, with the levels' verdict.

    The expiry answered, what the chain screens say when Schwab lists two contracts at one strike
    and side (None when it lists each once), the ladder (its spot row at the live price), how
    many strikes it holds, and what the chain screens say with no row to draw (None with rows).
    The price itself is the price row's, which the page draws (one producer).
    """

    ticker: str
    expirationDate: str
    #: the expiry as Strike Detail labels it (time_et.expiration_text)
    expirationDate_text: str | None
    duplicates_said: str | None
    available: Literal[True]
    ladder: list[ServedLadderRow]
    n_strikes: int
    chain_scope: ChainScope
    none_said: str | None


class NoChain(LevelsVerdict):
    """The `chain` panel's answer with no chain to answer from: why, in its scope.

    The expiry asked for (None with none asked and none listed), a ladder of no rows (the page
    draws the ladder it is sent), and what the chain screens say for it, its reason in it.
    """

    ticker: str
    expirationDate: str | None
    ladder: list[ServedLadderRow]
    available: Literal[False]
    chain_scope: NoChainScope
    none_said: str


def _net_gex_column(surf: GammaSurface | None, expiration: str) -> dict[float, float | None] | None:
    """Return the heatmap's net GEX by strike in `expiration`; None without a surface.

    The surface's columns are the books' expirationDates, and the books group every contract of
    the priced chain the ladder reads (server.project_gamma_surface), so `expiration`, a
    contract's, has one: a column missing raises, and the panel fails in words.
    """
    if surf is None:
        return None
    columns: list[SurfaceColumn] = surf["expirations"]
    col = [e["expirationDate"] for e in columns].index(expiration)
    column: dict[float, float | None] = {}
    cell: ProjectedCell
    for cell in surf["cells"]:
        column[cell["strikePrice"]] = cell["gex"][col]
    return column


def _net_gex_at(column: dict[float, float | None] | None, strike: float) -> float | None:
    """Return the column's net GEX at `strike`; None without a column or a value there."""
    if column is None:
        return None
    return column.get(strike)


def _newest(
    t: str, held: PublishedLevels, contracts: list[OptionContract], now: float
) -> list[OptionContract]:
    """Return `contracts` (as `held`, the levels, priced them) with the newest values Schwab sent.

    By `now`: of a contract's streamed record and its newest /quotes answer, the one Schwab timed
    newest, chosen as the levels' pricing chooses it, among every contract the daemon holds
    (calc.math_exposure_core.overlay_sources): an answer older than the stream's values never
    stands in for them. A streamed record is shown only while the contract is live on
    LEVELONE_OPTIONS by the one live rule; every other contract keeps the values the levels
    priced: the last value stands. Only a contract whose source is not its pricing's is overlaid,
    once per change (state.overlay_store).
    """
    syms = [c.symbol for c in contracts if c.symbol]
    feed = lmp.feed_now(now)
    streamed = streamed_values(lmp.held_option_symbols(syms, now, feed))
    live = lmp.live_symbols(feed, t, streamed, "LEVELONE_OPTIONS", now)
    newest = overlay_sources(syms, streamed, streamed, rest_quotes(syms))
    sources = {s: f for s, f in newest.items() if s in live or not isinstance(f, Streamed)}
    return overlay_store.newest(t, contracts, sources, held.overlaid_from)


def _shown(contracts: list[OptionContract]) -> list[ChainLeg]:
    """Each contract as the chain screens show it: its counts, IV, prices and Greeks as text."""
    return [
        {
            **chain_row(c),
            "openInterest_text": count_text(c.openInterest),
            "TOTAL_VOLUME_text": count_text(c.TOTAL_VOLUME),
            "VOLATILITY_text": iv_text(c.VOLATILITY),
            "BID_PRICE_text": price_text(c.BID_PRICE),
            "ASK_PRICE_text": price_text(c.ASK_PRICE),
            "DELTA_text": greek_text(c.DELTA),
            "GAMMA_text": greek_text(c.GAMMA),
        }
        for c in contracts
    ]


def _trading_day_et(sent: object) -> str | None:
    """Return a lastTradingDay Schwab sent (epoch milliseconds) as its date in ET; None: none."""
    ms = schwab_time_ms(sent)
    return None if ms is None else et_date(ms / 1000.0).isoformat()


def _only[T](values: set[T]) -> T | None:
    """Return the one value of `values`; None where they differ."""
    return next(iter(values)) if len(values) == 1 else None


def _shared(legs: list[ChainLeg], name: SeriesField) -> object:
    """Return the value every one of `legs` was sent `name` with; None where they differ."""
    return _only({leg.get(name) for leg in legs})


def _series(row: LadderRow[ChainLeg], days: dict[object, str | None]) -> Series:
    """Return the contract-level fields of the row's call and put, each once, as Structures shows.

    The fields Schwab sends per contract, under Schwab's names: a listing's call and put at one
    strike share them. Each is the value every leg of the row was sent with (a row of one leg,
    that leg's); one the legs differ on, or that Schwab did not send, is None: no leg's value
    stands for another's. `days`: each lastTradingDay sent, as its ET date (_trading_day_et).
    """
    legs: list[ChainLeg] = [leg for leg in (row["call"], row["put"]) if leg is not None]
    return {
        "multiplier": _shared(legs, "multiplier"),
        "settlementType": _shared(legs, "settlementType"),
        "exerciseType": _shared(legs, "exerciseType"),
        "expirationType": _shared(legs, "expirationType"),
        "nonStandard": _shared(legs, "nonStandard"),
        "pennyPilot": _shared(legs, "pennyPilot"),
        "last_trading_day_et": _only({days[leg.get("lastTradingDay")] for leg in legs}),
    }


def _served_ladder(
    ladder: list[LadderRow[ChainLeg]], column: dict[float, float | None] | None
) -> list[ServedLadderRow]:
    """Each ladder row with its net GEX in this expiry and its contract-level fields (_series).

    The net GEX is the expiry's column of the surface, as the heatmap publishes it
    (_net_gex_column): Strike Detail shows it beside this expiry's contracts -- one value, one
    producer. Each lastTradingDay sent is read as its ET date once (an expiry's contracts are
    sent one).
    """
    legs: list[ChainLeg] = [
        leg for row in ladder for leg in (row["call"], row["put"]) if leg is not None
    ]
    days = {day: _trading_day_et(day) for day in {leg.get("lastTradingDay") for leg in legs}}
    served: list[ServedLadderRow] = []
    row: LadderRow[ChainLeg]
    for row in ladder:
        gex = _net_gex_at(column, row["strikePrice"])
        served.append(
            {
                **row,
                "strikePrice_text": strike_text(row["strikePrice"]),
                "net_gex": gex,
                "net_gex_text": dollars_text(gex),
                "series": _series(row, days),
            }
        )
    return served


#: what the chain screens say when Schwab lists two contracts at one strike and side: each is kept
DUPLICATES_SAID = "duplicate contracts retained"


def _duplicates_said(contracts: list[OptionContract]) -> str | None:
    """Say that Schwab lists two contracts at one (strike, side); None when each is listed once."""
    listed_once = len({(c.strikePrice, c.putCall) for c in contracts}) == len(contracts)
    return None if listed_once else DUPLICATES_SAID


@dataclass(frozen=True)
class ExpiryAsked:
    """One expiry of a ticker's chain as a panel's `params` ask for it (expiry_asked).

    The levels these come from (None before the first) and their verdict; the expirationDate (the
    asked one, else the chain's front one; None with neither); its contracts with the newest
    values Schwab sent (_newest), or why there are none (`reason`, the contracts then empty).
    """

    published_levels: PublishedLevels | None
    levels_verdict: LevelsVerdict
    expirationDate: str | None
    asked_contracts: list[OptionContract]
    reason: str | None


def expiry_asked(t: str, now: float, params: PanelAsk) -> ExpiryAsked:
    """Return the expiry `params` ask for of ticker `t`'s chain at `now`, with its contracts.

    `params["expirationDate"]`: the selected expirationDate, or None for the front one at `now`
    (calc.terrain_engine.front_expiry). Each contract as the levels priced it, with the newest
    values Schwab sent since: the screen shows Schwab's value when it arrives, not at the next
    pricing.
    """
    chosen = expiry_chosen(params)
    # the expirationDate the page chose, or None for the front one (and where it names none)
    requested = None if isinstance(chosen, str) else chosen.expirationDate
    # the chain's state is its levels' (terrain_staleness), the one verdict the screen shows
    held, verdict = terrain_cache_get(t, now)
    # levels that could not be priced list no expiry, and so no front: the panel says why
    front = (
        None
        if held is None or not held.snap.expiries
        else front_expiry(
            held.sent_chain,
            datetime.fromtimestamp(now, ET),
            sessions=sessions(),
            product=option_close_product(t),
        )
    )
    resolved = requested or front

    def why(reason: str) -> ExpiryAsked:
        return ExpiryAsked(held, verdict, resolved, [], reason)

    if isinstance(chosen, str):
        return why(chosen)
    if held is None:
        return why(level_store.chain_failure(t) or NO_CHAIN_YET)
    if not held.priced_chain:
        return why(held.snap.error or level_store.chain_failure(t) or NO_CHAIN_YET)
    if resolved is None and held.snap.error:  # levels that could not be priced list no expiry
        return why(held.snap.error)
    if resolved is None:
        return why("no listed expiry for this ticker")
    priced = held.priced_by_expiry.get(resolved)
    if not priced:
        return why(f"the chain lists no contracts for {expiration_text(resolved)}")
    return ExpiryAsked(held, verdict, resolved, _newest(t, held, priced, now), None)


def chain(ticker: str, now: float, params: PanelAsk) -> ChainPanel | NoChain:
    """Return one expiry of the ticker's full chain at `now`, from the chain the daemon delivered.

    The `chain` panel: the Chain ladder, Strike Detail and Structures, each its own reader with
    its own `expiry` (the selected expiry, or None for the front one, expiry_asked). Every
    contract Schwab listed, as the chain screens show it (option_contract.chain_row:
    a value Schwab did not send is null), once: in its `ladder` row -- from the chain the daemon
    delivered
    (strike_range=ALL), with each live streamed contract's streamed fields as its values (the
    stream owns them), by the levels' own rule on the same inputs (the chain's listed contracts,
    its fetch time). Every watchlist ticker's chain is kept. Answers `available: false` with a
    reason when no chain is held. `ticker` is the levels' own key.
    """
    t = ticker
    asked = expiry_asked(t, now, params)
    held, verdict, resolved = asked.published_levels, asked.levels_verdict, asked.expirationDate
    if asked.reason is not None or held is None or resolved is None:
        return {
            "ticker": t,
            "expirationDate": resolved,
            "ladder": [],
            "available": False,
            **verdict,
            "chain_scope": {
                "kind": SCOPE_UNAVAILABLE,
                "reason": asked.reason,
                "kind_text": SCOPE_TEXT[SCOPE_UNAVAILABLE],
            },
            "none_said": (
                NO_CHAIN_FOR_EXPIRY
                if asked.reason is None
                else f"chain unavailable — {asked.reason}"
            ),
        }
    response_contracts = asked.asked_contracts
    shown = _shown(response_contracts)
    live_spot = resolve_spot(t, now=now)[0]  # the one spot: the ladder's spot row is at it
    ladder, not_on_ladder = chain_ladder(response_contracts, live_spot, shown)
    if not_on_ladder:
        log.warning(
            "%s %s: %d contract(s) Schwab sent have no strike or no CALL/PUT side and are not "
            "on the chain ladder",
            t,
            resolved,
            not_on_ladder,
        )
    served = _served_ladder(ladder, _net_gex_column(held.gamma_surface, resolved))
    return {
        "ticker": t,
        "expirationDate": resolved,
        "expirationDate_text": expiration_text(resolved),
        "duplicates_said": _duplicates_said(response_contracts),
        **verdict,
        "available": True,
        "ladder": served,
        "n_strikes": sum(r["first"] for r in ladder),  # chain_ladder: one first row per strike
        "chain_scope": {
            "kind": COMPLETE_SINGLE_EXPIRY,
            "kind_text": SCOPE_TEXT[COMPLETE_SINGLE_EXPIRY],
        },
        "none_said": None if served else NO_CHAIN_FOR_EXPIRY,
    }
