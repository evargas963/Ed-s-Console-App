"""Paired numerical checks of the pressure-to-forecast path, at unrelated strikes."""
from dataclasses import replace

from math import isclose

from calc.obligations import Moves, ahead, read, touch_scores
from calc.quote_flow import FlowInterval, QuoteStep, quote_flow


def snapshot(sign):
    bins = [FlowInterval(j, sign * 100, 100, 100 + sign * .10) for j in (7, 8, 9)]
    steps = [QuoteStep(99500, sign * 100, 100)]
    return steps, bins


def check_snapshot(spot):
    grid = [spot * .995, spot, spot * 1.005]
    amp = dict.fromkeys(grid, 1.)
    moves = Moves(.02, 0., None, 15/390, None, (grid, [.02]*3), None, [], 390., None)
    odds = []
    for sign in (-1, 1):
        flow = quote_flow(*snapshot(sign), spot, 100000.)
        assert isclose(flow["pressure_move"], sign * .10)
        seen = read(amp, spot, moves, (flow["pressure_move"], flow["pressure_reason"]))
        direction = ahead(spot, moves, seen)
        rows = touch_scores(amp, spot, moves, seen)
        odds.append((direction, rows))
    (down, lower), (up, higher) = odds
    assert down["lean_near_up"] < up["lean_near_up"]
    assert lower[grid[0]]["touch_near"] > higher[grid[0]]["touch_near"]
    assert lower[grid[2]]["touch_near"] < higher[grid[2]]["touch_near"]
    assert up["lean_up"] == down["lean_up"]
    assert lower[grid[2]]["touch_near_baseline"] == higher[grid[2]]["touch_near_baseline"]
    absent = read(amp, spot, moves, (None, "missing bins"))
    assert ahead(spot, moves, absent)["lean_near_reason"] == "missing bins"
    assert touch_scores(amp, spot, moves, absent)[grid[0]]["touch_near"] is None
    closed = read(amp, spot, replace(moves, near_share=None, near_reason="closed"), (.1, None))
    assert ahead(spot, moves, closed)["lean_near_up"] is None


def test_pressure_changes_both_questions_at_arbitrary_prices():
    for spot in (50., 120.):
        check_snapshot(spot)


def test_only_consecutive_finished_intervals_can_supply_the_extra_move():
    steps, bins = snapshot(1)
    def estimate(values):
        return quote_flow(steps, values, 100., 100000.)["pressure_move"]
    assert estimate(bins[:-1]) is None
    assert estimate([*bins, FlowInterval(10, -1e6, 100., 50.)]) == estimate(bins)
    assert estimate([*bins, FlowInterval(11, -1e6, 100., 50.)]) == estimate(bins)
    assert estimate([*bins[:-1], FlowInterval(9, -100, 100, 99.9)]) == 0.
