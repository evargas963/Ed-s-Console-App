"""The read's model (est.): the price simulated forward from the smile the options price.

Three steps, each from a published method (docs/SOURCES.md):

1. The market's own picture. Schwab's VOLATILITY at every strike of the expiry is the implied
   smile; the volatility the price would have AT each level (the local volatility) follows from
   it at a short maturity: 1 / local(k) = d/dk (k / implied(k)), k = ln(strike / price)
   (local-volatility-short-maturity). In and out of the money strikes all count.
2. Bayes. The priced variance is the prior; each minute the stock has traded today is one
   observation of how the realized variance compares with it; the posterior is their
   precision-weighted mean (conjugate-normal-variance), once over the whole session (the level
   of the day) and once with older minutes discounted (the level now, variance-discounting).
3. Monte Carlo. Paths of the log price step from the price now to the horizon, each step's size
   the local volatility at the level the path is at, times what the dealers' gamma does there,
   times the Bayes level; the high and the low between two steps are drawn from the Brownian
   bridge, so a touch between steps is not missed (brownian-bridge-barrier). The odds of a
   touch, of a close above, and of which level comes first are counts over the same paths.

Pure: the random draws are made once, with a fixed seed, and every run reads the same ones
(common random numbers, monte-carlo-common-random-numbers), so a number moves only when an
input moves.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray

#: the version of this model, kept with every call it makes (calc.matrix_report.CallSheet):
#: the date its math last changed, so the record's grades stay with the model that made the
#: calls. The plain odds are this same run on the smile alone, of the same version
MODEL_VERSION = "2026-12-28.3"
#: the pairs of paths: each path and its mirror image (antithetic), 4,000 paths in all, a
#: standard error of at most 0.8 points on odds of 50% (monte-carlo-standard-error)
PAIRS = 2000
#: the steps from now to the horizon: the bridge covers what happens between two
STEPS = 96
#: what the priced variance counts for against the session's minutes, in minutes (est., ours):
#: one regular session, so by midday the day's own minutes weigh a third
PRIOR_MINUTES = 390.0
#: the discount of the level now (est., ours): each minute older counts 0.97 as much, an
#: effective sample of 1 / (1 - 0.97), the newest 33 minutes (variance-discounting)
DISCOUNT = 0.97

_RNG = np.random.default_rng(20261225)
_HALF = _RNG.standard_normal((STEPS, PAIRS))
_DRAWS: NDArray[np.float64] = np.concatenate([_HALF, -_HALF], axis=1)
_ONE = np.log(_RNG.uniform(size=(STEPS, PAIRS)))
_OTHER = np.log(_RNG.uniform(size=(STEPS, PAIRS)))
# a mirror path's high is drawn as its path's low is, so the two are mirror images throughout
_LOG_UP: NDArray[np.float64] = np.concatenate([_ONE, _OTHER], axis=1)
_LOG_DOWN: NDArray[np.float64] = np.concatenate([_OTHER, _ONE], axis=1)


def local_volatility(
    strikes: Sequence[float], implied: Sequence[float], spot: float
) -> tuple[list[float], list[float]]:
    """Return (the strikes that have one, the local volatility at each), from the implied smile.

    `implied`: each strike's implied volatility, any one unit; the local volatility is in the
    same. By the short-maturity result local(k) = 1 / (d/dk (k / implied(k))), k = ln(strike /
    spot): the implied volatility is the harmonic mean of the local between the price and the
    strike. A strike where that slope is not positive has no local volatility (its quote
    breaks the result) and is left out. Fewer than two strikes give none.
    """
    if len(strikes) < 2:
        return [], []
    k = np.log(np.asarray(strikes, dtype=np.float64) / spot)
    slope = np.gradient(k / np.asarray(implied, dtype=np.float64), k)
    kept = slope > 0
    return (
        [s for s, ok in zip(strikes, kept, strict=True) if ok],
        [float(v) for v in 1.0 / slope[kept]],
    )


def variance_ratios(
    prices: Sequence[float], strikes: Sequence[float], sigmas: Sequence[float], minutes: float
) -> list[float]:
    """Return each minute's squared log return over the variance the model has for that minute.

    `prices`: the price at each minute's end, before them the first minute's start; `strikes`,
    ascending, and `sigmas`: at each strike the standard deviation the model's log price has
    over `minutes` minutes were the price there (simulate's `sigmas`); a minute's variance is
    that of the price it began at, read on the line between two strikes and beyond the last as
    at the last, over `minutes`. A minute the model gives no variance (a strike where the
    dealers meet the whole move) is no observation. Fewer than two prices give none.
    """
    if len(prices) < 2:
        return []
    held = np.asarray(prices, dtype=np.float64)
    variance = np.interp(held[:-1], strikes, sigmas) ** 2 / minutes
    moved = np.diff(np.log(held)) ** 2
    return [float(r) for r in moved[variance > 0] / variance[variance > 0]]


def heat(squared: Sequence[float]) -> tuple[float, float]:
    """Return how the realized variance stands against the priced: (now, over the day so far).

    `squared`: each of the session's minutes, oldest first, its squared return over the
    variance the model has for that minute (variance_ratios). Each is one observation of a
    return whose mean is known, zero: with a scaled inverse chi-squared prior of
    PRIOR_MINUTES degrees of freedom at 1 (the model's variance is right), the posterior scale
    is (PRIOR_MINUTES + their sum) / (PRIOR_MINUTES + their count). Now: the same with every
    minute's count and sum discounted by DISCOUNT a minute, begun at the prior's own limit
    1 / (1 - DISCOUNT). With no minute both are 1: the prior.
    """
    count = total = 1.0 / (1.0 - DISCOUNT)
    for ratio in squared:
        count = DISCOUNT * count + 1.0
        total = DISCOUNT * total + ratio
    day = (PRIOR_MINUTES + sum(squared)) / (PRIOR_MINUTES + len(squared))
    return total / count, day


@dataclass(frozen=True)
class Paths:
    """Simulated paths of the log price from 0 (the price now) to the horizon.

    `path_highs`, `path_lows`: each path's highest and lowest log price by the end of each step, the
    bridge's between-step extremes included; `path_ends`: where each is at the horizon;
    `near_steps`: the steps of the near window, and `near_ends`: where each path is at that
    window's end; both None with none.
    """

    path_highs: NDArray[np.float64]
    path_lows: NDArray[np.float64]
    path_ends: NDArray[np.float64]
    near_steps: int | None
    near_ends: NDArray[np.float64] | None

    def touched(self, level: float, by: int = STEPS) -> NDArray[np.bool_]:
        """Return, of each path, whether the log price touches `level` within `by` steps."""
        return self.path_highs[by - 1] >= level if level >= 0 else self.path_lows[by - 1] <= level

    def touch(self, level: float, by: int = STEPS) -> float:
        """Return the odds, in percent, that the log price touches `level` within `by` steps."""
        reached = self.touched(level, by)
        return 100.0 * int(np.count_nonzero(reached)) / reached.size

    def above(self) -> float:
        """Return the odds, in percent, that the price at the horizon is above the price now."""
        return 100.0 * float(np.mean(self.path_ends > 0))

    def above_near(self) -> float | None:
        """Return the odds, in percent, of a price above the price now at the near window's end.

        The same paths, counted where they are at that window's last step; None with no near
        window.
        """
        return None if self.near_ends is None else 100.0 * float(np.mean(self.near_ends > 0))

    def first(self, up: float, down: float) -> float | None:
        """Return the odds, in percent, that `up` is touched before `down`.

        Of the paths that touch either by the horizon; None when none does. Both in one step
        count half each.
        """
        above, below = self.path_highs >= up, self.path_lows <= -down
        # the step each is first touched at; STEPS when never
        rose = np.where(above.any(axis=0), above.argmax(axis=0), STEPS)
        fell = np.where(below.any(axis=0), below.argmax(axis=0), STEPS)
        either = int(np.count_nonzero((rose < STEPS) | (fell < STEPS)))
        if not either:
            return None
        won = np.count_nonzero(rose < fell) + 0.5 * np.count_nonzero(
            (rose == fell) & (rose < STEPS)
        )
        return 100.0 * float(won) / either


def variance_trust(minutes: int) -> tuple[float, float]:
    """Return what today's minutes weigh in the variance's level: (now, over the day so far).

    `minutes`: the session's minutes heat read. Over the day they weigh their count against
    the prior's PRIOR_MINUTES: minutes / (PRIOR_MINUTES + minutes). Now, each minute older
    counting DISCOUNT as much from the prior's own limit, the prior is left DISCOUNT to the
    power of the minutes and today's weigh the rest. With no minute both are 0: the prior.
    """
    return 1.0 - DISCOUNT**minutes, minutes / (PRIOR_MINUTES + minutes)


def paired_error(model: NDArray[np.bool_], without: NDArray[np.bool_]) -> float:
    """Return the standard error, in points, of two runs' difference in an odds.

    `model`, `without`: of each path of two runs on the same draws, whether the event
    happened. The runs share their draws, so the error is of each path's own difference,
    never of two odds apart (monte-carlo-common-random-numbers); a path and its mirror
    image are one draw, so the differences are averaged by pair first, and the error is the
    pairs' standard deviation over the root of PAIRS.
    """
    moved = model.astype(np.float64) - without.astype(np.float64)
    by_pair = 0.5 * (moved[:PAIRS] + moved[PAIRS:])
    return 100.0 * float(np.std(by_pair, ddof=1)) / math.sqrt(PAIRS)


def simulate(
    levels: Sequence[float],
    sigmas: Sequence[float],
    heats: tuple[float, float],
    drift: float,
    near_share: float | None,
    near_drift: float | None = None,
    late: tuple[float, float] = (0.0, 1.0),
) -> Paths:
    """Return the Paths of a log price whose step depends on the level it is at.

    `levels`: log(strike / price), ascending; `sigmas`: at each, the standard deviation the
    log price would have over the whole horizon were it there throughout, a share of the
    price; between two levels it is read on the line between them and beyond the last as at
    the last (malz-2014: flat beyond the quoted strikes). `heats`: the variance's Bayes level
    (heat) now and over the day: the steps of the near window read the first, the rest the
    second, and with no near window all read the second. `drift`: the push over the horizon, a
    share of the price, spread evenly over the time. Each step's size is frozen at the level
    the step begins at; the high and the low inside it are the Brownian bridge's given its
    two ends. `near_share`: the near window's share of the horizon; its steps together last
    exactly that share and the rest share what is left, so the window ends on a step.
    `near_drift`: a push over the near window alone, a share of the price, spread evenly over
    its time (the order flow's, calc.quote_flow.flow_push); with none known (None) or no near
    window, none is made.
    `late`: (a push made in the horizon's last stretch alone, a share of the price; that
    stretch's share of the horizon), spread evenly over the stretch's time and made on top
    of `drift`: what trades only near the close moves no step before it.
    """
    near = None
    spans = np.full(STEPS, 1.0 / STEPS)
    if near_share is not None and near_share >= 1.0:
        near = STEPS
    elif near_share is not None:
        near = max(1, min(STEPS - 1, round(near_share * STEPS)))
        spans[:near], spans[near:] = near_share / near, (1.0 - near_share) / (STEPS - near)
    now, day = heats
    late_drift, late_share = late
    ends = np.cumsum(spans)
    # each step's time inside the last stretch, which begins at 1 - late_share of the horizon:
    # a step wholly inside is its own span to the last digit
    inside = np.minimum(spans, np.clip(ends - (1.0 - late_share), 0.0, None))
    pushes = late_drift * inside / late_share
    if near is not None and near_drift is not None:
        pushes[:near] += near_drift * spans[:near] / float(spans[:near].sum())
    x = np.zeros(2 * PAIRS)
    near_ends = None
    high, low = np.zeros_like(x), np.zeros_like(x)
    highs, lows = np.empty((STEPS, 2 * PAIRS)), np.empty((STEPS, 2 * PAIRS))
    for step in range(STEPS):
        scale = now if near is not None and step < near else day
        variance = np.interp(x, levels, sigmas) ** 2 * (scale * spans[step])
        after = x + drift * spans[step] + pushes[step] + np.sqrt(variance) * _DRAWS[step]
        gap = (x - after) ** 2
        high = np.maximum(high, 0.5 * (x + after + np.sqrt(gap - 2.0 * variance * _LOG_UP[step])))
        low = np.minimum(low, 0.5 * (x + after - np.sqrt(gap - 2.0 * variance * _LOG_DOWN[step])))
        highs[step], lows[step] = high, low
        x = after
        if step + 1 == near:
            near_ends = x
    return Paths(highs, lows, x, near, near_ends)
