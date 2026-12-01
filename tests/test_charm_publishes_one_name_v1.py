"""RC-302 — charm published one borrowed value under two names, and nothing read the second.

MEASURED. `compute_net_charm` returned the caller-supplied strike under BOTH `drift_toward`
and `gamma_pin`, on the success path and the error path, with an intermediate alias between
them. A `git ls-files`-scoped search for any reader of `charm["gamma_pin"]` returned ZERO.

So the second name carried no information and existed only to collide: `gamma_pin` is
simultaneously terrain's max-TOTAL-gamma strike over the wide multi-expiry book (Cursor
faucet conflict 1) and, here, the selected-expiry max-absolute-net-GEX strike that charm was
handed and did NOT compute (RC-292, RC-294). One identifier, two definitions, two chain
scopes — and one publisher with no audience.

Charm measures directional hedge DECAY. It does not compute a price attractor, so
`drift_toward` is a caller's label travelling through, and one name for it is one too many
only if nothing needs it at all.
"""

from __future__ import annotations

from calc.math_exposure_core import (
    compute_exposures_by_strike,
    pick_absolute_gamma_strike,
    pick_volatility_point_strikes,
)
from option_contract import read_chain
from tests.real_chains import CRWD
from time_et import sessions


def _known(value: float | None) -> float:
    """Return a dollar figure the producer priced: every strike of CRWD's book holds one."""
    assert value is not None
    return value


def test_the_two_pin_metrics_are_different_quantities():
    """RC-315: the distinction the register describes, executed on a book where the two separate.

    RC-292 measured both at 775.0 on live SPY and warned that a coincidence reads as a contract,
    so the claim "these are two metrics" is executed on a book where they separate, and the
    register's wording cannot drift back to treating them as one.

    It also pins what each one IS. `pick_absolute_gamma_strike` maximises |call| + |put| GEX$: a
    gross CONCENTRATION, where the most hedging sits. `pick_volatility_point_strikes` takes the
    signed net's extremes: where the SIGNED book leans. The first discards the sign, and the sign
    is what decides whether hedging at a strike stabilises or repels, which is why neither is a
    demonstrated magnet and why RC-315 withdrew the claim that one of them is.

    Real data: CRWD's 2026-10-16 expiry captured 2026-10-07 10:38:40 ET (tests/real_chains.py),
    priced by the producer at its capture (compute_exposures_by_strike), which stores
    put_gex_1pct nonnegative and net = call - put. Its largest call + put is at 260 (6.16M$,
    against 5.24M$ at 250); its signed net is largest at 300 (+3.85M$) and least at 250
    (-0.95M$), each worked out here from the buckets' own fields.
    """
    book, _ = compute_exposures_by_strike(
        read_chain(CRWD.chain), spot=CRWD.spot, now=CRWD.now, sessions=sessions()
    )
    pin = pick_absolute_gamma_strike(book)
    gross = {k: _known(b["call_gex_1pct"]) + _known(b["put_gex_1pct"]) for k, b in book.items()}
    assert pin == max(gross, key=gross.__getitem__), "the strike of the largest call + put"
    least, peak = pick_volatility_point_strikes(book)
    net = {k: _known(b["net_gex_1pct"]) for k, b in book.items()}
    assert least == min(net, key=net.__getitem__), "the strike of the least signed net"

    assert pin == 260.0, f"gross concentration is at 260 (6.16M$ vs 5.24M$), got {pin}"
    assert peak == 300.0, f"signed-net peak is at 300 (+3.85M$), got {peak}"
    assert pin != peak, (
        "the two metrics returned the same strike on a book where they separate — "
        "if this ever passes trivially the book has stopped testing anything"
    )
