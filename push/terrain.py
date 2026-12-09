"""The `terrain` panel: a ticker's published levels at the live price, with its ATRs.

Read from State: the published levels (state.level_store), the live price, and the daily, weekly
and monthly candles the bar writer holds (state.bar_store, push.bars.daily_candles). The price
itself, its time and whether it is live are the price row's, which the page draws (one producer):
the panel carries none of them.
"""

from __future__ import annotations

from datetime import datetime
from typing import TypedDict

from calc.terrain_atr import Atr, compute_atrs
from calc.terrain_engine import (
    OPTION_LEVELS,
    RelationFields,
    TerrainFields,
    TotalGammaMove,
    compute_terrain,
    price_relations,
)
from calc.terrain_read import REGIME_TEXT
from calibration.complete_chain_capture import BASIS_TEXT
from instrument_identity import ticker_storage_key
from numeric_contract import count_text, price_text
from push.answers import NotAvailable, not_available
from push.asked import PanelAsk
from push.bars import daily_candles
from push.spot import resolve_spot
from push.strike_rows import expiry_unreadable
from push.verdict import LevelsVerdict, terrain_cache_get
from state import bar_store, level_store
from state.level_store import ServedLevels
from time_et import ET, ct_label, expiration_text, sessions


class AtrFields(TypedDict):
    """The ticker's daily, weekly and monthly ATR, each with its text; None with too few candles."""

    atr_daily: float | None
    atr_weekly: float | None
    atr_monthly: float | None
    atr_daily_text: str | None
    atr_weekly_text: str | None
    atr_monthly_text: str | None


class TotalGammaMoveText(TypedDict):
    """The newest move of the largest total gamma strike, as the screen announces it.

    `id` tells one move from the next; `said` is the announcement, whole: the ticker, the level
    and each column's move, and the time of the levels that moved it.
    """

    id: str
    said: str


class BesideTheLevels(LevelsVerdict, RelationFields, AtrFields):
    """What the terrain panel carries beside the levels' own fields, published or not.

    The levels' verdict, the live price's relations to them, the ATRs, the regime as the screen
    says it (terrain_read), the newest move of the largest total gamma strike (None: none since
    the program started), the put/call open interest and volume ratios of the expiry the reader
    asked (its `expirationDate`, with its text; every expiry's with None;
    TerrainSnapshot.put_call_texts), and what the screen says of each by-expiry series with no
    expiry in it (None while it has one; AGENTS.md rule 4).
    """

    regime_text: str
    total_gamma_change: TotalGammaMoveText | None
    expirationDate: str | None
    expirationDate_text: str | None
    pcr_text: str | None
    pcr_volume_text: str | None
    pcr_none_said: str | None
    atm_iv_none_said: str | None
    #: the chain the levels were computed from, as the Desk's footer says it: its basis in words,
    #: the strikes and the contracts used (chain_said); None before a ticker's first levels
    chain_said: str | None


#: what the screen says of a by-expiry series with no expiry in it
NO_PCR = "no expiry carries open interest"
NO_ATM_IV = "no expiry has both ATM legs priced"


def total_gamma_text(tk: str, move: TotalGammaMove | None) -> TotalGammaMoveText | None:
    """Return a move of `tk`'s largest total gamma strike as the screen announces it; None for none.

    The ticker, the level by its name in the one list (OPTION_LEVELS), each column's strike as it
    was and as it is, and the levels' time: "SPY · Gamma Total · 0DTE 700.00 → 705.00 · 09:39:18
    CT".
    """
    if move is None:
        return None
    moved = " · ".join(
        f"{c.book} {price_text(c.absolute_gamma_strike_before)} → "
        f"{price_text(c.absolute_gamma_strike_after)}"
        for c in move.changes
    )
    text = f"{dict(OPTION_LEVELS)['absolute_gamma_strike']} · {moved}"
    at = move.levels_ts_utc
    return {"id": f"{at!r} {text}", "said": f"{tk} · {text} · {ct_label(at)}"}


class TerrainPanel(ServedLevels, BesideTheLevels):
    """The `terrain` panel: a ticker's published levels at the live price (terrain)."""


class TerrainNotReady(TerrainFields, BesideTheLevels):
    """The `terrain` panel before a ticker's first levels: each level unknown, and why (`error`)."""


def atr(ticker: str, now: datetime) -> Atr:
    """Return the ticker's daily, weekly and monthly ATR at `now`, each from Schwab's candles.

    The daily from push.bars.daily_candles, the daily chart's own; the weekly and monthly from
    Schwab's own weekly and monthly /pricehistory series as the bar writer holds them
    (state.bar_store). Too few reads as None.
    """
    tk = ticker_storage_key(ticker)
    return compute_atrs(
        daily_candles(tk, now), bar_store.series(tk, "1w"), bar_store.series(tk, "1mo")
    )


def _atr_fields(tk: str, now: datetime) -> AtrFields:
    """atr_daily / atr_weekly / atr_monthly at `now`, each with its text.

    A horizon that cannot be computed is None.
    """
    a = atr(tk, now)
    return {
        "atr_daily": a.atr_daily,
        "atr_weekly": a.atr_weekly,
        "atr_monthly": a.atr_monthly,
        "atr_daily_text": price_text(a.atr_daily),
        "atr_weekly_text": price_text(a.atr_weekly),
        "atr_monthly_text": price_text(a.atr_monthly),
    }


def chain_said(served: ServedLevels) -> str:
    """Return the chain published levels were computed from, as the screen says it.

    Its basis in words (BASIS_TEXT), then the strikes and contracts used:
    "every listed expiry, every strike · 491 strikes · 12,996 contracts".
    """
    return (
        f"{BASIS_TEXT[served['chain_basis']]} · {count_text(served['strikes_used'])} strikes"
        f" · {served['contracts_used_text']} contracts"
    )


def terrain_asked(
    tk: str, now: float, params: PanelAsk
) -> TerrainPanel | TerrainNotReady | NotAvailable:
    """Return the `terrain` panel a reader asks: `params` its `expirationDate` (expiry_unreadable).

    The expiry whose put/call ratios it shows, or None for every expiry's. The page's socket
    sends it to Key Levels, the Gamma chart, the Trade Desk's Right Now and its map (live_ui,
    PAGE_PANELS), at once and each time the levels change (server._levels_changed).
    """
    unreadable = expiry_unreadable(params)
    if unreadable is not None:
        return not_available(tk, unreadable)
    return terrain(tk, now, params.get("expirationDate"))


def terrain(tk: str, now: float, expiry: str | None = None) -> TerrainPanel | TerrainNotReady:
    """Return `tk`'s published levels at `now`, at the live price (the `terrain` panel's body).

    `tk` is the levels' own key ($SPX); the put/call ratios are `expiry`'s, or every expiry's
    with None (TerrainSnapshot.put_call_texts).
    """
    at = datetime.fromtimestamp(now, ET)
    cached, staleness = terrain_cache_get(tk, now)
    spot = resolve_spot(tk, now=now)[0]  # the live price every relation is at
    if cached is not None:
        served = cached.served()
        pcr, pcr_volume = cached.snap.put_call_texts(expiry)
        # the levels as the producer published them, and every relation of the live price to them
        # (price_relations); the price itself, its time and whether it is live are the price
        # row's, which the page draws beside them. Internal fields (the kept chain, the heatmap
        # grid, per-strike rows) are their own panels
        return {
            **served,
            **staleness,
            **price_relations(served, spot).to_dict(),
            **_atr_fields(tk, at),  # live: today's candle from the bars held now
            "regime_text": REGIME_TEXT[cached.snap.regime],
            "total_gamma_change": total_gamma_text(tk, cached.total_gamma.move),
            "expirationDate": expiry,
            "expirationDate_text": None if expiry is None else expiration_text(expiry),
            "pcr_text": pcr,
            "pcr_volume_text": pcr_volume,
            "pcr_none_said": None if served["pcr_by_expiry"] else NO_PCR,
            "atm_iv_none_said": None if served["atm_iv_pct_by_expiry"] else NO_ATM_IV,
            "chain_said": chain_said(served),
        }
    _why = level_store.chain_failure(tk)
    none_yet = compute_terrain(tk, None, spot, now=at, sessions=sessions())
    empty = none_yet.to_dict()
    pcr, pcr_volume = none_yet.put_call_texts(expiry)
    return {
        **empty,
        **price_relations(empty, spot).to_dict(),
        **_atr_fields(tk, at),  # from the candles and bars, which do not wait for a chain
        "regime_text": REGIME_TEXT[empty["regime"]],
        "total_gamma_change": None,
        "expirationDate": expiry,
        "expirationDate_text": None if expiry is None else expiration_text(expiry),
        "pcr_text": pcr,
        "pcr_volume_text": pcr_volume,
        "pcr_none_said": None if empty["pcr_by_expiry"] else NO_PCR,
        "atm_iv_none_said": None if empty["atm_iv_pct_by_expiry"] else NO_ATM_IV,
        "chain_said": None,
        # not ready, with the producer's reason when it has one, and the levels' verdict
        "error": (
            "terrain_not_ready: no chain from the daemon yet for this ticker"
            + (f" (last chain error: {_why})" if _why else "")
        ),
        **staleness,
    }
