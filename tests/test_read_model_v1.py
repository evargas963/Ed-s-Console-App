"""calc.read_model: the smile's local volatility, the variance's Bayes level, the paths.

Every expectation is a published result worked out here apart from the program (docs/SOURCES.md
ids in each test), on Schwab's captured SPY chain of 2026-11-12 (tests/real_chains.quoted) where
the test needs a smile, and on hand numbers (INDUCED) where the result is exact only for them.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from statistics import NormalDist

import numpy as np
import pytest

from calc.read_model import (
    DISCOUNT,
    NOTHING_LATE,
    NOTHING_TIMED,
    PAIRS,
    PRIOR_MINUTES,
    STEPS,
    Paths,
    Run,
    heat,
    local_volatility,
    paired_errors,
    variance_ratios,
)
from calc.read_model import simulate as simulate_runs
from tests import real_chains

#: the odds are counts over 4,000 paths: a standard error of at most sqrt(0.25 / 4000), 0.8
#: points (monte-carlo-standard-error), so a published value is met within 2
PATHS_WITHIN = 2.0
#: the capture's time left to the close, 10:30:41 ET to 16:00, in years of calendar time
YEARS = (5.0 + 29.0 / 60.0 + 19.0 / 3600.0) / 8760.0


def simulate(
    levels: Sequence[float],
    sigmas: Sequence[float],
    heats: tuple[float, float],
    drift: float,
    near_share: float | None,
    near_drift: float | None = None,
    late: tuple[float, float] = NOTHING_LATE,
    timed: tuple[Sequence[float], Sequence[float]] = NOTHING_TIMED,
) -> Paths:
    """Return the Paths of one run made alone (calc.read_model.simulate of that one run)."""
    run = Run(levels, sigmas, heats, drift, near_drift, late, timed)
    return simulate_runs([run], near_share)[0]


def _spy_smile() -> tuple[list[float], list[float], float]:
    """Return the captured same-day SPY smile: strikes, Schwab's volatility at each, the price."""
    book = real_chains.quoted("spy")
    front = min(c["expirationDate"] for c in book.chain)
    implied = {
        c["strikePrice"]: c["volatility"] / 100.0
        for c in book.chain
        if c["expirationDate"] == front
        and isinstance(c.get("volatility"), (int, float))
        and c["volatility"] > 0
    }
    strikes = sorted(implied)
    return strikes, [implied[k] for k in strikes], book.spot


def test_a_flat_smile_has_its_own_volatility_at_every_level_and_a_skew_is_doubled():
    """local-volatility-short-maturity, on hand numbers (INDUCED) where the result is exact.

    1 / local(k) = d/dk (k / implied(k)). A flat smile: the local volatility is the implied.
    A smile implied(k) = s / (1 - a k): k / implied is k (1 - a k) / s, its slope (1 - 2 a k) / s,
    so local(k) = s / (1 - 2 a k), whose slope at the price, 2 a s, is twice the implied's, a s:
    the local skew is twice the implied skew.
    """
    strikes = [690.0, 695.0, 698.0, 700.0, 702.0, 705.0, 710.0]
    kept, local = local_volatility(strikes, [0.2] * len(strikes), 700.0)
    assert kept == strikes
    assert local == pytest.approx([0.2] * len(strikes), rel=1e-12)
    s, a = 0.2, 3.0
    k = [math.log(x / 700.0) for x in strikes]
    kept, local = local_volatility(strikes, [s / (1.0 - a * x) for x in k], 700.0)
    assert kept == strikes
    # the slope is read on three strikes at a time, exact for this smile at each strike between
    assert local[1:-1] == pytest.approx([s / (1.0 - 2.0 * a * x) for x in k[1:-1]], rel=1e-9)
    assert local_volatility([700.0], [0.2], 700.0) == ([], [])
    # INDUCED: a quote that breaks the result (k / implied falling with k) is no strike of it
    kept, _ = local_volatility([698.0, 700.0, 702.0, 704.0], [0.2, 0.2, 0.2, 0.9], 700.0)
    assert kept == [698.0, 700.0, 702.0]


def test_a_step_carries_the_variance_its_time_of_day_makes():
    """INDUCED: the first half of the horizon's time makes 0.8 of its variance; a flat smile.

    The reflection principle, as the flat smile's own test reads it: by the near window's end,
    half the time, the odds of a touch are 2 x (1 - Φ(d / (s √0.8))), and 2 x (1 - Φ(d / (s
    √0.5))) with every minute the same; by the close both are 2 x (1 - Φ(d / s)). The clock
    moves when the variance is made, never how much.
    """
    sigma, d = 0.01, 0.006
    run = Run([-0.05, 0.05], [sigma, sigma], (1.0, 1.0), 0.0, None, NOTHING_LATE, NOTHING_TIMED)
    front = simulate_runs([run], 0.5, ((0.0, 0.5, 1.0), (0.0, 0.8, 1.0)))[0]
    even = simulate_runs([run], 0.5)[0]

    def odds(variance_share: float) -> float:
        return 200.0 * (1.0 - NormalDist().cdf(d / (sigma * math.sqrt(variance_share))))

    assert front.near_steps == even.near_steps == STEPS // 2
    assert front.touch(d, STEPS // 2) == pytest.approx(odds(0.8), abs=PATHS_WITHIN)
    assert even.touch(d, STEPS // 2) == pytest.approx(odds(0.5), abs=PATHS_WITHIN)
    assert front.touch(d) == pytest.approx(odds(1.0), abs=PATHS_WITHIN)
    assert even.touch(d) == pytest.approx(odds(1.0), abs=PATHS_WITHIN)
    assert odds(0.8) - odds(0.5) > 10.0


def test_schwabs_captured_smile_is_the_harmonic_mean_of_its_local_volatility():
    """SPY's same-day smile of 2026-11-12: every strike with a volatility of Schwab's counts.

    The result's own statement (local-volatility-short-maturity): the implied volatility at a
    strike is the harmonic mean of the local between the price and the strike, so the area
    under 1 / local between two strikes is the change of k / implied between them. Checked from
    the lowest strike to the highest, by the trapezoid rule, apart from the program. The puts'
    skew is in it: under the price the local volatility stands over the implied.
    """
    strikes, implied, spot = _spy_smile()
    kept, local = local_volatility(strikes, implied, spot)
    assert len(strikes) >= 20 and kept == strikes
    k = np.log(np.asarray(strikes) / spot)
    inverse = 1.0 / np.asarray(local)
    area = float(np.sum(0.5 * (inverse[1:] + inverse[:-1]) * np.diff(k)))
    want = k[-1] / implied[-1] - k[0] / implied[0]
    assert area == pytest.approx(want, rel=0.02)
    below = [i for i, x in enumerate(strikes) if spot - 8.0 <= x <= spot - 3.0]
    assert below and all(local[i] > implied[i] for i in below)


def test_each_minute_is_measured_against_the_variance_the_model_has_where_it_began():
    """variance_ratios on hand numbers (INDUCED): a 0.1% minute against two strikes' moves.

    Strikes 700 and 710 with a move of 1% and 2% over 100 minutes: a minute begun at 700 has a
    variance of 0.01^2 / 100, one begun at 705 (halfway) 0.015^2 / 100, one beyond the last
    strike that strike's. A strike where the model has no variance is no observation.
    """
    prices = [700.0, 700.0 * math.exp(0.001), 705.0, 705.0 * math.exp(-0.001), 720.0, 720.0]
    got = variance_ratios(prices, [700.0, 710.0], [0.01, 0.02], [1.0 / 100.0] * 5)
    assert len(got) == 5
    assert got[0] == pytest.approx(0.001**2 / (0.01**2 / 100.0), rel=1e-9)
    assert got[2] == pytest.approx(0.001**2 / (0.015**2 / 100.0), rel=1e-9)
    assert got[4] == 0.0
    assert variance_ratios([700.0], [700.0, 710.0], [0.01, 0.02], []) == []
    assert variance_ratios(prices[:2], [700.0, 710.0], [0.0, 0.0], [1.0 / 100.0]) == []
    # a minute of a time of day that makes four times the share has four times the variance
    shares = [4.0 / 100.0, *[1.0 / 100.0] * 4]
    timed = variance_ratios(prices, [700.0, 710.0], [0.01, 0.02], shares)
    assert timed[0] == pytest.approx(got[0] / 4.0, rel=1e-9)
    assert timed[1:] == got[1:]


def test_the_bayes_level_is_the_prior_and_the_minutes_weighted_by_their_counts():
    """conjugate-normal-variance and variance-discounting, by hand.

    A variance with a known mean: the posterior scale is (n0 x s0 + the sum of squares) /
    (n0 + n), the prior counting as n0 = 390 minutes at 1. With no minute it is the prior. Sixty
    minutes at 1.8 times the model's variance: (390 + 108) / 450 = 1.1067 over the day; now,
    each older minute counting 0.97 as much from the prior's limit 1 / 0.03: the count stays
    33.33 and the level is 1 + 0.8 x (1 - 0.97^60) = 1.6714.
    """
    assert (PRIOR_MINUTES, DISCOUNT) == (390.0, 0.97)
    assert heat([]) == (1.0, 1.0)
    now, day = heat([1.8] * 60)
    assert day == pytest.approx((390.0 + 108.0) / 450.0, rel=1e-12)
    assert now == pytest.approx(1.0 + 0.8 * (1.0 - 0.97**60), rel=1e-9)
    assert now == pytest.approx(1.6714, abs=1e-4)
    # a calm day lowers both, the newest minutes first
    now, day = heat([0.5] * 200)
    assert day == pytest.approx((390.0 + 100.0) / 590.0, rel=1e-12)
    assert now == pytest.approx(0.5 + 0.5 * 0.97**200, rel=1e-9)
    assert now < day < 1.0
    # one wild minute moves the level now by its discounted share and the day's by 1 in 391
    now, day = heat([10.0])
    assert day == pytest.approx(400.0 / 391.0, rel=1e-12)
    assert now == pytest.approx((0.97 / 0.03 + 10.0) / (0.97 / 0.03 + 1.0), rel=1e-12)


def _touch(level: float, sigma: float, drift: float) -> float:
    """Return the published odds, in percent, that a Wiener process touches `level`.

    Its `drift` and `sigma` are over the horizon (first-passage-with-drift): written from the
    source, apart from the program.
    """
    away, pushed = abs(level), drift if level >= 0 else -drift
    cdf = NormalDist().cdf
    return 100.0 * (
        cdf((pushed - away) / sigma)
        + math.exp(2.0 * pushed * away / sigma**2) * cdf((-away - pushed) / sigma)
    )


@pytest.mark.parametrize(
    ("share", "steps"), [(1.0 / 200.0, 1), (0.04, 4), (15.0 / 389.0, 4), (1.0, STEPS)]
)
def test_the_near_window_lasts_exactly_its_share_of_the_horizon(share: float, steps: int):
    """The near window's steps together last `share` of the horizon, whatever their count.

    The odds of a touch inside it meet the published formula over exactly that share
    (first-passage-with-drift), not over the whole steps nearest it: 15 minutes of a
    389-minute horizon are 15 minutes, not 4 steps of 96 (16 minutes 12 seconds), and one
    two-hundredth is not one step of 96, twice as long. The rest of the horizon shares
    what is left, so the odds by the horizon are the formula's as before.
    """
    levels, sigma, drift = [-0.05, 0.05], 0.005, 0.0004
    paths = simulate(levels, [sigma, sigma], (1.0, 1.0), drift, share)
    assert paths.near_steps == steps
    near_sigma = sigma * math.sqrt(share)
    for level in (-near_sigma, 0.5 * near_sigma, near_sigma):
        assert paths.touch(level, steps) == pytest.approx(
            _touch(level, near_sigma, drift * share), abs=PATHS_WITHIN
        )
    for level in (-0.003, 0.003):
        assert paths.touch(level) == pytest.approx(_touch(level, sigma, drift), abs=PATHS_WITHIN)


def test_the_paths_of_one_volatility_touch_end_and_cross_as_the_published_formulas_say():
    """With one volatility at every level the paths are the process the formulas are for.

    A touch (first-passage-with-drift) by the horizon and by the near window, the close above
    the price (Φ(drift / move)), and the Bayes levels: a level of 4 over the day doubles the
    move; a level now of 0.25 halves it inside the near window alone. The high and the low
    between two steps are the bridge's (brownian-bridge-barrier), so 96 steps meet the
    formula, which is of a price watched without a break.
    """
    levels, sigma, drift = [-0.05, 0.05], 0.005, 0.0004
    plain = simulate(levels, [sigma, sigma], (1.0, 1.0), drift, 0.125)
    assert plain.path_highs.shape == (STEPS, 2 * PAIRS) and plain.near_steps == 12
    for level in (-0.006, -0.003, -0.001, 0.001, 0.003, 0.006):
        assert plain.touch(level) == pytest.approx(_touch(level, sigma, drift), abs=PATHS_WITHIN)
        assert plain.touch(level, 12) == pytest.approx(
            _touch(level, sigma * math.sqrt(0.125), drift * 0.125), abs=PATHS_WITHIN
        )
    assert plain.above() == pytest.approx(100.0 * NormalDist().cdf(drift / sigma), abs=PATHS_WITHIN)
    assert simulate(levels, [sigma, sigma], (1.0, 1.0), 0.0, None).above() == 50.0
    hot = simulate(levels, [sigma, sigma], (4.0, 4.0), drift, 0.125)
    assert hot.touch(0.006) == pytest.approx(_touch(0.006, 2.0 * sigma, drift), abs=PATHS_WITHIN)
    calm = simulate(levels, [sigma, sigma], (0.25, 1.0), drift, 0.125)
    assert calm.touch(0.001, 12) == pytest.approx(
        _touch(0.001, 0.5 * sigma * math.sqrt(0.125), drift * 0.125), abs=PATHS_WITHIN
    )
    # with no near window every step reads the day's level
    assert simulate(levels, [sigma, sigma], (9.0, 1.0), drift, None).touch(0.003) == (
        plain.touch(0.003)
    )
    # the same inputs are the same paths: a number moves only when an input moves
    again = simulate(levels, [sigma, sigma], (1.0, 1.0), drift, 0.125)
    assert np.array_equal(again.path_highs, plain.path_highs) and np.array_equal(
        again.path_ends, plain.path_ends
    )


def test_on_schwabs_captured_smile_the_puts_skew_raises_the_odds_of_the_far_strikes_below():
    """SPY 2026-11-12, 5 h 29 m to the close: the market's odds from every strike's volatility.

    Against one volatility at every level (the at-the-money strike's, the formula the model
    replaced read), the smile's paths reach a strike $7 under the price more often: the puts
    there are priced at a higher volatility (the skew), which the one number left out. Near the
    price both say the same within the paths' error.
    """
    strikes, implied, spot = _spy_smile()
    kept, local = local_volatility(strikes, implied, spot)
    root = math.sqrt(YEARS)
    paths = simulate(
        [math.log(k / spot) for k in kept], [v * root for v in local], (1.0, 1.0), 0.0, None
    )
    at_money = implied[min(range(len(strikes)), key=lambda i: abs(strikes[i] - spot))] * root
    far, close = math.log((spot - 7.0) / spot), math.log((spot - 1.0) / spot)
    assert paths.touch(far) > _touch(far, at_money, 0.0) + PATHS_WITHIN
    assert paths.touch(close) == pytest.approx(_touch(close, at_money, 0.0), abs=2 * PATHS_WITHIN)
    assert paths.first(1.0, 1.0) is None


def test_the_paths_at_the_near_windows_end_are_above_the_price_as_the_formula_says():
    """The same paths, counted where they are at the near window's end, not the horizon.

    With one volatility at every level the price at the end of a share s of the horizon is
    normal with mean drift x s and deviation sigma x √s, so it is above the price now
    Φ(drift x √s / sigma) of the time: by hand for an eighth, Φ(0.004 x 0.35355 / 0.005) =
    Φ(0.2828) = 61.1%, against Φ(0.8) = 78.8% at the horizon. With no drift it is exactly
    half (the paths are in mirrored pairs); a near window that is the whole horizon ends
    where the horizon does; with no near window there is none.
    """
    levels, sigma, drift = [-0.05, 0.05], 0.005, 0.004
    for share in (0.125, 15.0 / 389.0, 1.0):
        paths = simulate(levels, [sigma, sigma], (1.0, 1.0), drift, share)
        want = 100.0 * NormalDist().cdf(drift * math.sqrt(share) / sigma)
        assert paths.above_near() == pytest.approx(want, abs=PATHS_WITHIN)
    eighth = simulate(levels, [sigma, sigma], (1.0, 1.0), drift, 0.125)
    near, close = eighth.above_near(), eighth.above()
    assert near is not None and near == pytest.approx(61.1, abs=PATHS_WITHIN)
    assert close == pytest.approx(78.8, abs=PATHS_WITHIN) and close > near + 10.0
    assert simulate(levels, [sigma, sigma], (1.0, 1.0), 0.0, 0.125).above_near() == 50.0
    whole = simulate(levels, [sigma, sigma], (1.0, 1.0), drift, 1.0)
    assert whole.above_near() == whole.above()
    assert simulate(levels, [sigma, sigma], (1.0, 1.0), drift, None).above_near() is None


def test_a_push_made_in_the_last_stretch_moves_no_step_before_it():
    """A push made late ends the paths where the same push spread evenly does, and no sooner.

    With one volatility at every level a step's size does not depend on where the path is. So
    the paths of a push made in the horizon's last tenth end exactly where the same push
    spread evenly ends them, and until that tenth begins they are the paths of no push: the
    same highs to the last digit through step 86 of 96 (the near window is the first eighth
    in 12 steps, the other 84 each 0.875 / 84 of the horizon, and 0.9 falls inside the 75th
    of them), so half are above the price at the near window's end, against the 61.1% of the
    even spread. A stretch that is the whole horizon is the even spread itself, and a late
    push is made on top of the drift: the two halves together end where the whole does.
    """
    levels, sigma, drift = [-0.05, 0.05], 0.005, 0.004
    flat = (levels, [sigma, sigma], (1.0, 1.0))
    even = simulate(*flat, drift, 0.125)
    still = simulate(*flat, 0.0, 0.125)
    late = simulate(*flat, 0.0, 0.125, late=(drift, 0.1))
    assert late.path_ends == pytest.approx(even.path_ends, abs=1e-12)
    assert np.array_equal(late.path_highs[85], still.path_highs[85])
    assert not np.array_equal(late.path_highs[86], still.path_highs[86])
    assert late.near_ends is not None and still.near_ends is not None
    assert np.array_equal(late.near_ends, still.near_ends)
    assert late.above_near() == 50.0
    assert even.above_near() == pytest.approx(61.1, abs=PATHS_WITHIN)
    whole = simulate(*flat, 0.0, 0.125, late=(drift, 1.0))
    assert whole.path_ends == pytest.approx(even.path_ends, abs=1e-12)
    assert whole.above_near() == even.above_near()
    both = simulate(*flat, drift / 2.0, 0.125, late=(drift / 2.0, 0.1))
    assert both.path_ends == pytest.approx(even.path_ends, abs=1e-12)


def test_a_push_made_on_its_own_times_is_made_between_them():
    """A push on a schedule is made as the line between two of its times is crossed (INDUCED).

    With one volatility at every level a step's size does not depend on where the path is. A
    schedule that makes nothing until nine tenths of the horizon and all of the push by its
    end is the push made in the last tenth (late_push): the same paths to 1e-12, and until
    that tenth begins the paths of no push to the last digit. A schedule that is one straight
    line is the push spread evenly. It is made on top of the drift: half of the push even and
    half on a schedule that makes a quarter of it by half the time ends where the whole
    does, and at the near window's end (the first eighth) has made 0.5 x 0.125 + 0.125 x 0.25
    of it, 3/32: where the paths of an even drift three quarters as large are by then.
    """
    levels, sigma, drift = [-0.05, 0.05], 0.005, 0.004
    flat = (levels, [sigma, sigma], (1.0, 1.0))
    even = simulate(*flat, drift, 0.125)
    still = simulate(*flat, 0.0, 0.125)
    late = simulate(*flat, 0.0, 0.125, late=(drift, 0.1))
    timed = simulate(*flat, 0.0, 0.125, timed=((0.0, 0.9, 1.0), (0.0, 0.0, drift)))
    assert timed.path_ends == pytest.approx(late.path_ends, abs=1e-12)
    assert timed.path_highs == pytest.approx(late.path_highs, abs=1e-12)
    assert np.array_equal(timed.path_highs[85], still.path_highs[85])
    assert timed.near_ends is not None and still.near_ends is not None
    assert np.array_equal(timed.near_ends, still.near_ends)
    line = simulate(*flat, 0.0, 0.125, timed=((0.0, 1.0), (0.0, drift)))
    assert line.path_highs == pytest.approx(even.path_highs, abs=1e-12)
    both = simulate(
        *flat, drift / 2.0, 0.125, timed=((0.0, 0.5, 1.0), (0.0, drift / 8.0, drift / 2.0))
    )
    assert both.path_ends == pytest.approx(even.path_ends, abs=1e-12)
    smaller = simulate(*flat, 0.75 * drift, 0.125)
    assert both.near_ends is not None and smaller.near_ends is not None
    assert both.near_ends == pytest.approx(smaller.near_ends, abs=1e-12)
    none = simulate(*flat, drift, 0.125, timed=NOTHING_TIMED)
    assert np.array_equal(none.path_ends, even.path_ends)
    # beside an unlike run it is the run made alone, to the last digit
    last_tenth = ((0.0, 0.9, 1.0), (0.0, 0.0, drift))
    beside = simulate_runs([Run(*flat, drift), Run(*flat, 0.0, timed_push=last_tenth)], 0.125)[1]
    assert np.array_equal(beside.path_highs, timed.path_highs)


def test_runs_stepped_together_and_strikes_read_together_are_each_the_one_made_alone():
    """A frame's runs are one pass of the steps and its strikes one pass of the paths.

    Every number is the one made alone, to the last digit: a run's paths beside two unlike
    runs (their knots, their variance's levels, their pushes) are its paths alone; each
    level's odds read together are the count over the paths written here by hand, and each
    paired error the pairs' standard deviation written here by hand
    (monte-carlo-common-random-numbers). On Schwab's captured smile; the runs' levels and
    pushes are hand numbers (INDUCED).
    """
    strikes, implied, spot = _spy_smile()
    known, sigmas = local_volatility(strikes, implied, spot)
    levels = [math.log(k / spot) for k in known]
    whole = [s * math.sqrt(YEARS) for s in sigmas]
    runs = [
        Run(levels, whole, (1.0, 1.0), 0.0),
        Run(levels, [1.2 * s for s in whole], (1.3, 0.9), 0.002, 0.0005, (0.001, 0.1)),
        Run(levels[::2], whole[::2], (0.7, 1.1), -0.001, None, (-0.0005, 0.25)),
    ]
    together = simulate_runs(runs, 0.125)
    for run, paths in zip(runs, together, strict=True):
        alone = simulate(
            run.knot_levels,
            run.knot_sigmas,
            run.variance_scales,
            run.even_drift,
            0.125,
            run.near_push,
            run.late_push,
            run.timed_push,
        )
        assert paths.near_steps == alone.near_steps == 12
        assert alone.near_ends is not None
        assert paths.near_ends is not None
        for mine, its in (
            (paths.path_highs, alone.path_highs),
            (paths.path_lows, alone.path_lows),
            (paths.path_ends, alone.path_ends),
            (paths.near_ends, alone.near_ends),
        ):
            assert np.array_equal(mine, its)
    market, model, _ = together
    asked = [-0.01, -0.004, -0.0005, 0.0, 0.0005, 0.004, 0.01]
    for by in (STEPS, 12):
        counted, errors = [], []
        for level in asked:
            mine = (
                model.path_highs[by - 1] >= level
                if level >= 0
                else model.path_lows[by - 1] <= level
            )
            its = (
                market.path_highs[by - 1] >= level
                if level >= 0
                else market.path_lows[by - 1] <= level
            )
            counted.append(100.0 * int(np.count_nonzero(mine)) / mine.size)
            moved = mine.astype(float) - its.astype(float)
            by_pair = 0.5 * (moved[:PAIRS] + moved[PAIRS:])
            errors.append(100.0 * float(np.std(by_pair, ddof=1)) / math.sqrt(PAIRS))
        assert model.touches(asked, by) == counted
        assert [model.touch(level, by) for level in asked] == counted
        got = paired_errors(model.touched_each(asked, by), market.touched_each(asked, by))
        assert got == errors
        # the runs differ, so some level's odds differ and its error is not 0
        assert any(error > 0.0 for error in errors)
