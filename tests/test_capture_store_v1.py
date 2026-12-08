"""The chain captures the levels read are held in State, not read from the database live.

state.capture_store: a ticker's stored captures are loaded once, the first time it is asked for,
exactly as db.last_capture_per_day reads them back; from then on
a chain the sweep marks as its window's capture is kept as it arrives (server._on_chain), with no
database read (rule 6). MRVL's real chain of 2026-10-07 (tests/real_chains.py), its front expiry,
stored as one day's capture and delivered as the next day's.
"""

from __future__ import annotations

import subprocess
import sys
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import server
from calibration.complete_chain_capture import CAPTURE_BASIS
from db import last_capture_per_day
from option_contract import read_chain
from state import capture_store
from tests.capture_store import store_capture
from tests.real_chains import MRVL

REPO = Path(__file__).resolve().parent.parent
_FRONT = min(c["expirationDate"][:10] for c in MRVL.chain)
_CONTRACTS = [c for c in MRVL.chain if c["expirationDate"][:10] == _FRONT]
_DAY = 24 * 3600.0


def _stored(db, ts: float) -> None:
    out = store_capture(
        db,
        ticker="MRVL",
        expiry=_FRONT,
        contracts=_CONTRACTS,
        spot=MRVL.spot,
        chain_spot=MRVL.spot,
        chain_spot_ts=ts,
        completeness_basis=CAPTURE_BASIS,
        ts_utc=ts,
    )
    assert out is True, "its row is written"


def test_the_store_reads_back_the_database_once_then_keeps_a_new_capture_without_reading_it(
    tmp_path,
):
    db = tmp_path / "ed.db"
    first = MRVL.now.timestamp()
    _stored(db, first)
    held = capture_store.captures(db, "MRVL")
    assert held == last_capture_per_day(db, "MRVL", capture_store.CAPTURE_DAYS)
    assert [c.chain_began_ts for c in held] == [first]

    # the next day's chain, marked a capture by the sweep: kept as it arrives
    nxt = first + _DAY
    contracts = read_chain(_CONTRACTS)
    try:
        server._on_chain("MRVL", contracts, nxt, None, (MRVL.spot, nxt), True)
        server.chain_pricing.submit(lambda: None).result(timeout=120)
    finally:
        server.stop_terrain_loop()  # drops what waits; MRVL's levels are this test's
    held = capture_store.captures(db, "MRVL")
    assert [c.chain_began_ts for c in held] == [nxt, first]
    assert held[0].capture_contracts == contracts and held[0].chain_spot == MRVL.spot
    assert capture_store.newest_ts(db, "MRVL") == nxt
    # the database still holds only the first: the new one came from the chain, not a read
    assert [c.chain_began_ts for c in last_capture_per_day(db, "MRVL", 2)] == [first]


def test_a_chain_that_is_not_a_capture_is_not_kept(tmp_path):
    db = tmp_path / "ed.db"
    first = MRVL.now.timestamp()
    _stored(db, first)
    capture_store.captures(db, "MRVL")
    try:
        server._on_chain(
            "MRVL", read_chain(_CONTRACTS), first + 60, None, (MRVL.spot, first), False
        )
        server.chain_pricing.submit(lambda: None).result(timeout=120)
    finally:
        server.stop_terrain_loop()
    assert [c.chain_began_ts for c in capture_store.captures(db, "MRVL")] == [first]


def test_a_capture_for_a_ticker_not_yet_loaded_is_held_by_its_first_load_not_kept_twice(
    tmp_path,
):
    """The sweep stores a capture before it delivers it (feed.chain_sweep.deliver).

    One that arrives before the ticker's captures were first asked for is kept nowhere: the
    first ask loads the database, which holds it, and holds it once. INDUCED: the next day's
    capture is MRVL's stored one, dated a day on.
    """
    db = tmp_path / "ed.db"
    first = MRVL.now.timestamp()
    _stored(db, first)
    [stored] = last_capture_per_day(db, "MRVL", capture_store.CAPTURE_DAYS)
    next_day = (date.fromisoformat(stored.et_date) + timedelta(days=1)).isoformat()
    capture_store.keep("MRVL", replace(stored, et_date=next_day, chain_began_ts=first + _DAY))
    assert capture_store.captures(db, "MRVL") == [stored]


#: in a process of its own (an audit hook stays for the process's life): MRVL's whole chain stored
#: under two tickers; one ticker's captures asked once, counting the database's opens
#: (sqlite3.connect's audit event); then the other's asked by two threads at the same moment
_AT_ONCE = """
import sys, threading
from state import capture_store
db = sys.argv[1]
opened = []
sys.addaudithook(lambda ev, a: opened.append(ev) if ev == "sqlite3.connect" else None)
capture_store.captures(db, "ZZALONE")
alone = len(opened)
opened.clear()
start, got = threading.Barrier(2), []
def ask():
    start.wait()
    got.append(capture_store.captures(db, "MRVL"))
threads = [threading.Thread(target=ask) for _ in range(2)]
for t in threads:
    t.start()
for t in threads:
    t.join()
print(alone, len(opened), got[0] is got[1], len(got[0][0].capture_contracts))
"""


def test_two_asks_at_once_load_a_tickers_captures_once(tmp_path):
    """The levels' pricing and the option rule each ask for a ticker's captures at a start.

    INDUCED: MRVL's whole real chain (every expiry) stored as one capture, under MRVL and under a
    ticker no other test uses; two threads ask for MRVL's at the same moment. The database is
    opened as often as one ask opens it, and both get that one load's captures: the second
    waits for the first's load rather than load again.
    """
    db = tmp_path / "ed.db"
    first = MRVL.now.timestamp()
    for ticker in ("MRVL", "ZZALONE"):
        for expiry in sorted({c["expirationDate"][:10] for c in MRVL.chain}):
            assert store_capture(
                db,
                ticker=ticker,
                expiry=expiry,
                contracts=[c for c in MRVL.chain if c["expirationDate"][:10] == expiry],
                spot=MRVL.spot,
                chain_spot=MRVL.spot,
                chain_spot_ts=first,
                completeness_basis=CAPTURE_BASIS,
                ts_utc=first,
            )
    done = subprocess.run(
        [sys.executable, "-c", _AT_ONCE, str(db)],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=300,
        check=True,
    )
    alone, at_once, same, contracts = done.stdout.split()
    assert int(alone) > 0 and at_once == alone, "the database is opened for one load only"
    assert same == "True", "both asks get the one load's captures"
    assert int(contracts) == len(MRVL.chain)


def test_a_capture_of_a_day_already_held_replaces_it(tmp_path):
    """The newest capture of each date, as the database reads back the last one of the day."""
    db = tmp_path / "ed.db"
    first = MRVL.now.timestamp()
    _stored(db, first)
    capture_store.captures(db, "MRVL")
    later = first + 1800  # the same ET date, half an hour on
    try:
        server._on_chain("MRVL", read_chain(_CONTRACTS), later, None, (MRVL.spot, later), True)
        server.chain_pricing.submit(lambda: None).result(timeout=120)
    finally:
        server.stop_terrain_loop()
    assert [c.chain_began_ts for c in capture_store.captures(db, "MRVL")] == [later]
