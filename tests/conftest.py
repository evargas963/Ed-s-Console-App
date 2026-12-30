"""
Pytest: allow EdDB against temp paths (non-canonical) without per-call flags.

Production processes must NOT set ED_CONSOLE_ALLOW_NONCANONICAL_DB globally.

Schwab placeholders (CI / adversarial): the Schwab client modules read the credentials from
the environment. Module-level setdefault here runs before test collection so no test needs
real GitHub secrets; these vars are not set outside pytest. Fail-closed without secrets is
locked by ``test_build_config_fail_closed_without_secrets``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

import pytest

import app.options.order_flow.state as ofls
import app.options.order_flow.streaming as ofs
import live_market_plane
import time_et
from app.market_data.schwab.streaming import capture
from db_authority import canonical_db_path
from state import (
    bar_store,
    capture_store,
    cross_store,
    level_store,
    matrix_record_store,
    overlay_store,
    price_level_store,
)
from stream_spine import MessageBus
from tests import feed_live_helper
from time_et import record_markets, session

# Every pytest process (serial runner, xdist controller, and each xdist worker) owns one
# process-private runtime folder before any application module imports: every mutable runtime
# path is rooted under it, and Schwab is offline with a missing token, so no test can reach the
# live account.
_PYTEST_RUNTIME_ROOT = Path(
    tempfile.mkdtemp(prefix=f"ed-pytest-{os.getpid()}-")  # the process id names each worker's
).resolve()
os.environ["ED_RUNTIME_ROOT"] = str(_PYTEST_RUNTIME_ROOT)
os.environ["ED_CONSOLE_ALLOW_NONCANONICAL_DB"] = "1"
# The console DB and stream-capture DB are NOT set by env: both resolve canonically under
# ED_RUNTIME_ROOT above, which is the one isolation knob — the _stream_spine_fallback fixture
# below still pins the stream reader default.

# Schwab hermetic AND explicitly offline: placeholder credentials in the environment;
# ED_CI_OFFLINE guarantees no test constructs a live Schwab client. SCHWAB_TOKEN_PATH is NOT
# set — RC-534 resolves the token canonically under ED_RUNTIME_ROOT (a path with no token in
# the private root, so still offline), and runtime_layout's own tests require it unset.
os.environ["ED_CI_OFFLINE"] = "1"
# A test program's console pages (with the page's price socket, /ws) on a port the system picks,
# never production's 8000
os.environ["ED_CONSOLE_PORT"] = "0"
os.environ["SCHWAB_API_KEY"] = "ci-placeholder-api-key"
os.environ["SCHWAB_APP_SECRET"] = "ci-placeholder-app-secret"
os.environ["SCHWAB_CALLBACK_URL"] = "https://127.0.0.1:8182"
# Python's collector as the program's start sets it (capture.main): no full collection runs by
# itself, which would stop every thread while it visits all a process holds, as none does in the
# program's session
capture.set_collector()
# and Windows' timer as the program's start asks for it (capture.set_timer): a timed wait ends
# when it is due, as in the program
capture.set_timer()

#: fixtures several test files share, loaded by pytest after this module has set the environment
pytest_plugins = ["tests.liquidity_friday"]


def pytest_configure() -> None:
    """Hold the import-time runtime boundary in the controller and every xdist worker."""
    assert Path(os.environ["ED_RUNTIME_ROOT"]) == _PYTEST_RUNTIME_ROOT
    assert _PYTEST_RUNTIME_ROOT in canonical_db_path().parents
    assert canonical_db_path().name == "ed.db"


@pytest.fixture(scope="session", autouse=True)
def _remove_pytest_runtime_after_session():
    yield
    shutil.rmtree(_PYTEST_RUNTIME_ROOT, ignore_errors=True)


#: Schwab's /markets answers for every date it would answer on 2026-10-07 (2026-09-30 to
#: 2027-10-07, and its 400 for each side), as sent
MARKETS_ANSWERS = Path(__file__).parent / "fixtures" / "real_schwab_markets_2026_10_07.json"
#: the day those answers were asked, a session they say was open
MARKETS_DAY = date(2026, 10, 7)


@pytest.fixture(scope="session", autouse=True)
def _markets_answers_held():
    """Every process holds what the daemon has asked Schwab's /markets.

    The console takes each answer as the daemon publishes it: each 200 answer captured
    2026-10-07 is held through the one intake, time_et.record_markets. Returns the held set
    (replaced on each answer, never mutated), which every test starts from.
    """
    for a in json.loads(MARKETS_ANSWERS.read_text(encoding="utf-8"))["answers"].values():
        if a["status"] == 200:
            record_markets(json.loads(a["body"]))
    return time_et.HELD.sessions


@pytest.fixture(autouse=True)
def _local_schwab_closed():
    """Every local Schwab and streamer a test starts is closed after it, with what it opened.

    A test that closes its own leaves nothing for this; one that does not would leave the
    listening sockets, each client's connections and the streamer's event loop open for the rest
    of the run.
    """
    yield
    rest = sys.modules.get("tests.schwab_rest_standin")
    if rest is not None:
        for schwab in list(rest.LocalSchwab.open_now):
            schwab.close()
    stream = sys.modules.get("tests.schwab_stream_standin")
    if stream is not None:
        for streamer in list(stream.LocalStreamer.open_now):
            streamer.close()


@pytest.fixture(autouse=True)
def _live_feed_starts_down(_markets_answers_held):
    """live_market_plane's feed state (the daemon heartbeat) is process-global.

    Every test starts with NO live feed and no remembered held set or watchlist, so a heartbeat
    one test marks can never make another test's price live. A late beat leaves that set and that
    list for the screen; this fixture clears them, and the beat's time. Tests that need a live
    price mark it (tests/feed_live_helper.py). The day's first streamed trade (time_et.record_trade)
    is process-global too: every test starts with none. So is when each ticker's ticks last
    queued a reprice (server._repriced_at, once a second): every test starts with none, and
    with no timer of an earlier test's, with no price's level crosses kept for the Recorder's
    answer (server._crosses_unanswered), and with no surface stamped from a beat
    (server._last_feed_stamp), even by a pricing an earlier test queued that ran after its end.
    And so are the chain captures the console holds
    (state.capture_store): every test's first ask reads its own database. And so are the
    /markets answers held (time_et.record_markets): every test starts with the 2026-10-07 set,
    whatever answers an earlier test recorded. And so is every ticker's quote
    (live_market_plane), and everything every State store holds (state/: the bars and series, the
    published levels and their failures, the level crosses, the price-level snapshots and hold
    counts, the chain screens' contracts newer than the pricing, the matrix's calls and marked
    sessions): every test starts with none
    held, as the program does. And so are the console feed's counts of the records it could not
    apply and the reprices that failed (ofs.FEED, which the daemon's beat carries): every test
    starts with none counted, as the program does.
    """
    time_et.HELD.sessions = _markets_answers_held
    time_et.HELD.first_trade = {}
    ofs.FEED.apply_failures = ofs.FEED.tick_failures = 0
    capture_store.clear()
    # every State store, each under its own lock: one test's published levels, crosses, price
    # levels or bars are never another's
    for lock, kept in (
        (
            bar_store._lock,
            (bar_store._bars, bar_store._series, bar_store._open_gap_answers, bar_store._open_gap),
        ),
        (level_store._lock, (level_store._levels, level_store._failures)),
        (cross_store._lock, (cross_store._crosses,)),
        (price_level_store._MATERIALIZE_LOCK, (price_level_store._MATERIALIZED_SNAPSHOTS,)),
        (price_level_store._HOLD_LOCK, (price_level_store._HOLD_COUNTS,)),
        (overlay_store._lock, (overlay_store._MADE,)),
        (
            matrix_record_store._lock,
            (
                matrix_record_store._calls,
                matrix_record_store._days,
                matrix_record_store._made,
                matrix_record_store._quarters,
            ),
        ),
    ):
        with lock:
            for held in kept:
                held.clear()
    server = sys.modules.get("server")
    if server is not None:
        with server._reprice_lock:
            for timer in server._reprice_timers.values():
                timer.cancel()
            server._reprice_timers.clear()
            server._repriced_at.clear()
        # no price's crosses an earlier test's Recorder left unanswered, and no surface's feed
        # stamp (server._last_feed_stamp), each on its one thread after every pricing queued there
        server.chain_pricing.submit(server._crosses_unanswered.clear).result(120)
        server.chain_pricing.submit(server._last_feed_stamp.clear).result(120)
    with live_market_plane._lock:
        live_market_plane._beats.clear()
        live_market_plane._by_ticker.clear()
        live_market_plane._built.clear()
    # the console reads each symbol's stream values from a bus's records: every test starts
    # bound to an empty bus of its own (feed_live_helper.BUS), as the program starts with one
    feed_live_helper.BUS = MessageBus()
    ofls.bind_bus(feed_live_helper.BUS.current)
    yield
    with live_market_plane._lock:
        live_market_plane._beats.clear()


@pytest.fixture
def feed():
    """Clear the console's state before and after, and leave no daemon bound after."""
    ofs.stop_order_flow_stream()
    ofls.clear_all_live_state()
    live_market_plane._by_ticker.clear()
    yield
    ofs.stop_order_flow_stream()
    ofs.bind_daemon(None)
    live_market_plane._by_ticker.clear()


@pytest.fixture
def recorded(tmp_path):
    """Bind a Recorder writing to its own database, as the program's start binds it: its path."""
    path = tmp_path / "ed.db"
    feed_live_helper.recorder(path)
    try:
        yield path
    finally:
        ofs.bind_daemon(None)


def most_recent_trading_day_et(*, on_or_before: date) -> date:
    """Return the newest ET date at or before `on_or_before` the market was open.

    Open is what Schwab's /markets answers held say (the same answers the code reads, so the test
    cannot disagree with them).
    """
    day = on_or_before
    for _ in range(14):  # the longest market closure gap is far under two weeks
        s = session(day.isoformat())
        if s is not None and s.isOpen:
            return day
        day -= timedelta(days=1)
    raise AssertionError(
        f"no open day in Schwab's /markets answers held in the 14 ET days before "
        f"{on_or_before} ({MARKETS_ANSWERS.name} covers 2026-09-30 to 2027-10-07)"
    )


@pytest.fixture(scope="session")
def tracked_files() -> list[str]:
    """Every path git tracks."""
    out = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=Path(__file__).resolve().parent.parent,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return sorted(p for p in out.split("\0") if p)
