"""Every ticker's levels as last published, with what they were priced from.

The pricing thread is the one writer (server._publish_levels, server.restamp_open_surfaces);
every live reader reads them here, never a database (docs/DATA_FLOW.md §2 D6).
"""

from __future__ import annotations

import threading
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cached_property
from typing import TypedDict

from calc.math_exposure_core import OverlaySource
from calc.terrain_engine import LeftOut, TerrainFields, TerrainSnapshot, TotalGammaRecord
from instrument_identity import ticker_storage_key
from option_contract import OptionContract


class SurfaceColumn(TypedDict):
    """One expiration column of the heatmap grid: its expiry and Schwab's daysToExpiration."""

    expiry: str
    daysToExpiration: int | None


class CallPutTotal(TypedDict):
    """A cell's call and put values of one measure, and their total."""

    call: float
    put: float
    total: float


class CellContracts(TypedDict):
    """The contracts behind one cell: every call's and every put's symbol, none where none listed.

    Two contracts can share a side, as $SPX's AM-settled monthly and SPXW's PM contract do on a
    third Friday.
    """

    call: list[str]
    put: list[str]


class StreamLeg(TypedDict):
    """One side of a cell on the stream: its contracts, their state and the oldest one's time.

    The state over its contracts (server._stream_state_of); when Schwab last sent the oldest of
    them, None when none is known.
    """

    symbols: list[str]
    state: str
    at: float | None


class StreamLegs(TypedDict, total=False):
    """A cell's legs on the stream: the call's and the put's, each only where it is listed."""

    call: StreamLeg
    put: StreamLeg


class CellStream(StreamLegs):
    """A cell's stream state: its legs', the cell's own from them, and its tooltip (None: live)."""

    state: str
    tooltip: str | None


class ProjectedCell(TypedDict):
    """One strike's row of the heatmap grid: each measure's value in every expiration column.

    A value not known is None; `contracts` names each column's call and put; `strikePrice` is
    Schwab's, under its name.
    """

    strikePrice: float
    gex: list[float | None]
    dex: list[float | None]
    vanna: list[float | None]
    oi: list[CallPutTotal | None]
    strike_volume: list[CallPutTotal | None]
    contracts: list[CellContracts]


class GridCell(ProjectedCell):
    """A row of the grid with each column's stream state: None where the expiry lists none."""

    stream: list[CellStream | None]


class ProjectedSurface(TypedDict):
    """The strike x expiry grid as server.project_gamma_surface shapes it from the priced books.

    `no_expiry`: the chain's contracts sent with a missing or malformed expiry, which no column
    holds: counted, never given one. `gex_left_out`, `dex_left_out`: the contracts the cells' GEX
    and DEX sums leave out (calc.terrain_engine.gex_left_out, dex_left_out).
    """

    expirations: list[SurfaceColumn]
    strikes: list[float]
    cells: list[ProjectedCell]
    no_expiry: int
    gex_left_out: LeftOut
    dex_left_out: LeftOut


class SurfaceState(TypedDict):
    """What the grid carries beside its cells: its count left out, stream state and revision.

    `no_expiry`: ProjectedSurface's; `stream_by_expiry`: each column's state from its cells';
    `surface_seq`: the grid's revision, new with every publication and restamp.
    """

    no_expiry: int
    stream_by_expiry: dict[str, str]
    surface_seq: int


class GammaSurface(SurfaceState):
    """The heatmap grid the levels hold: the projection, stamped with its cells' stream state.

    With the projection's counts of what the cells' GEX and DEX sums leave out, which the
    heatmap says in words (push.surface), never serving the counts.
    """

    expirations: list[SurfaceColumn]
    strikes: list[float]
    cells: list[GridCell]
    gex_left_out: LeftOut
    dex_left_out: LeftOut


class ServedLevels(TerrainFields):
    """A ticker's published levels as the terrain panel sends them (PublishedLevels.served).

    The snapshot's fields with the chain's time as `computed_ts_utc` and the newest option
    value's as `levels_ts_utc` (None: a chain of no contract, so no time of Schwab's). Not the
    price they were computed at, its source or its time: the price on every screen is the price
    row's alone (one producer).
    """

    levels_ts_utc: float | None
    chain_basis: str


def _by_expiry(contracts: list[OptionContract]) -> dict[str | None, list[OptionContract]]:
    """Return `contracts` by expiry, each in their order: one walk of them for a publication."""
    out: dict[str | None, list[OptionContract]] = defaultdict(list)
    for c in contracts:
        out[c.expiry].append(c)
    return dict(out)


@dataclass(frozen=True)
class PublishedLevels:
    """A ticker's levels as server._publish_levels published them, with their inputs."""

    snap: TerrainSnapshot
    #: when the chain was fetched: a reprice on a kept chain does not make the chain newer
    computed_ts_utc: float
    #: the newest Schwab time on an option value in them: the chain's, or a value pushed since;
    #: None for a chain of no contract, which holds no value and so no time of Schwab's
    levels_ts_utc: float | None
    #: Schwab's label of the chain's completeness (CAPTURE_BASIS, or a capture's own)
    chain_basis: str
    #: the price the levels were computed at, its source and its time
    spot_source: str
    spot_as_of_ts_utc: float | None
    #: the price as resolved for this publication: (price, source, time)
    priced_at: tuple[float | None, str, float | None]
    #: the heatmap grid (server.project_gamma_surface); None without a price or a book
    gamma_surface: GammaSurface | None
    #: every contract the heatmap's cells name, read once as it is published: the beat's restamp
    #: (server.restamp_open_surfaces) reads it every second for every ticker
    surface_symbols: frozenset[str]
    #: the chain as Schwab sent it, and as priced with the values pushed since
    chain: list[OptionContract]
    priced_chain: list[OptionContract]
    #: what each priced contract took its newest values from (calc.math_exposure_core
    #: .overlay_sources): a reprice keeps a contract whose source is still that record as priced,
    #: and the chain screens overlay only a contract whose source is newer
    overlaid_from: Mapping[str, OverlaySource]
    #: the contracts Schwab listed in the newest chain, each record by its symbol
    contracts: Mapping[str, OptionContract]
    #: the prior market day's levels, read from the stored captures, recomputed only when
    #: `captures_key` changes
    prior_day: TerrainSnapshot | None
    captures_key: tuple[float | None, str]
    #: the largest total gamma strike last known in each column, and the newest publication that
    #: moved it since the program started (calc.terrain_engine.total_gamma_record); the terrain
    #: panel announces the move (push.terrain)
    total_gamma: TotalGammaRecord = TotalGammaRecord()

    @cached_property
    def chain_by_expiry(self) -> dict[str | None, list[OptionContract]]:
        """Return the chain's contracts as sent by expiry (_by_expiry), grouped at the first ask."""
        return _by_expiry(self.chain)

    @cached_property
    def priced_by_expiry(self) -> dict[str | None, list[OptionContract]]:
        """Return the priced chain's contracts by expiry (_by_expiry), grouped at the first ask.

        The chain screens and the matrix ask for one expiry's contracts on every build.
        """
        return _by_expiry(self.priced_chain)

    def served(self) -> ServedLevels:
        """Return the levels as the terrain panel sends them, before the live price's relations."""
        return {
            **self.snap.to_dict(),
            "computed_ts_utc": self.computed_ts_utc,
            "levels_ts_utc": self.levels_ts_utc,
            "chain_basis": self.chain_basis,
        }


#: ticker (its storage key) -> its levels as last published
_levels: dict[str, PublishedLevels] = {}
#: ticker (its storage key) -> why its newest chain is not priced: the daemon's chain fetch failed
#: with Schwab's answer, or pricing it failed. Cleared by the next chain priced.
_failures: dict[str, str] = {}
_lock = threading.Lock()


def chain_failed(tk: str, why: str) -> None:
    """Hold why ticker `tk`'s (its storage key) newest chain is not priced."""
    with _lock:
        _failures[tk] = why


def chain_priced(tk: str) -> None:
    """Clear ticker `tk`'s chain failure: its newest chain is priced."""
    with _lock:
        _failures.pop(tk, None)


def chain_failure(ticker: str) -> str | None:
    """Return why the ticker's newest chain is not priced, or None while none failed."""
    with _lock:
        return _failures.get(ticker_storage_key(ticker))


def published_levels(ticker: str) -> PublishedLevels | None:
    """Return the ticker's levels as last published, or None before the first."""
    with _lock:
        return _levels.get(ticker_storage_key(ticker))


def publish(tk: str, levels: PublishedLevels) -> None:
    """Hold `levels` as ticker `tk`'s (its storage key), in place of any it held."""
    with _lock:
        _levels[tk] = levels


def every_published() -> list[tuple[str, PublishedLevels]]:
    """Return each ticker's levels as last published, in the order first published."""
    with _lock:
        return list(_levels.items())


def listing_ticker(sym: str) -> str | None:
    """Return the ticker whose chain Schwab listed option contract `sym` in, or None.

    The same rule for every instrument, whatever the contract's root (SPXW and SPX are both
    $SPX's).
    """
    with _lock:
        return next((tk for tk, levels in _levels.items() if sym in levels.contracts), None)
