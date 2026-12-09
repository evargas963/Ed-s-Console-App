"""docs/DATA_FLOW.md §3.4 (chains): a stored chain capture is never replaced.

The chain history through the real code: the daemon's ChainSweep fetches Schwab's chain (the
captured SPY 2026-11-20 chain and its quotes,
tests/fixtures/real_spy_2026_11_20_chain_and_quotes.json) and writes it as the day's close
capture; the console's startup reader (last_capture_per_day) reads it back. STAND-INS: the host
answering the sweep is the local stand-in for Schwab's (tests/schwab_rest_standin.py), and the
chain envelope it serves is rebuilt from the captured contracts, not the envelope as Schwab sent
it.
"""

from __future__ import annotations

import sqlite3
import threading

from calibration.complete_chain_capture import CAPTURE_BASIS
from db import last_capture_per_day
from feed.chain_sweep import ChainSweep
from stream_spine import CaptureWriter
from tests.capture_store import store_capture
from tests.schwab_rest_standin import SPY, LocalSchwab
from time_et import expiration_day

_IN_WINDOW = 1790885705.0  # 2026-10-01 16:15:05 ET, after SPY's option close: its close capture


def test_a_stored_chain_capture_is_never_overwritten_by_a_second_write_of_its_key(tmp_path):
    """INSERT OR REPLACE replaced a stored capture whose (ticker, expiry, ts_utc) a write repeated.

    The repeat was a second write. STAND-IN: the second write (one contract of the same chain,
    with the stored capture's spot, on the same key) is a later write landing on that key.
    """
    db = tmp_path / "ed_console.db"
    schwab = LocalSchwab()
    sweep = ChainSweep(
        db,
        ["SPY"],
        lambda _topic, _msg: None,
        clock=lambda: _IN_WINDOW,
        failures=CaptureWriter(db),  # the daemon's one database
        streamed=lambda _symbol: None,
    )
    client = schwab.client(tmp_path)
    try:
        assert sweep.rotation(lambda: client, ["SPY"], threading.Event()) == {"SPY"}
    finally:
        schwab.close()
    (stored,) = last_capture_per_day(db, "SPY", 1)
    assert stored.chain_began_ts == _IN_WINDOW and stored.capture_contracts
    first = stored.capture_contracts[0]
    # the stored row's key: the day the sweep asked for, its contracts' expirationDate's ET day
    assert first.expirationDate is not None, first.symbol
    expiry = expiration_day(first.expirationDate).isoformat()
    # the stored records are read; the second write is that contract as Schwab's chain sent it
    (sent,) = [c for c in SPY["chain"] if c["symbol"] == first.symbol]

    refused = None
    try:
        store_capture(
            db,
            ticker="SPY",
            expiry=expiry,
            contracts=[sent],
            spot=stored.chain_spot,
            completeness_basis=CAPTURE_BASIS,
            ts_utc=_IN_WINDOW,
        )
    except sqlite3.IntegrityError as e:
        refused = e

    (after,) = last_capture_per_day(db, "SPY", 1)
    assert after == stored, "the capture Schwab sent was overwritten"
    assert isinstance(refused, sqlite3.IntegrityError), "the second write was not refused"
