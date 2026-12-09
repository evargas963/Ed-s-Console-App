"""Contract tests: ticker_storage_key, anchor load, DB query normalization, pin_neutral repair."""

from __future__ import annotations

import json
from pathlib import Path

from instrument_identity import BROKER_INDEX_BARE_ROOTS, ticker_storage_key, vendor_option_root
from state import bar_store
from tests.feed_live_helper import daemon_bars, stream_daemon_bars


def test_recorded_index_bars_are_held_and_served_under_the_index_key():
    """Schwab keys an index as "$SPX": recorded index bars are held and served under that key.

    tests/fixtures/real_schwab_index_identity_2026_09_28.json: only the "$" form answers.
    Schwab's $SPX bars of 2026-10-01/02 as the capture daemon recorded
    them, streamed to the console: held under $SPX, and the bare "SPX" a page asks for serves
    exactly them (Issue 19 rehydration).
    """
    rows = daemon_bars("real_daemon_bars_spy_tsla_spx_2026_10_01_02.json", "$SPX")
    newest = {}
    for r in sorted(rows, key=lambda r: r["ts_recv"]):
        newest[r["bar_start_ms"]] = r
    bar_store._bars.pop("$SPX", None)
    try:
        stream_daemon_bars(rows)
        held = [
            b
            for b in bar_store.bars_1m("$SPX", bar_store.BARS_KEPT)
            if b.bar_start_ts * 1000 in newest
        ]
        asked_bare = [
            b
            for b in bar_store.bars_1m("spx", bar_store.BARS_KEPT)
            if b.bar_start_ts * 1000 in newest
        ]
    finally:
        bar_store._bars.pop("$SPX", None)
    want = [
        (ms / 1000, r["open"], r["high"], r["low"], r["close"], r["volume"])
        for ms, r in sorted(newest.items())
    ]
    assert [
        (b.bar_start_ts, b.OPEN_PRICE, b.HIGH_PRICE, b.LOW_PRICE, b.CLOSE_PRICE, b.VOLUME)
        for b in held
    ] == want
    assert asked_bare == held


def test_ticker_storage_key_preserves_spx_prefix():
    assert ticker_storage_key("spy") == "SPY"
    assert ticker_storage_key("spx") == "$SPX"
    assert ticker_storage_key("SPX") == "$SPX"
    assert ticker_storage_key("$spx") == "$SPX"
    assert ticker_storage_key("$SPX") == "$SPX"
    assert ticker_storage_key("  $spx  ") == "$SPX"
    assert ticker_storage_key("vix") == "$VIX"
    # a "$" alone, like a blank, names no symbol: no key, so nothing is kept or served under it
    assert ticker_storage_key("$") == ticker_storage_key(" $ ") == ticker_storage_key(" ") == ""


def test_an_option_root_is_read_only_from_an_osi_symbol():
    """Schwab's option symbols are the 21-character OSI form (OCC): root, date, side, strike.

    A real one (SPY's 2026-10-07 777 call, tests/real_chains.py) gives its root; a stock's
    symbol, and a 21-character text not in that form (INDUCED), give none.
    """
    assert vendor_option_root("SPY   261007C00777000") == "SPY"
    assert vendor_option_root("SPY") == ""
    assert vendor_option_root("SPY   26100XC00777000") == ""  # its date not digits
    assert vendor_option_root("SPY   261007X00777000") == ""  # its side neither C nor P


def test_ticker_storage_key_vxn_rvx_broker_index_roots():
    """Vol-index lane V1: VXN/RVX bare roots map to broker $ prefix (same as VIX/SPX)."""
    assert ticker_storage_key("VXN") == "$VXN"
    assert ticker_storage_key("vxn") == "$VXN"
    assert ticker_storage_key("$VXN") == "$VXN"
    assert ticker_storage_key("RVX") == "$RVX"
    assert ticker_storage_key("rvx") == "$RVX"
    assert ticker_storage_key("$RVX") == "$RVX"
    assert ticker_storage_key("VIX") == "$VIX"
    assert ticker_storage_key("$VIX") == "$VIX"


# ── RC-126: levels for ALL tickers — the query boundary uses the ONE identity authority ─────


def test_every_bare_index_root_is_what_schwab_names_an_index_with_dollar():
    """TICK-01 (2026-09-28 audit): BROKER_INDEX_BARE_ROOTS is held to Schwab's own answer.

    The typed-shorthand list is held to tests/fixtures/real_schwab_index_identity_2026_09_28.json:
    Schwab
    names each index only with "$" (instruments symbol-search: assetType INDEX; quoted), knows
    no bare root, and no equity or ETF uses those letters -- so mapping a bare root to its "$"
    form never misroutes, and a root cannot join the list without Schwab's evidence.
    """
    fx = json.loads(
        (
            Path(__file__).parent / "fixtures" / "real_schwab_index_identity_2026_09_28.json"
        ).read_text(encoding="utf-8")
    )
    search, quoted = fx["instruments_symbol_search"], fx["quotes_asset_main_type"]
    assert fx["bare_roots_quoted"] == []
    for root in BROKER_INDEX_BARE_ROOTS:
        assert search[root] == [], f"Schwab knows bare {root}"
        assert search["$" + root] == [["$" + root, "INDEX"]], root
        assert quoted["$" + root] == "INDEX", root
        assert ticker_storage_key(root) == "$" + root
    assert search["SPY"] == [["SPY", "ETF"]] and search["MU"] == [
        ["MU", "EQUITY"]
    ]  # others untouched
