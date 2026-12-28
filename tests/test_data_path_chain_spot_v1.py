"""Schwab -> the levels.

A chain's one spot (operator 2026-10-23): Schwab's LAST_PRICE with its
trade time, as the daemon's price row holds it when the chain is complete. The daemon's chain sweep
sends it with the chain and stores it with the capture (each expiry's underlyingPrice kept as sent
beside it); the console prices the chain at it; the stored-capture reader gives it back. A capture
stored without the chain's spot has no price: no underlyingPrice stands in for it.

Real data: CRWD's 2026-10-16 expiry captured 2026-10-07 10:38:40 ET (tests/real_chains.py CRWD,
underlyingPrice 269.04) and CRWD's LEVELONE_EQUITIES message the daemon received at 10:38:00 ET
(tests/fixtures/real_crwd_quote_2026_10_07.json: LAST_PRICE 269.395, TRADE_TIME_MILLIS
1791383880289), taken in by the daemon's plane at its receipt time.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import threading
from contextlib import closing
from datetime import datetime
from pathlib import Path

import calibration.complete_chain_capture as cch
import live_market_plane as lmp
import server
from app.market_data.schwab.streaming import capture
from app.options.order_flow import streaming as ofs
from db import last_capture_per_day
from feed import chain_sweep as cs
from option_contract import read_chain, read_contract
from state import level_store
from stream_spine import CaptureWriter
from tests.capture_store import store_capture
from tests.feed_live_helper import daemon_status, levels_of
from tests.real_chains import CRWD, MRVL
from tests.test_one_levels_producer_v1 import _drain
from time_et import ET

_QUOTE = json.loads(
    (Path(__file__).resolve().parent / "fixtures" / "real_crwd_quote_2026_10_07.json").read_text(
        encoding="utf-8"
    )
)
TK = "CRWD"
LAST, TRADED = _QUOTE["content"]["LAST_PRICE"], _QUOTE["content"]["TRADE_TIME_MILLIS"] / 1000.0
EXPIRY = CRWD.chain[0]["expirationDate"][:10]


def _forget():
    with level_store._lock:
        level_store._levels.pop(TK, None)
    with server._chains_waiting_lock:
        server._chains_delivered.discard(TK)
    ofs._chain_parts.pop(TK, None)
    lmp._by_ticker.pop(TK, None)


def test_the_chain_carries_its_spot_from_the_daemon_to_the_levels_and_the_capture(tmp_path):
    # the day's close capture: CRWD's chain begun after its option close (16:00 ET)
    at = CRWD.now.replace(hour=16, minute=0, second=30).timestamp()
    _forget()
    published = []
    try:
        lmp.record_from_level_one_equity(TK, _QUOTE["content"], received_ts=_QUOTE["ts_recv"])
        lmp.record_feed_heartbeat(
            daemon_status(at, schwab_socket_open=True, held_symbols={"LEVELONE_EQUITIES": [TK]})
        )
        sweep = cs.ChainSweep(
            tmp_path / "ed_console.db",
            [TK],
            lambda topic, msg: published.append((topic, msg)),
            clock=lambda: at,
            failures=CaptureWriter(tmp_path / "ed_console.db"),  # the daemon's one database
            streamed=lambda _symbol: None,
        )
        chain = cs._Chain(
            TK,
            at,
            underlying_by_expiry={EXPIRY: CRWD.spot},
            contracts_by_expiry={EXPIRY: [dict(c) for c in CRWD.chain]},
        )
        sweep.deliver(chain)
        assert published and all((m["spot"], m["spot_ts"]) == (LAST, TRADED) for _t, m in published)
        with closing(sqlite3.connect(tmp_path / "ed_console.db")) as c, c:
            stored = c.execute(
                "SELECT spot, chain_spot, chain_spot_ts FROM complete_chain_captures"
            ).fetchall()
        assert stored == [(CRWD.spot, LAST, TRADED)]  # underlyingPrice kept as sent beside it
        (read,) = last_capture_per_day(tmp_path / "ed_console.db", TK, 1)
        assert (read.chain_spot, read.chain_spot_ts) == (LAST, TRADED)
        for _topic, msg in published:
            for done in ofs.assemble_chain_part(msg):
                server._on_chain(*done)
        _drain()
        held = levels_of(TK)
    finally:
        _forget()
    # the price the levels were computed at, kept with the publication (no panel carries it)
    assert (held.snap.computed_spot, held.priced_at[2], held.priced_at[1]) == (
        LAST,
        TRADED,
        server.SPOT_SOURCE_PLANE,
    )
    assert held.snap.computed_spot != CRWD.spot


def test_a_chain_whose_pricing_fails_says_why_and_publishes_no_levels(caplog):
    """INDUCED: CRWD's chain handed to the pricing job with a contract that is not one (None).

    No levels are published from it; the ticker's reason says pricing the chain failed, with the
    error, and the failure is logged with its traceback.
    """
    _forget()
    try:
        contracts = [*read_chain([dict(c) for c in CRWD.chain]), None]
        server._price_chain(
            TK, server.DELIVERED, contracts, CRWD.now.timestamp(), (LAST, TRADED), CRWD.now
        )
        why, held = level_store.chain_failure(TK), level_store.published_levels(TK)
    finally:
        _forget()
    logged = [r for r in caplog.records if r.getMessage().startswith(f"pricing the chain of {TK}")]
    assert held is None
    assert why is not None and why.startswith("pricing the chain failed: ")
    assert [r.exc_info is not None for r in logged] == [True]


def test_a_capture_stored_without_the_chains_spot_has_no_price(tmp_path):
    """The price has one source, the stream's LAST_PRICE: no /chains value stands in for it.

    CRWD's capture stored with each expiry's underlyingPrice (269.04) and no chain spot, as
    captures were written before the chain carried one. The reader gives no spot, the levels
    are published with no price (source none), and the underlyingPrice stays recorded.
    """
    db = tmp_path / "ed_console.db"
    by_expiry: dict = {}
    for ct in CRWD.chain:
        by_expiry.setdefault(ct["expirationDate"][:10], []).append(ct)
    for expiry, cts in by_expiry.items():
        store_capture(
            db,
            ticker=TK,
            expiry=expiry,
            contracts=cts,
            spot=CRWD.spot,
            completeness_basis=cch.CAPTURE_BASIS,
            ts_utc=CRWD.now.timestamp(),
        )
    (read,) = last_capture_per_day(db, TK, 1)
    assert (read.chain_spot, read.chain_spot_ts) == (None, None)
    with closing(sqlite3.connect(db)) as c, c:
        recorded = {r[0] for r in c.execute("SELECT spot FROM complete_chain_captures")}
    assert recorded == {CRWD.spot}
    published = []
    try:
        server._publish_levels(TK, captures=[read], now=CRWD.now)
        published.append(level_store.published_levels(TK))
        server._publish_levels(TK, now=CRWD.now)  # a reprice of the kept capture
        published.append(level_store.published_levels(TK))
    finally:
        _forget()
    for held in published:
        assert (held.snap.computed_spot, held.priced_at[1], held.priced_at[2]) == (
            None,
            server.SPOT_SOURCE_NONE,
            None,
        )


def test_a_stored_trade_time_without_its_price_is_no_chain_spot(tmp_path):
    db = tmp_path / "ed_console.db"
    store_capture(
        db,
        ticker=TK,
        expiry=EXPIRY,
        contracts=CRWD.chain,
        spot=CRWD.spot,
        completeness_basis=cch.CAPTURE_BASIS,
        ts_utc=CRWD.now.timestamp(),
        chain_spot=None,
        chain_spot_ts=TRADED,
    )
    (read,) = last_capture_per_day(db, TK, 1)
    assert (read.chain_spot, read.chain_spot_ts) == (None, None)


def test_a_chain_after_its_window_keeps_the_close_price_never_a_later_print():
    """CRWD's chain priced at 15:50 ET, then delivered again at 18:00 ET with a later price.

    INDUCED: CRWD's real chain of 2026-10-07 at both times, the second with a price $5 off the
    first (an after-hours print). Once its option market has closed (16:00 ET, Schwab's
    /markets), the levels priced while it was open stand as they were: their spot is the
    15:50 price with its time, and the later print reprices nothing (server._publish_levels).
    """
    inside = datetime(2026, 10, 7, 15, 50, tzinfo=ET)
    after = datetime(2026, 10, 7, 18, 0, tzinfo=ET)
    chain = read_chain(CRWD.chain)
    try:
        at = inside.timestamp()
        server._publish_levels(TK, chain, at, chain_spot=(CRWD.spot, at), now=inside)
        closed = levels_of(TK)
        late = (CRWD.spot + 5.0, after.timestamp())
        server._publish_levels(TK, chain, after.timestamp(), chain_spot=late, now=after)
        held = levels_of(TK)
    finally:
        with level_store._lock:
            level_store._levels.pop(TK, None)
    assert held is closed, "nothing published after the close"
    assert (held.snap.computed_spot, held.priced_at[2]) == (CRWD.spot, inside.timestamp())


def test_the_programs_sweep_reads_a_delivered_chain_in_the_pricing_queue(tmp_path):
    """CRWD's chain delivered by a sweep given the program's reader (capture.read_in_turn).

    Every contract is read on the levels' pricing thread, in turn with the pricings and the
    panels' frames, and none on the thread that delivers (the sweep's): a chain's reading is no
    busy thread of its own beside the loop that takes Schwab's stream (2026-12-28). What is
    published is what a read on the spot makes. Each call of option_contract.read_contract is
    seen with Python's own monitoring (sys.monitoring), the code itself untouched.
    """
    at = CRWD.now.timestamp()
    published = []
    sweep = cs.ChainSweep(
        tmp_path / "ed_console.db",
        [TK],
        lambda topic, msg: published.append((topic, msg)),
        clock=lambda: at,
        failures=CaptureWriter(tmp_path / "ed_console.db"),
        streamed=lambda _symbol: None,
        read=capture.read_in_turn,
    )
    chain = cs._Chain(
        TK,
        at,
        underlying_by_expiry={EXPIRY: CRWD.spot},
        contracts_by_expiry={EXPIRY: [dict(c) for c in CRWD.chain]},
    )
    mon = sys.monitoring
    tool = next(i for i in range(6) if mon.get_tool(i) is None)
    readers: list[str] = []
    mon.use_tool_id(tool, "reader threads")
    mon.register_callback(
        tool,
        mon.events.PY_START,
        lambda _code, _offset: readers.append(threading.current_thread().name),
    )
    mon.set_local_events(tool, read_contract.__code__, mon.events.PY_START)
    try:
        sweep.deliver(chain)
    finally:
        mon.set_local_events(tool, read_contract.__code__, 0)
        mon.free_tool_id(tool)
        _forget()
    assert len(readers) == len(CRWD.chain), "each contract read once"
    assert set(readers) == {"chain-pricing_0"} != {threading.current_thread().name}
    assert [c for _topic, msg in published for c in msg["contracts"]] == read_chain(
        chain.contracts()
    )


def test_a_chain_of_several_parts_is_read_whole_in_one_call_of_its_reader():
    """MRVL's whole chain put on the bus in parts of 500 contracts, with a reader given.

    The reader is asked once, for the chain whole, and the parts carry that one read in order.
    The program's reader (capture.read_in_turn) waits a turn of the pricing queue each time it
    is asked: asked a part at a time it read 100 contracts a second, and $SPX's chain of 30,578
    took 5 minutes to deliver (production, 2026-12-28).
    """
    asked: list[int] = []

    def read(contracts):
        asked.append(len(contracts))
        return read_chain(contracts)

    chain = [dict(c) for c in MRVL.chain]
    messages = cs.chain_messages(
        MRVL.ticker, chain, MRVL.now.timestamp(), MRVL.spot, None, False, read
    )
    assert asked == [len(chain)]
    assert len(messages) == -(-len(chain) // cs.CHAIN_PART_CONTRACTS) > 1
    assert [c for _topic, msg in messages for c in msg["contracts"]] == read_chain(chain)
