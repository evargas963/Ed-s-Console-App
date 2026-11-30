"""Audit round 2 (2026-08-25) — the prior session's bars carry coverage honesty.

(The console's 1-minute bars -- Schwab's price history and its streamed bars, held in the
console's memory -- are the ONE bar history, so this stamp guards every level read.)

WHAT WAS MEASURED: the prior session's coverage floor existed only on the
accumulator path (t12/RC-227), while the banked fallback fires precisely WHEN coverage
is low — MTA sessions banked at 188/236/316 of 390 RTH bars served next-day PDH/PDL as
prior-day fact from a tape missing up to half the session, silently. The fix stamps the
prior_day family degraded with the measured count (levels still serve — a low count is
ambiguous between thin trading and a collection gap, so absence-of-warning was the defect,
not the values' existence).

Real data: Schwab's SPY and TSLA bars of Thu 2026-10-01 (390 regular-session minutes each) and
Fri 10-02 (291 each: the capture daemon was down for the rest), as the daemon recorded them.
"""

from __future__ import annotations

from datetime import datetime

import server
from state import bar_store, price_level_store
from tests.feed_live_helper import daemon_bars, hold_schwab_daily, stream_daemon_bars
from time_et import ET

_ROWS = daemon_bars("real_daemon_bars_spy_tsla_spx_2026_10_01_02.json", "SPY", "TSLA")
_PAIR = ("SPY", "TSLA")


def _published(now: datetime) -> dict:
    """Each ticker's price levels published at `now` from the recorded bars.

    The bars are streamed to the console as the daemon pushed them; nothing is left behind.
    """

    def forget():
        for tk in _PAIR:
            bar_store._bars.pop(tk, None)
            bar_store._series.pop((tk, "1d"), None)
            for key in [k for k in price_level_store._MATERIALIZED_SNAPSHOTS if k[0] == tk]:
                del price_level_store._MATERIALIZED_SNAPSHOTS[key]

    forget()
    try:
        stream_daemon_bars(_ROWS)
        for tk in _PAIR:
            hold_schwab_daily(tk)  # the prior session's high, low and close: Schwab's candle
        out = {}
        for tk in _PAIR:
            server._publish_price_levels(tk, now)
            out[tk] = price_level_store.canonical_price_level_snapshot(tk, now)
        return out
    finally:
        forget()


def test_thin_banked_prior_session_is_stamped_degraded():
    """Mon 2026-10-05: the prior session, Friday, holds 291 of 390 regular-session bars."""
    for tk, snap in _published(datetime(2026, 10, 5, 12, 0, tzinfo=ET)).items():
        assert snap.price("PDH") is not None, (
            tk,
            "the thin tape still serves — the defect was silence, not existence",
        )
        stamps = [
            d
            for d in snap.degraded
            if d.startswith("Prior day POC and value area estimated from a partial tape: ")
        ]
        assert stamps and "prior session 2026-10-02" in stamps[0], (tk, snap.degraded)
        assert "estimated from a partial tape" in stamps[0], (tk, stamps)
        assert "291" in stamps[0], (tk, stamps)
        assert "of its 390 regular-session minutes" in stamps[0], (tk, stamps)


def test_full_banked_prior_session_carries_no_stamp():
    """Fri 2026-10-02 at its 16:00 ET close: the prior session, Thursday, holds all 390 bars.

    Friday's own tape, as the daemon recorded it, holds 291 of the 390 minutes from its open to
    its 15:59 bar (15 gaps, the first 09:35 to 10:05): its VWAP and value area are disclosed as
    read from a partial tape, beside no stamp on the prior session.
    """
    for tk, snap in _published(datetime(2026, 10, 2, 16, 0, tzinfo=ET)).items():
        assert snap.price("PDH") is not None, tk
        assert snap.degraded == [
            "VWAP, point of control and value area estimated from a partial tape: the session "
            "2026-10-02 holds only 291 RTH bars of the 390 minutes from its open to its newest bar "
            "(Schwab's /markets)"
        ], tk
