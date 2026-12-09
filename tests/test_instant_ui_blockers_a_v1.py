"""Audit of #280, blockers fixed in PR A -- behavioural tests on the real daemon/server code.

- a service is marked alive only by a frame that parsed and published (it beat BEFORE parsing,
  so a frame shape failing on every message kept LEVELONE "RUNNING" with nothing delivered);
- a sustained run of skipped frames ends the pump (-> the watchdog recycles), while isolated
  bad frames between good ones do not.
"""

from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import override

import live_market_plane as lmp
import live_price_rows
import server as srv
import time_et
from calc.micro_structure import Candle
from feed import schwab_client as sc
from push import bars as push_bars
from tests.feed_live_helper import RTH_INSTANT, mark_feed_live, spy_minutes
from tests.page_on_socket import Pages
from tests.test_live_push_channel_v1 import SPY_SENT

# ── PR B: drop counts per consumer; atomic token refresh ─────────────────────────────────


def _token_file(tmp_path):
    """Write a token file in schwab-py's shape, valid for an hour.

    It is the stand-in for schwab_token.json.
    """
    tok = tmp_path / "schwab_token.json"
    tok.write_text(
        json.dumps(
            {
                "creation_timestamp": int(time_et.now()),
                "token": {
                    "access_token": "a",
                    "refresh_token": "r",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "expires_at": int(time_et.now()) + 3600,
                },
            }
        )
    )
    return tok


def test_every_token_refresh_writes_atomically(tmp_path):
    """The client we build refreshes through OUR writer (temp + replace), never open(path, 'w').

    Never in place (audit of #280: the atomic helper had no production caller). A replace puts a new
    file at the path (its file id changes); a write in place keeps the same file.
    """
    tok = _token_file(tmp_path)
    client = sc.client_from_token_file_atomic(str(tok), "k", "s")
    held = client.feed_session.token
    assert held is not None and held["access_token"] == "a"
    before = os.stat(tok).st_ino
    write = client.feed_session.update_token
    assert write is not None, "the session writes each refresh"
    write({"access_token": "b", "refresh_token": "r"})  # a refresh
    assert json.loads(tok.read_text())["token"]["access_token"] == "b"
    assert os.stat(tok).st_ino != before, "the refresh must land via os.replace"


def test_the_client_never_sends_more_requests_at_once_than_its_setting(tmp_path):
    """The client the daemon builds sends REQUESTS_AT_ONCE requests at a time, never more.

    Asked for 20 requests at once from 20 threads, it sends them REQUESTS_AT_ONCE at a time (the
    server never holds more) over as many connections (client ports).
    """
    n = 20
    lock = threading.Lock()
    seen = {"open": 0, "most": 0, "ports": set()}

    class Held(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            with lock:
                seen["open"] += 1
                seen["most"] = max(seen["most"], seen["open"])
                seen["ports"].add(self.client_address[1])
            time.sleep(0.02)  # INDUCED: each request held a moment, so requests sent at once meet
            with lock:
                seen["open"] -= 1
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Held)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        client = sc.client_from_token_file_atomic(str(_token_file(tmp_path)), "k", "s")
        url = f"http://127.0.0.1:{httpd.server_address[1]}/"
        with ThreadPoolExecutor(max_workers=n) as pool:
            codes = list(pool.map(lambda _: client.feed_session.get(url).status_code, range(n)))
        client.feed_session.close()
    finally:
        httpd.shutdown()
        httpd.server_close()  # shutdown ends serving; this closes the listening socket
    assert codes == [200] * n
    assert seen["most"] == sc.REQUESTS_AT_ONCE == 2, f"{seen['most']} requests at once"
    assert len(seen["ports"]) == sc.REQUESTS_AT_ONCE, f"{len(seen['ports'])} connections"


# ── PR C: server-side bar roll-up; quote_tick carries the screen's numbers; heatmap demand ──


def _volume(minute: Candle) -> float:
    """Return a recorded minute's volume as sent: every minute of the capture carries one."""
    assert minute.VOLUME is not None, minute.bar_start_ts
    return minute.VOLUME


def test_bars_roll_up_server_side_and_unknown_volume_stays_unknown():
    m = spy_minutes()[-10:]
    sent = [replace(b) for b in m]  # the minutes as Schwab sent them, apart from the roll-up's
    assert m[-1].VOLUME is None and all(b.VOLUME is not None for b in m[:-1])
    out = push_bars.aggregate_bars(m, "5")
    assert [b.bar_start_ts for b in out] == [m[0].bar_start_ts, m[5].bar_start_ts]
    first, second = out
    head, tail = m[:5], m[5:]
    assert (
        head[0].OPEN_PRICE,
        max(b.HIGH_PRICE for b in head),
        min(b.LOW_PRICE for b in head),
        head[-1].CLOSE_PRICE,
        sum(_volume(b) for b in head),
    ) == (
        first.OPEN_PRICE,
        first.HIGH_PRICE,
        first.LOW_PRICE,
        first.CLOSE_PRICE,
        first.VOLUME,
    )
    assert (
        tail[0].OPEN_PRICE,
        max(b.HIGH_PRICE for b in tail),
        min(b.LOW_PRICE for b in tail),
        tail[-1].CLOSE_PRICE,
    ) == (second.OPEN_PRICE, second.HIGH_PRICE, second.LOW_PRICE, second.CLOSE_PRICE)
    assert second.VOLUME is None, (
        "a bucket with an unreported minute has unknown volume, not a partial sum"
    )
    assert push_bars.aggregate_bars(m, "1") == m == sent, "a rolled-up minute stands as sent"


def test_daily_roll_up_is_keyed_on_the_et_trading_date():
    m = spy_minutes()
    thursday, friday = m[:390], m[390:]
    out = push_bars.aggregate_bars(m, "D")
    assert len(out) == 2 and max(b.HIGH_PRICE for b in thursday) == out[0].HIGH_PRICE
    assert sum(_volume(b) for b in thursday) == out[0].VOLUME
    assert [b.bar_start_ts for b in out] == [thursday[0].bar_start_ts, friday[0].bar_start_ts]
    assert (out[1].OPEN_PRICE, out[1].CLOSE_PRICE, out[1].VOLUME) == (
        friday[0].OPEN_PRICE,
        friday[-1].CLOSE_PRICE,
        None,
    )


def test_the_price_row_carries_feed_state_and_trade_age_and_no_bar():
    now = RTH_INSTANT  # regular hours: the market trades
    mark_feed_live("ZZQF", now=now)
    # SPY's real message under ZZQF; INDUCED: its trade 7 s before `now`
    sent = {**SPY_SENT, "key": "ZZQF", "TRADE_TIME_MILLIS": int((now - 7) * 1000)}
    lmp.record_from_level_one_equity("ZZQF", sent, received_ts=now)
    ev = live_price_rows.price_row("ZZQF", now)
    assert (
        ev["feed_live"] is True
        and ev["LAST_PRICE"] == SPY_SENT["LAST_PRICE"]
        and ev["spot_source"] == srv.SPOT_SOURCE_PLANE
    )
    assert ev["trade_age_text"] == "7s"  # the trade 7 s before `now`, by the one age formatter
    assert "forming_1m" not in ev
    held_no_trade = live_price_rows.price_row("ZZNOTRADE", now)
    assert held_no_trade["LAST_PRICE"] is None


def test_a_tick_queues_a_reprice_only_for_a_ticker_a_page_shows():
    """The one pricing thread follows the ticker on screen (operator 2026-11-10).

    A tick queues a reprice of its ticker while a page shows it, and none for a ticker no page
    shows, which each delivered chain prices (two pages open, each on a ticker of its own, the
    pricing thread held while the ticks arrive, the queue read as it stands).
    """
    served = Pages()
    served.open("ZZVIEW")
    served.open("ZZOTHERPAGE")  # a second page, on another ticker
    gate = threading.Event()
    srv.chain_pricing.submit(gate.wait, 10)
    try:
        for tk in ("ZZNOTVIEWED", "ZZVIEW", "ZZOTHERPAGE"):
            srv._on_stream_tick(tk)
        with srv._chains_waiting_lock:
            waiting = dict(srv._chains_waiting)
    finally:
        gate.set()
        srv.chain_pricing.submit(lambda: None).result(timeout=10)
        served.stop()
    assert waiting == {
        "ZZVIEW": (srv.REPRICE, None, None, (None, None)),
        "ZZOTHERPAGE": (srv.REPRICE, None, None, (None, None)),
    }


def test_a_tickers_ticks_queue_one_reprice_a_second_and_the_last_tick_is_not_lost():
    """The ticker on a page is repriced from its ticks at most once a second.

    Operator 2026-11-12: "Yes, once a second". Fifty ticks in a burst queue one reprice at
    once; the ticks that came inside the second queue one more when it ends, so the newest
    values are priced; and ticks whose page has left by then queue nothing.
    """
    queued: list[float] = []

    def taken(tk: str) -> bool:
        """Take the ticker's waiting reprice off the queue, as the pricing thread would."""
        with srv._chains_waiting_lock:
            if tk not in srv._chains_waiting:
                return False
            del srv._chains_waiting[tk]
        queued.append(time_et.elapsed())
        return True

    def wait_for(tk: str, seconds: float) -> bool:
        deadline = time_et.elapsed() + seconds
        while time_et.elapsed() < deadline:
            if taken(tk):
                return True
            gate.wait(0.005)
        return False

    served = Pages()
    page = served.open("ZZSEC")
    gate = threading.Event()
    srv.chain_pricing.submit(gate.wait, 30)  # the pricing thread held: the queue is read here
    try:
        started = time_et.elapsed()
        srv._on_stream_tick("ZZSEC")
        first = taken("ZZSEC")
        for _ in range(49):
            srv._on_stream_tick("ZZSEC")
        inside = taken("ZZSEC")
        later = wait_for("ZZSEC", 3 * srv.REPRICE_EVERY_SEC)
        srv._on_stream_tick("ZZSEC")  # inside the next second: its timer is set
        served.close(page)
        after_the_page = wait_for("ZZSEC", 2 * srv.REPRICE_EVERY_SEC)
    finally:
        gate.set()
        srv.chain_pricing.submit(lambda: None).result(timeout=10)
        served.stop()
    assert (first, inside, later, after_the_page) == (True, False, True, False)
    assert queued[1] - started >= srv.REPRICE_EVERY_SEC, "the second reprice waits out the second"
    assert queued[1] - started < 2 * srv.REPRICE_EVERY_SEC, "and is not left for a later tick"


def test_a_timer_woken_before_its_second_waits_out_the_rest():
    """Windows counts a timed wait in clock ticks, so the reprice timer can wake early.

    Seen on the Windows runner 2026-11-18: the second reprice 0.99945 s after the first. The
    early wake is forced here: the timer's handler runs at once, half a second into the second.
    It queues nothing and re-arms for the rest; once the second is out, the reprice is queued.
    """
    served = Pages()
    page = served.open("ZZEARLY")
    gate = threading.Event()
    srv.chain_pricing.submit(gate.wait, 30)  # the pricing thread held: the queue is read here
    try:
        srv._on_stream_tick("ZZEARLY")  # the first reprice, queued at once
        with srv._chains_waiting_lock:
            assert "ZZEARLY" in srv._chains_waiting
            del srv._chains_waiting["ZZEARLY"]
        with srv._reprice_lock:
            first_at = srv._repriced_at["ZZEARLY"]
            srv._arm_reprice("ZZEARLY", 30.0)  # stands for the timer a tick sets
            stand_in = srv._reprice_timers["ZZEARLY"]
        stand_in.cancel()
        # the timer woken half a second into the second: half a second early
        srv._reprice_due("ZZEARLY", first_at + srv.REPRICE_EVERY_SEC / 2)
        with srv._chains_waiting_lock:
            assert "ZZEARLY" not in srv._chains_waiting, "an early wake queues nothing"
        with srv._reprice_lock:
            rearmed = srv._reprice_timers["ZZEARLY"]
        assert rearmed is not stand_in, "it waits out the rest on a timer of its own"
        # that timer may itself wake early on Windows and re-arm again (seen on the runner
        # 2026-11-18): follow the ticker's current timer until it has none
        for _ in range(20):
            with srv._reprice_lock:
                current = srv._reprice_timers.get("ZZEARLY")
            if current is None:
                break
            current.join(timeout=5)
        with srv._chains_waiting_lock:
            assert "ZZEARLY" in srv._chains_waiting, "once the second is out, it is queued"
        with srv._reprice_lock:
            assert "ZZEARLY" not in srv._reprice_timers
            assert srv._repriced_at["ZZEARLY"] - first_at >= srv.REPRICE_EVERY_SEC
    finally:
        gate.set()
        srv.chain_pricing.submit(lambda: None).result(timeout=10)
        served.close(page)
        served.stop()
