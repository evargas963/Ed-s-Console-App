"""The `expiries` panel: each listed expiry with its dropdown texts, or why there are none."""

from __future__ import annotations

from typing import TypedDict

from numeric_contract import dte_text
from push.verdict import terrain_cache_get
from time_et import expiration_text


class Expiries(TypedDict):
    """The expiries panel: each listed expiry with its dropdown texts, or why there are none."""

    expiries: list[str] | None
    daysToExpiration: dict[str, float | None] | None
    expiries_text: dict[str, str] | None
    daysToExpiration_text: dict[str, str | None] | None
    reason: str | None


def expiries(ticker: str, now: float) -> Expiries:
    """Return the ticker's listed expiries at `now`, each with its dropdown texts.

    `ticker` is the levels' own key ($SPX). Each expiry is Schwab's expirationDate as sent, its
    text its date as every screen names it (time_et.expiration_text, MM/DD/YYYY), and its
    `daysToExpiration_text` Schwab's daysToExpiration as sent (18DTE), None when it sent none.
    Before the ticker's first chain is priced the list is unknown (None), with the levels' own
    reason; a chain listing none is an empty list with its reason. The page's socket sends it
    (live_ui, server.PAGE_PANELS) when the page subscribes on the ticker and on each new chain.
    """
    levels, verdict = terrain_cache_get(ticker, now)
    exps = dte = exp_texts = dte_texts = None
    reason = verdict["levels_stale_reason"]
    if levels is not None:
        exps, dte = levels.snap.expiries, levels.snap.daysToExpiration
        exp_texts = {e: expiration_text(e) for e in exps}
        dte_texts = {e: dte_text(dte[e]) for e in exps}
        reason = None if exps else "no expiry listed in the published chain"
    return {
        "expiries": exps,
        "daysToExpiration": dte,
        "expiries_text": exp_texts,
        "daysToExpiration_text": dte_texts,
        "reason": reason,
    }
