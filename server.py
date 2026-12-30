"""Ed Console web server: the levels loop, the bar writer, and the routes the screens read."""

from __future__ import annotations

import json
import logging
import platform
import threading
from collections import Counter, defaultdict
from collections.abc import AsyncGenerator, Callable, Collection, Iterable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from functools import partial
from html import escape as html_escape
from itertools import groupby
from operator import itemgetter
from pathlib import Path
from typing import Annotated, Any, Literal, NamedTuple, NotRequired, TypedDict

from fastapi import Body, FastAPI
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.types import Scope

import live_market_plane as lmp
import time_et
from app.market_data.schwab.streaming import live_ui
from app.market_data.schwab.streaming.live_push import MARKET_CONTEXT, VOLATILITY_INDEX
from app.options.order_flow.state import (
    day_trades,
    reads_followed,
    rest_quotes,
    streamed_values,
    traded_today,
)
from app.options.order_flow.streaming import (
    FEED,
    select_flow_contract,
    start_order_flow_stream,
    stop_order_flow_stream,
    streamed_bars,
    watchlist_request,
)
from calc.dealer_position import (
    part_changes,
    position_changes,
    position_check,
    position_marks,
)
from calc.liquidity_value_engine import (
    PriceLevelSnapshot,
    levels_start,
    posted_snapshot,
    snapshot_from_posted,
)
from calc.math_exposure_core import (
    Bucket,
    OverlaySource,
    bucket_metric,
    overlay_newest,
    overlay_sources,
    source_time,
    strike_oi_legs,
    strike_total_oi,
    strike_total_volume,
    strike_volume_legs,
)
from calc.matrix_report import (
    MINUTE_SEC,
    NEAR_SEC,
    CallSheet,
    DayMark,
    closing_from,
    day_mark,
    quarter_of,
    session_hours,
)
from calc.micro_structure import Candle
from calc.terrain_engine import (
    OPTION_LEVELS,
    SCOPES,
    Book,
    ExpiryKey,
    TerrainSnapshot,
    TotalGammaMove,
    TotalGammaRecord,
    compute_terrain,
    dex_left_out,
    expiry_book,
    expiry_days,
    gex_left_out,
    total_gamma_record,
)
from calc.terrain_read import crossed
from calibration.complete_chain_capture import CAPTURE_BASIS, StoredCapture
from db import LevelCrossEvent, StoredCross, get_db, last_capture_per_day, stored_rows
from db_authority import canonical_db_path
from instrument_identity import (
    INDEX_FUTURES,
    display_symbol,
    ticker_storage_key,
    vendor_option_root,
)
from json_blob_codec import decode_json_blob
from live_price_rows import price_row
from numeric_contract import (
    fixed_text,
    schwab_count,
    schwab_number,
    schwab_time_ms,
)
from open_gap import (
    open_gap_record,
)
from option_contract import OptionContract, Streamed
from push import bars as push_bars
from push import book as push_book
from push import book_heatmap as push_book_heatmap
from push import chain as push_chain
from push import contract as push_contract
from push import desk as push_desk
from push import experimental as push_experimental
from push import expiries as push_expiries
from push import levels as push_levels
from push import liquidity as push_liquidity
from push import option_book as push_option_book
from push import report_card as push_report_card
from push import strike_bars as push_strike_bars
from push import strikes as push_strikes
from push import surface as push_surface
from push import tape as push_tape
from push import terrain as push_terrain
from push.asked import tf_asked
from push.confluence import MODEL, CalcProcess, MatrixAnswer, fund_record
from push.spot import SPOT_SOURCE_NONE, SPOT_SOURCE_PLANE, resolve_spot
from push.verdict import (
    terrain_cache_get,
)
from state import bar_store, capture_store, cross_store, level_store, matrix_record_store
from state.level_store import (
    CallPutTotal,
    CellContracts,
    CellStream,
    FeedStamp,
    GammaSurface,
    GridCell,
    HeatmapGrid,
    ProjectedCell,
    ProjectedSurface,
    PublishedLevels,
    StreamLegs,
    SurfaceColumn,
    published_levels,
)
from state.price_level_store import (
    canonical_price_level_snapshot,
    hold_posted,
    materialize_price_level_snapshot,
)
from stream_spine import (
    CAPTURE_HELD,
    CAPTURE_REFUSED,
    CAPTURE_STORED,
    WRITER_DEAD,
    BarFields,
    CaptureWriter,
    MatrixCallMessage,
    PriceHistory,
    StoredFirst,
    chart_fields,
    cross_ids,
    kept_as_sent,
    topic_key,
    unarchived,
)
from time_et import (
    ET,
    ct_label,
    et_date,
    market_session_date,
    option_close_product,
    option_market_open,
    options_closed_at,
    options_open,
    record_markets,
    session_label,
    sessions,
    valuation_instant,
)

# ── App directory = same folder as this file ─────────────────────────────────
APP_DIR = str(Path(__file__).parent.resolve())


# Its lines go to the program's one log (capture._start_log: the day's file and the window).
log = logging.getLogger("ed_server")


#: how far back from its newest a start reads the archived 1-minute bars (_load_stored_bars):
#: 13 weeks, at least 62 sessions, the most the bar store keeps (state.bar_store.BARS_KEPT)
STORED_BARS_SEC = 92 * 86_400.0


def _schwab_bar(
    start_ms: object, o: object, h: object, lo: object, c: object, volume: object
) -> Candle | None:
    """One Schwab CHART_EQUITY bar as a Candle, each field as Schwab sent it.

    None when its start or a price is not a number (AGENTS.md rule 2: absent, -999, text, NaN or
    infinity), or its start is no time (schwab_time_ms). A volume that is not a number, or
    negative, is absent.
    """
    start, o, h, lo, c = (
        schwab_time_ms(start_ms),
        schwab_number(o),
        schwab_number(h),
        schwab_number(lo),
        schwab_number(c),
    )
    if start is None or o is None or h is None or lo is None or c is None:
        return None
    return Candle(start / 1000.0, o, h, lo, c, schwab_count(volume))


def _take_open_gap(tk: str, series: str, candles: list[Candle]) -> None:
    """Take one of the open-gap record's two answers, its candles read (_schwab_bar).

    Each answer is held (state.bar_store) until both are in, then the record is computed from the
    newest of each. A record that changed is pushed to the pages showing that ticker (no bars or
    candles changed, so no levels are built).
    """
    if bar_store.take_open_gap_answer(tk, series, candles) and bar_store.hold_open_gap(
        tk, open_gap_record(*bar_store.open_gap_answers(tk))
    ):
        live_ui.changed(app.state, tk, "experimental")


def _write_price_history(msg: PriceHistory) -> str | None:
    """One series of a ticker's price history as Schwab's /pricehistory answered it.

    Pushed by the capture daemon: its 1-minute bars into the ticker's bars, only the minutes not
    held taken (a held minute, a streamed bar or an earlier history's, stands over Schwab's
    history of it); any other series replacing the one held. A candle without a valid field is
    not kept. The ticker when the bars or candles it holds changed, else None. Runs on the bar
    writer, the one writer of state.bar_store.
    """
    tk = ticker_storage_key(msg["ticker"])
    series = msg["history_series"]
    candles = _once_each(
        tk,
        series,
        [
            b
            for b in (
                _schwab_bar(
                    c.get("datetime"),
                    c.get("open"),
                    c.get("high"),
                    c.get("low"),
                    c.get("close"),
                    c.get("volume"),
                )
                for c in msg["pricehistory"]["candles"]
            )
            if b is not None
        ],
    )
    if series not in bar_store.MINUTE_SERIES:
        if series in bar_store.OPEN_GAP_SERIES:  # no bars or candles: the open-gap record's
            _take_open_gap(tk, series, candles)
            return None
        return tk if bar_store.put_series(tk, series, candles) else None
    held_minutes = bar_store.held_minutes(tk)
    taken = [b for b in candles if b.bar_start_ts not in held_minutes]
    return tk if bar_store.take_history(tk, taken) else None


def _once_each(tk: str, series: str, candles: list[Candle]) -> list[Candle]:
    """Return the candles of one /pricehistory answer, each candle time once, in Schwab's order.

    Schwab's answer has sent a candle time twice: SPY's 5-minute answers of 2026-12-01 held a
    whole day twice, one 15:55 copy with a low of 684.8166 beside 733.12, which its later answers
    send alone. Two copies alike are one candle. Two that differ leave that time unknown and
    neither is kept (AGENTS.md rule 3: a wrong number is worse than "-"); how many, and which,
    are logged (Standard of care 7: nothing disappears silently).
    """
    copies: dict[float, set[Candle]] = {}
    for b in candles:
        copies.setdefault(b.bar_start_ts, set()).add(b)
    unknown = sorted(ts for ts, alike in copies.items() if len(alike) > 1)
    if unknown:
        log.warning(
            "price history %s %s: %d candle times sent twice with different values, not kept: %s",
            tk,
            series,
            len(unknown),
            ", ".join(ct_label(ts) for ts in unknown),
        )
    return [next(iter(alike)) for alike in copies.values() if len(alike) == 1]


def _write_streamed_bar(tk: str, msg: dict[str, Any]) -> str | None:
    """Keep one streamed 1-minute bar with ticker `tk`'s bars (its topic's); return the ticker.

    The bar is Schwab CHART_EQUITY, pushed by the capture daemon, which records it: its item,
    `content`, read by chart_fields. None when it lacks a valid field (then it is not kept).
    """
    sent: BarFields = chart_fields(msg["content"])
    bar = _schwab_bar(
        sent["CHART_TIME_MILLIS"],
        sent["OPEN_PRICE"],
        sent["HIGH_PRICE"],
        sent["LOW_PRICE"],
        sent["CLOSE_PRICE"],
        sent["VOLUME"],
    )
    if bar is None:
        log.warning("streamed bar for %s lacks a valid field, not kept: %s", tk, msg)
        return None
    bar_store.keep_bar(tk, bar)  # what every live reader reads
    return tk


def _write_streamed_bars(msgs: list[tuple[str, Any]], now: datetime) -> None:
    """Write streamed bars and price histories, then tell the pages and build each ticker's levels.

    Each is (topic, message) as the bus published it, the message as the bus hands it over: a
    bar's topic is `bar1m.<key>` (a future's `futbar1m.<key>`), a price history's
    `pricehistory.<ticker>.<series>`. Everything
    that arrived together is written before the pages are told and any level is built (a
    minute's bars for the whole watchlist
    arrive together; a start's read-back is about 100,000 bars): then, for each ticker whose
    1-minute bars or candles were written, its pages are told once (BARS_PANELS, one hand-off to
    the pages' loop, live_ui.changed) and its price levels built for the market's session at `now`.
    """
    written: list[str] = []
    for topic, msg in msgs:
        try:
            tk = (
                _write_price_history(msg)
                if topic.startswith("pricehistory.")
                else _write_streamed_bar(ticker_storage_key(topic_key(topic)), msg)
            )
            if tk is not None:
                written.append(tk)
        except Exception as e:  # logged; the next bar is still written
            log.warning("%s not written: %s", topic, e, exc_info=True)
    for tk in dict.fromkeys(written):
        try:
            live_ui.changed(app.state, tk, *BARS_PANELS)
            # a price level is of the stock market's session: none is built of an index future,
            # whose bars a page that selects it charts
            if tk not in INDEX_FUTURES:
                _publish_price_levels(tk, now)
        except Exception as e:  # logged; the next ticker is still told and built
            log.warning(
                "pages of %s not told of its bars or its price levels not built: %s",
                tk,
                e,
                exc_info=True,
            )


def _bar_writer() -> None:
    """Run the bar writer, the one writer of the bars and candles in memory (state.bar_store).

    First what was queued before it started, the record a start reads back (_load_stored_bars,
    _load_stored_price_history), and then it says so (SERVICES.read_back), as a bank recovers its
    books from its journal before it opens; then every streamed bar and price history the capture
    daemon pushes, as it arrives, with those already waiting behind it. Ends at stop_bar_writer's
    None, once everything queued before it is written.
    """
    msgs = _waiting([])  # the record a start reads back, queued before the writer started
    while True:
        _write_streamed_bars(
            [m for m in msgs if m is not None], datetime.fromtimestamp(time_et.now(), ET)
        )
        SERVICES.read_back.set()  # the record read back is written: the levels may be built
        if None in msgs:
            return
        msgs = _waiting([streamed_bars.get()])


def _waiting(
    msgs: list[tuple[str, Any] | None],
) -> list[tuple[str, Any] | None]:
    """Return `msgs` with every message waiting behind them in the bar writer's queue."""
    while not streamed_bars.empty():
        msgs.append(streamed_bars.get_nowait())
    return msgs


def _none_to_read_back() -> threading.Event:
    """Return the read-back said written: no bar writer has started, so none is to come."""
    said = threading.Event()
    said.set()
    return said


@dataclass
class Services:
    """The program's services beside its pages (start_services and stop_services own them).

    The bar writer's thread, and the running levels loop's stop: its own for each start, so a
    stopped loop never takes a later start for its own; None while no loop runs. `read_back` is set
    once the bar writer has written the record a start read back, the levels loop's wait before
    its first levels: each writer's start its own, and set while no writer started, which has
    nothing to read back.
    """

    bar_writer: threading.Thread | None = None
    levels_stop: threading.Event | None = None
    #: the thread that records each forecast a page was sent (_keep_published); None with none
    calls_recorder: threading.Thread | None = None
    read_back: threading.Event = field(default_factory=_none_to_read_back)


#: the program's one Services
SERVICES = Services()


def start_bar_writer() -> None:
    """Start the bar writer's thread, and the event it sets once the record is read back."""
    SERVICES.read_back = threading.Event()  # set by this writer once it wrote the record read back
    SERVICES.bar_writer = threading.Thread(target=_bar_writer, name="bar-writer", daemon=True)
    SERVICES.bar_writer.start()


def stop_bar_writer(thread: threading.Thread | None = None) -> None:
    """Write every bar already queued, then end the bar writer.

    `thread` is a test's own writer; else the one started, which the stop lets go of, so a stop
    that finds none (never started, or stopped already) asks nothing.
    """
    if thread is None:
        thread, SERVICES.bar_writer = SERVICES.bar_writer, None
    if thread is None:
        return
    streamed_bars.put(None)
    thread.join(timeout=10.0)


# ─────────────────────────────────────────────────────────────────────────────
# FastAPI app
# ─────────────────────────────────────────────────────────────────────────────


def start_services() -> None:
    """Start the program's services beside its pages (capture.serve_console, the one start).

    The recorded market sessions first, so everything priced from here on has them (the daemon's
    answers then replace them); each ticker's price levels as last posted, shown at once; and the
    recorded 1-minute bars and price history, queued for the bar writer before it starts; then the
    bar writer, its own always-on service, never a side effect of rendering, which writes them
    first, its first build of each ticker's price levels replacing the posted ones; then the
    levels loop (the stored levels at startup, then the status line and the price levels; the
    chains arrive from the daemon, _on_chain), whose first levels wait for the record written.
    """
    _load_stored_sessions(canonical_db_path())
    _load_posted_price_levels(canonical_db_path())
    _load_stored_bars(canonical_db_path())
    _load_stored_price_history(canonical_db_path())
    _load_stored_matrix_record(canonical_db_path())
    start_bar_writer()
    start_terrain_loop()


def stop_services() -> None:
    """Stop the levels loop and the bar writer (it waits up to 10 s for the bars queued)."""
    stop_terrain_loop()
    stop_bar_writer()


@asynccontextmanager
async def _app_lifespan(_app: FastAPI) -> AsyncGenerator[None]:
    """Run the daemon's feed while the pages are served.

    The live feed from the capture daemon (the only Schwab client): every streamed equity quote
    and option greeks/OI/volume quote -> _on_stream_tick, which reprices a viewed ticker; every
    chain the daemon fetched -> _on_chain, which prices it. The model's process starts with it
    (push.confluence.CalcProcess), ahead of the first matrix a page asks for, the levels'
    (LEVELS), ahead of the first chain priced, and the stored captures' (READS).
    """
    MODEL.warm()
    LEVELS.warm()
    READS.warm()
    start_order_flow_stream(**FEED_CALLBACKS)
    yield
    # the program's one stop (capture.run) ends the pages with everything else
    stop_order_flow_stream()


app = FastAPI(title="Ed Console API", version="1.0", lifespan=_app_lifespan)
# every request and socket names the console's own host (live_ui.CONSOLE_NAMES), or is refused
# with 400 before any route: a page another site serves, its name pointed at this computer (DNS
# rebinding), reaches no route (docs/SOURCES.md starlette-trustedhost)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(live_ui.CONSOLE_NAMES))
#: the price server the page's socket serves while the program serves prices
#: (live_ui.serve_live_ui), None before and after
app.state.prices = None


class _RevalidateStaticFiles(StaticFiles):
    """The page's files, each sent with Cache-Control: no-cache.

    StaticFiles sends no Cache-Control, which leaves a browser to judge a file's freshness by a
    rule of its own, so after a change it may run a page file the program no longer serves without
    asking for it. `no-cache` has it ask on every load; the ETag and Last-Modified make an
    unchanged file a 304.
    """

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


static_dir = Path(APP_DIR) / "static"
static_dir.mkdir(exist_ok=True)
app.mount("/static", _RevalidateStaticFiles(directory=str(static_dir)), name="static")


# ─────────────────────────────────────────────────────────────────────────────
# ROUTES
# ─────────────────────────────────────────────────────────────────────────────

#: the scope control's words, one per calc.terrain_engine.SCOPES
SCOPE_LABELS = {"auto": "Auto", "wider": "Wider", "all": "All available"}


#: the page's price socket, on the program's own port (live_ui.page_socket)
app.add_api_websocket_route("/ws", live_ui.page_socket)


def _with_page_settings(html: str) -> str:
    """Tell the page its market-context symbols, strike-window scopes and streaming-state words.

    The market-context symbols it always asks for are live_push.MARKET_CONTEXT, each with its
    display name and whether it is the volatility index (live_push.VOLATILITY_INDEX), which the
    header draws first of them on every page and the Desk's Volatility card shows; the
    scopes its strike windows take are calc.terrain_engine.SCOPES, each with its word; each
    option level's name is the one list's (calc.terrain_engine.OPTION_LEVELS, AGENTS.md rule 17),
    by its key; the words for an expiry column's streaming state are STREAM_WORDS' column words
    (a cell's is its served tooltip); and the words for the states
    only the page can see, its own connection to the program and the viewer's expiry choice, are
    PAGE_WORDS. The commit the program runs (RUNNING_COMMIT) goes with them, so a page names the
    program whose scripts it holds (live_ui.of_another_build). A page without a setting's empty
    meta is refused, never served without it.
    """
    for name, value in (
        (
            "ed-market-context",
            [
                {"key": k, "display": display_symbol(k), "volatility": k == VOLATILITY_INDEX}
                for k in MARKET_CONTEXT
            ],
        ),
        ("ed-scopes", [{"key": s, "label": SCOPE_LABELS[s]} for s in SCOPES]),
        ("ed-level-names", dict(OPTION_LEVELS)),
        ("ed-stream-words", STREAM_WORDS["column"]),
        ("ed-page-words", PAGE_WORDS),
        ("ed-running-commit", RUNNING_COMMIT),
    ):
        empty = f'<meta name="{name}" content="" />'
        if empty not in html:
            raise ValueError(f"the page has no {empty}")
        html = html.replace(
            empty, f'<meta name="{name}" content="{html_escape(json.dumps(value))}" />', 1
        )
    return html


@app.get("/", response_class=HTMLResponse)
def root() -> HTMLResponse:
    """Serve the page with its settings."""
    # "/" is never cached: a cached page would run stale page code after an edit
    return HTMLResponse(
        content=_with_page_settings((static_dir / "index.html").read_text(encoding="utf-8")),
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
        },
    )


@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> Response:
    """Browsers request this automatically; without a route they log 404 (harmless but noisy)."""
    return Response(status_code=204)


# ── THE LEVELS (from the chains the capture daemon fetches) ──────────────────


def _gamma_surface_wanted(tk: str) -> bool:
    """Tell whether the ticker is viewed: the heatmap's REQUESTED state.

    Viewed: a page has the ticker selected on its socket (live_ui.selected), on any workspace,
    for as long as it stays open. Every watchlist ticker's chain is fetched and priced alike; a
    viewed one is repriced on its streamed ticks as well (_on_stream_tick).
    """
    return tk in live_ui.selected(app.state)


#: Per-ticker revision of PublishedLevels.gamma_surface, bumped on every publication and restamp
#: (the page redraws its table for a new one).
#: A ticker's first counts on from its time in milliseconds (`now`), so a page that drew a
#: publication of the console before a restart sees every publication of the new one as new.
_gamma_surface_seq: dict[str, int] = {}


def _next_gamma_surface_seq(tk: str, now: float) -> int:
    n = _gamma_surface_seq.get(tk, int(now * 1000)) + 1
    _gamma_surface_seq[tk] = n
    return n


_STREAM_STATE_ORDER = ("stale", "pending")
#: a cell's two legs, by their key in its contracts and in its stream state
_SIDES: tuple[Literal["call"], Literal["put"]] = ("call", "put")


def _stream_state_of(states: list[str]) -> str:
    """One stream state for a set of leg (or cell) states.

    Live when all are live, partial when some are, else the first of _STREAM_STATE_ORDER present,
    else unavailable.
    """
    if not states:
        return "unavailable"
    if all(s == "live" for s in states):
        return "live"
    if any(s in ("live", "partial") for s in states):
        return "partial"
    return next((o for o in _STREAM_STATE_ORDER if o in states), "unavailable")


def _leg_state(
    symbol: str,
    streamed: dict[str, Streamed],
    overlay_symbols: Collection[str],
    held_symbols: Collection[str],
) -> str:
    """One contract's stream state (_stamp_gamma_surface_cell_stream_state's four)."""
    if symbol in overlay_symbols:
        return "live"
    if symbol in streamed:
        return "stale"
    return "pending" if symbol in held_symbols else "unavailable"


def _stream_cell_title(state: str, at: float | None) -> str | None:
    """Return the tooltip for a cell that is not live.

    The served word and the time Schwab last sent its oldest leg, in Central Time. A live cell
    has no tooltip. No age: the stamp stands until the feed next changes (hours, after the
    close), and an age written at the stamp would be read long after it stopped being true.
    """
    if state == "live":
        return None
    word = STREAM_WORDS["cell"][state]  # every state's word is in the one list
    return word if at is None else f"{word} · {ct_label(at)}"


def _stamp_gamma_surface_cell_stream_state(
    grid: Sequence[ProjectedCell],
    expirations: list[SurfaceColumn],
    streamed: dict[str, Streamed],
    overlay_symbols: Collection[str],
    held_symbols: Collection[str],
) -> tuple[list[GridCell], dict[str, str]]:
    """Return a grid's cells with their per-leg (call/put) and per-cell STREAM state.

    With them, each expiry column's state from its cells' (the column header's status). It never
    touches a cell's computed value (project_gamma_surface is the one exposure computation); it
    says whether a streamed Schwab value backs it now.

    `streamed`: the streamed values of the contracts the daemon's latest beat holds of this
    ticker (order_flow.state.streamed_values); `overlay_symbols`: those the feed is delivering now
    (live_market_plane.live_symbols, the one live rule); `held_symbols`: every contract on that
    beat, ticked or not (live_market_plane.held_option_symbols). A missing beat is not live: those
    cells keep the last streamed value and are not live. Each leg carries the time Schwab last
    sent it (`at`), never an age: the stamp stands until the feed next changes.
      'live'         — the feed is delivering this symbol now.
      'stale'        — the symbol has streamed but the feed is not delivering it now.
      'pending'      — the daemon holds the symbol and no tick has landed yet.
      'unavailable'  — a symbol the daemon does not stream.

    Cell aggregate, over the legs that exist for this strike/expiry: live when all are live,
    partial when some are, else the first of stale > pending present, else unavailable. A strike
    the expiry does not list has no contract and so no state: its place in `stream` is None.
    """
    cells: list[GridCell] = []
    by_column: list[list[str]] = [[] for _ in expirations]  # each column's cell states
    for cell in grid:
        state_row: list[CellStream | None] = []
        # {call, put} for every column (_gamma_surface_cell_fields)
        for j, pair in enumerate(cell["contracts"]):
            legs: StreamLegs = {}
            leg_states: list[str] = []
            received: list[float] = []
            for side in _SIDES:
                syms = pair[side]
                if not syms:
                    continue
                states = [_leg_state(s, streamed, overlay_symbols, held_symbols) for s in syms]
                sent = (streamed[s].greeks_sent.newest_ts() for s in syms if s in streamed)
                times = [t for t in sent if t is not None]
                leg_state = _stream_state_of(states)
                leg_states.append(leg_state)
                received.extend(times)
                legs[side] = {
                    "symbols": syms,
                    "state": leg_state,
                    "at": min(times) if times else None,
                }
            if not leg_states:  # the expiry lists no contract at this strike: nothing streams
                state_row.append(None)
                continue
            state = _stream_state_of(leg_states)
            title = _stream_cell_title(state, min(received) if received else None)
            state_row.append({**legs, "state": state, "tooltip": title})
            by_column[j].append(state)
        cells.append({**cell, "stream": state_row})
    dates = [e["expirationDate"] for e in expirations]
    return cells, dict(zip(dates, map(_stream_state_of, by_column), strict=True))


#: The words for each streaming state (_stream_state_of): a heatmap cell's tooltip, served as its
#: tooltip (_stream_cell_title), and an expiry column's, served in the page (meta ed-stream-words)
STREAM_WORDS = {
    "cell": {
        "partial": "one side of this cell is streaming",
        "stale": "this cell has stopped streaming",
        "pending": "streaming requested, no update yet",
        "unavailable": "not streaming",
    },
    "column": {
        "live": "streaming",
        "partial": "partly streaming",
        "stale": "stopped streaming",
        "pending": "streaming requested",
        "unavailable": "not streaming",
    },
}

#: The words for the states only the page can see, its own connection to the program, served in
#: the page (meta ed-page-words): the page says them in this one wording and holds none of its
#: own (AGENTS.md rule 4). A ticker just asked for, its row on its way; the push silent; no row
#: yet for a symbol the page shows; "{name}" is the symbol's served display name. No symbol
#: chosen; the daemon's beat carrying no status; what the operator typed not a symbol's form
#: ("{typed}"); a watchlist change on its way, or its request failing before any answer
#: ("{ticker}", "{why}": the failure as the browser reports it). No expiry chosen: all of them,
#: in the selector and, short, in the context line; on the Chain view, the expiry the program
#: sends by default. Which expiries a value beside the choice covers: all of them, or the one
#: chosen ("{expiry}"). The header's second line showing the news, or an alert (the program's or
#: the page's own push down, or a page script that did not load). The expiry chosen not in the
#: surface, and what the viewer can do; no
#: strike chosen (the matrix, Strike Detail); the strikes panned away from the price
#: ("{strike}": the served centre strike). A panel the page has asked for and not yet received
#: (the chart's bars, "{name}" at "{tf}", its timeframe's label; the event queue's; any other, in
#: its place before its first answer), one whose answer has nothing to
#: draw, one the program could not produce
#: ("{what}": the panel's name; "{why}": the program's reason, as served), and one the page
#: could not draw. The page's own request answered with no JSON ("{status}": its HTTP status). The
#: viewer's own settings: the theme chosen and the one it resolves to ("{pref}", "{theme}"), and
#: the panel maximized or not.
PAGE_WORDS = {
    "waiting": "WAITING",
    "no_push_yet": "no push yet",
    "offline": "OFFLINE",
    "push_down": "live push down",
    "not_loaded": "a part of the page did not load: reload",
    "no_row_yet": "no price row yet",
    "no_row_yet_symbol": "no price row yet for this symbol",
    "waiting_stream": "waiting for the {name} stream",
    "choose_symbol": "CHOOSE A SYMBOL",
    "no_symbol": "NO SYMBOL",
    "no_contract": "NONE",
    "choose_contract": "Select a Call or Put contract in Chain.",
    "all_expiries": "All Expirations",
    "default_expiry": "Default Expiry",
    "scope_all_expiries": "all exp",
    "scope_expiry": "exp {expiry}",
    "line_news": "News",
    "line_alert": "Alert",
    "missing_expiry_hint": "not in this surface — choose another expiry, or All Expirations",
    "choose_strike": "Click a strike for its readings.",
    "panned_to": "Panned to {strike} · double-click the strikes to follow the price",
    "daemon_silent": "the capture daemon is not reporting",
    "session_no_status": "session unknown: the daemon sent no status",
    "session_push_down": "session unknown: the console push is down",
    "watchlist_empty": "Watchlist is empty — use + Add symbol below",
    "not_a_symbol": 'Not a valid symbol: "{typed}"',
    "checking": "Checking {ticker} with Schwab…",
    "not_added": "{ticker} is not added: {why}",
    "not_removed": "{ticker} is not removed: {why}",
    "loading": "LOADING",
    "loading_text": "loading…",
    "loading_chart": "Loading {name} · {tf}…",
    "loading_events": "Loading {name} events…",
    "unavailable": "UNAVAILABLE",
    "failed": "FAILED",
    "not_produced": "the program could not produce the {what}",
    "not_produced_why": "the program could not produce the {what}: {why}",
    "not_drawn": "the page could not draw the answer of {what}",
    "http_status": "HTTP {status}",
    "theme_title": "Theme: {pref} (resolved {theme})",
    "panel_maximize": "Maximize panel (Esc to restore)",
    "panel_restore": "Restore panel (Esc)",
}


def restamp_off_the_loop() -> None:
    """Take the daemon's beat (the feed's callback, on the event loop) to the pricing thread.

    There each beat takes the Recorder's answers for the level crosses it did not commit in
    their wait (_hold_answered_crosses), then restamps the surfaces. The surfaces are stamped
    where they are priced (chain_pricing), never on the event loop, whose one reader takes
    Schwab's stream (docs/DATA_FLOW.md §4). The restamp is at the instant it runs, as a pricing
    is (_price_waiting_chain): one that waited behind a pricing is judged by the beat of then,
    not by the time it was queued.
    """
    chain_pricing.submit(_on_beat).add_done_callback(_pricing_job_ended)


def _on_beat() -> None:
    """Run the daemon's beat on the pricing thread (restamp_off_the_loop)."""
    _hold_answered_crosses()
    restamp_open_surfaces(time_et.now())


def _pricing_job_ended(done: Future[None]) -> None:
    """Log a pricing-thread job (a beat's, a price's crosses) that ended on an error.

    With its traceback, which names the job; the next beat or price runs its own. A job the stop
    cancelled before it ran did not fail: Future.exception() raises CancelledError for it (Python's
    concurrent.futures), so it is read as cancelled first.
    """
    if not done.cancelled() and (e := done.exception()) is not None:
        log.warning("a job of the pricing thread failed: %s", e, exc_info=e)


#: the page's socket panels (PAGE_PANELS) read from the published levels and the live price
LEVELS_PANELS = (
    "vanna",
    "charm",
    "terrain",
    "strikes",
    "surface",
    "chain",
    "levels",
    "confluence",
    "contract",
    "option_book",
    "desk",
    "liquidity",
)


def _levels_changed(tk: str) -> None:
    """Tell the pages on `tk` (its key) that its levels changed: the socket sends them again."""
    live_ui.changed(app.state, tk, *LEVELS_PANELS)


def flow_changed(sym: str) -> None:
    """Tell the pages on `sym`'s ticker that its quote or book changed.

    `sym` is Schwab's symbol: the equity (FLOW_PANELS), or an option contract of a chain the
    console holds (OPTION_PANELS: an option's quote or book moves no equity panel).
    """
    tk = _tick_ticker(sym)
    if tk:
        live_ui.changed(app.state, tk, *(OPTION_PANELS if vendor_option_root(sym) else FLOW_PANELS))


def _surface_symbols(surface: GammaSurface) -> list[str]:
    """Return every contract a heatmap's cells name."""
    return [
        s
        for cell in surface["cells"]
        for pair in cell["contracts"]
        for s in pair["call"] + pair["put"]
    ]


def _stream_of(
    feed: lmp.FeedNow, tk: str, symbols: Collection[str], now: float
) -> tuple[dict[str, Streamed], set[str], set[str]]:
    """Return what a heatmap's cells are stamped from, read from one beat (`feed`) at `now`.

    Every contract of `symbols` with its last streamed values (streamed_values), those the feed
    delivers now (live_market_plane.live_symbols, the one live rule) and those the daemon holds
    (live_market_plane.held_option_symbols): the one reading of them, for the pricing and the
    beat's restamp alike, so a cell says one state whichever stamped it last.
    """
    streamed = streamed_values(symbols)
    live = lmp.live_symbols(feed, tk, streamed, "LEVELONE_OPTIONS", now)
    return streamed, live, set(lmp.held_option_symbols(symbols, now, feed))


def _feed_stamp_key(feed: lmp.FeedNow, symbols: frozenset[str], now: float) -> FeedStamp:
    """Return what a heatmap's stamp takes from one beat (`feed`) at `now`.

    That is whether Schwab's socket is open, which of the heatmap's `symbols` the daemon holds on
    LEVELONE_OPTIONS, and whether the option market is open.
    """
    socket_open = lmp.feed_up(feed)
    held: frozenset[str] = (
        feed.held_symbols.get("LEVELONE_OPTIONS", frozenset()) if socket_open else frozenset()
    )
    return (
        socket_open,
        held.intersection(symbols),
        options_open(datetime.fromtimestamp(now, ET)),
    )


def restamp_open_surfaces(now: float) -> None:
    """Mark every cached heatmap from the daemon's heartbeat at `now`, without repricing.

    The last streamed gamma stays. A contract is live by the one live rule on its ticker's own
    option market (live_market_plane.live_symbols): a socket that has closed, a contract the daemon
    no longer holds and an option market that has closed are not live. A surface is restamped,
    and the page told, only when that changes for its own contracts; one no page has asked is
    not built yet, and is stamped as it is built. It runs on the pricing thread, the one
    writer of the levels.
    """
    feed = lmp.feed_now(now)
    for tk, levels in level_store.every_published():
        if not levels.surface_built:  # no page has asked its heatmap: stamped as it is built
            continue
        surface, symbols = levels.gamma_surface, levels.surface_symbols
        if surface is None:  # this ticker's levels hold no surface (no price or no book)
            continue
        key = _feed_stamp_key(feed, symbols, now)
        if levels.surface.feed_stamp == key:
            continue
        streamed, live, held = _stream_of(feed, tk, symbols, now)
        cells, by_expiry = _stamp_gamma_surface_cell_stream_state(
            surface["cells"], surface["expirations"], streamed, live, held
        )
        stamped: GammaSurface = {
            **surface,
            "cells": cells,
            "stream_by_expiry": by_expiry,
            "surface_seq": _next_gamma_surface_seq(tk, now),
        }
        level_store.publish(tk, levels.restamped(HeatmapGrid(stamped, symbols, key)))
        _levels_changed(tk)


def _closed_since(now: datetime, product: str) -> datetime | None:
    """Return the ticker's last option close while its option market is closed at `now`.

    None while it is open: in its regular window, or in an option window Schwab sent before its
    market has closed that day (the pre-market, whose values are live). None
    too while Schwab's /markets answer for today is not held.
    """
    if option_market_open(now, product) is not False:
        return None
    closed = options_closed_at(now, product)
    if options_open(now) and (closed is None or et_date(closed) < et_date(now)):
        return None
    return closed


def _close_capture(tk: str, closed: datetime) -> list[StoredCapture] | None:
    """Return the ticker's stored close values, or None when none is stored.

    Its two newest market days' captures, when the newest was taken at or after `closed`.
    """
    stored = stored_captures(get_db().db_path, tk)
    return stored if stored and stored[0].chain_began_ts >= closed.timestamp() else None


def _priced_at(
    tk: str,
    chain_spot: tuple[float | None, float | None],
    kept: PublishedLevels | None,
    now: datetime,
) -> tuple[float | None, str, float | None]:
    """Return the price a publication of `tk`'s levels is computed at: (price, source, time).

    A chain's spot, a stored capture's or a delivered chain's: Schwab's LAST_PRICE when the
    chain was complete, with its trade time (SPOT_SOURCE_NONE when the daemon held no price,
    as a capture stored without one reads); for a streamed tick (`kept`: the levels it
    reprices), the live price, newer than any the levels hold, or the last one published while
    Schwab has sent this program none.
    """
    if kept is None:
        source = SPOT_SOURCE_NONE if chain_spot[0] is None else SPOT_SOURCE_PLANE
        return chain_spot[0], source, chain_spot[1]
    live = resolve_spot(tk, now=now.timestamp())
    return kept.priced_at if live[0] is None else live


class _Priced(NamedTuple):
    """A chain priced with each contract's newest values, and what the pricing read."""

    priced: list[OptionContract]
    #: what each contract took its newest values from (PublishedLevels.overlaid_from)
    sources: dict[str, OverlaySource]
    #: when each value newer than the chain's was sent (_price_chain_values)
    received: list[float]
    #: one read of the heartbeat, the streamed values, which of them are live, which are held
    feed: lmp.FeedNow
    streamed: dict[str, Streamed]
    feed_live: set[str]
    held: set[str]


def _price_chain_values(
    tk: str,
    chain: list[OptionContract],
    listed: Collection[str],
    window_open: bool,
    kept: PublishedLevels | None,
    now: datetime,
) -> _Priced:
    """Return `chain` priced: inside the window each contract's newest values; else as sent.

    The newest values are whichever of the stream's and its /quotes answer's Schwab timed newest,
    when newer than the chain's (overlay_sources); the close values are the chain as sent. A
    reprice (`kept`: the levels it
    reprices, of this same chain) keeps each contract whose source is the one it was priced from
    as it was priced. The cell stamp says whether that stream is live.
    """
    # one read of the heartbeat: pricing and the cell stamp share it
    feed = lmp.feed_now(now.timestamp())
    streamed, feed_live, held = _stream_of(feed, tk, listed, now.timestamp())
    sources: dict[str, OverlaySource] = (
        overlay_sources(listed, streamed, held, rest_quotes(listed)) if window_open else {}
    )
    priced = (
        overlay_newest(chain, sources, chain, {})
        if kept is None
        else overlay_newest(chain, sources, kept.priced_chain, kept.overlaid_from)
    )
    # Schwab's time on each value priced: the chain's contracts' and each source laid over them
    received = [
        ts
        for ts in (*(c.sent_at for c in chain), *(source_time(s) for s in sources.values()))
        if ts is not None
    ]
    return _Priced(priced, sources, received, feed, streamed, feed_live, held)


def _prior(
    tk: str,
    previous: PublishedLevels | None,
    kept: PublishedLevels | None,
    captures: list[StoredCapture] | None,
    fetched_ts: float,
) -> tuple[float | None, TerrainSnapshot | None]:
    """Return when the prior market day's close capture was taken, and its levels.

    Computed once per capture, for all readers (_prior_day). A ticker's stored captures not read
    yet hold no chain back: today's levels are published without the prior day's, and the
    captures are read beside the pricing, which then adds it (_read_captures).
    """
    stored = capture_store.held(tk) if captures is None else captures
    if stored is None:
        if kept is not None:  # asked for with its chain (below); what it holds stands
            return kept.prior_capture_ts, kept.prior_day
        capture_reads.submit(_read_captures, tk)
        return None, None
    capture = _prior_capture(stored, fetched_ts)
    if capture is None:
        return None, None
    if previous is not None and previous.prior_capture_ts == capture.chain_began_ts:
        return previous.prior_capture_ts, previous.prior_day
    return capture.chain_began_ts, _prior_day(tk, capture)


def _published_surface(
    p: _Priced,
    snap: TerrainSnapshot,
    seq: int,
    now: datetime,
) -> HeatmapGrid:
    """Return the gamma surface of the priced chain (`snap`'s books), its cells stamped.

    With it, every contract its cells name (_surface_symbols), read once here, and the beat
    its stamp is from (the pricing's, `p`); `seq` is the publication's revision. Run when a
    page first asks the publication's heatmap (PublishedLevels.surface), where its panel's
    frame is built (panel_frames), never as the levels are published: the matrix reads no
    grid. It writes nothing: the pricing thread stays the one writer of the levels.
    """
    projected = project_gamma_surface(p.priced, snap.exposure_books)
    cells, by_expiry = _stamp_gamma_surface_cell_stream_state(
        projected["cells"], projected["expirations"], p.streamed, p.feed_live, p.held
    )
    surface: GammaSurface = {
        "expirations": projected["expirations"],
        "strikes": projected["strikes"],
        "cells": cells,
        "no_expiry": projected["no_expiry"],
        "gex_left_out": projected["gex_left_out"],
        "dex_left_out": projected["dex_left_out"],
        "stream_by_expiry": by_expiry,
        "surface_seq": seq,
    }
    symbols = frozenset(_surface_symbols(surface))
    # a later beat that differs from this one restamps it (restamp_open_surfaces)
    return HeatmapGrid(surface, symbols, _feed_stamp_key(p.feed, symbols, now.timestamp()))


def _publish_levels(
    tk: str,
    chain: list[OptionContract] | None = None,
    fetched_ts: float | None = None,
    *,
    chain_spot: tuple[float | None, float | None] = (None, None),
    captures: list[StoredCapture] | None = None,
    now: datetime,
) -> TerrainSnapshot | None:
    """Produce a ticker's levels, per-strike rows and gamma-surface grid: THE producer of them.

    Prices the chain once (_price_chain_values) and publishes all three together, so every screen
    shows one computation, the grid built from it when a page first asks the heatmap
    (_published_surface); called only on the one pricing thread (_price_chain). A delivered chain
    comes with its spot (`chain_spot`: Schwab's LAST_PRICE when it was complete, and its trade
    time; (None, None) with none); a tick passes no chain, and the kept one is repriced at the
    live price with every value received since. `captures` (startup and a closed market, DATA_FLOW
    decision 7): the two newest market days' stored captures; the newest is priced at its own
    chain spot and time (or its option close, once past), and the prior market day's is the
    prior day's levels (_prior). `now`: this publication's instant; a chain that is not a capture
    is valued then, or at the option close once passed. Once the market has closed, the levels
    last published stand, their spot with them; with none (a start after the close), the close
    values (the first chain begun at or after the close, as Schwab sent it, a 0 included) stand
    until the next open. None: no chain.
    """
    previous = published_levels(tk)
    product = option_close_product(tk)
    closed = _closed_since(now, product)
    if closed is not None:
        # its market has closed: the last values computed while it was open stand, with their
        # time, until its next session; nothing is priced after the close
        if previous is not None:
            return previous.snap
        # nothing held from the session (a start after the close): Schwab's close values, a
        # contract settled at the close valued with no time left
        captures = captures or _close_capture(tk, closed)
    capture = captures[0] if captures else None
    if capture is not None:
        chain, fetched_ts = capture.capture_contracts, capture.chain_began_ts
        chain_spot = capture.chain_spot, capture.chain_spot_ts
    # the levels a tick reprices (no chain passed in); None when a chain is priced
    kept = None
    if chain is None or fetched_ts is None:
        if previous is None or not previous.sent_chain:
            return None
        kept, chain, fetched_ts = previous, previous.sent_chain, previous.computed_ts_utc
    begun = datetime.fromtimestamp(fetched_ts, ET)
    valued_at = valuation_instant(begun if capture is not None else now, product)
    priced_at = _priced_at(tk, chain_spot, kept, now)
    spot = priced_at[0]
    # the ticker's contracts are the ones Schwab listed in its newest chain
    listed = {c.symbol: c for c in chain if c.symbol} if kept is None else kept.contracts_by_symbol
    p = _price_chain_values(tk, chain, listed, closed is None, kept, now)
    snap = LEVELS.run_on(compute_terrain, tk, p.priced, spot, now=valued_at, sessions=sessions())
    prior_capture_ts, prior = _prior(tk, previous, kept, captures, fetched_ts)
    # the heatmap grid of this pricing, built when a page first asks it (PublishedLevels.surface)
    surface_maker = (
        partial(_published_surface, p, snap, _next_gamma_surface_seq(tk, now.timestamp()), now)
        if spot is not None and snap.exposure_books
        else None
    )
    last_total_gamma = previous and previous.total_gamma
    if p.received:
        levels_ts: float | None = max(p.received)
        total_gamma = total_gamma_record(last_total_gamma, snap, levels_ts)
    elif not chain:  # Schwab answered with no contract: no value, so no time of Schwab's ("-");
        # no strike is known, so Gamma Total's record stands as it was
        levels_ts, total_gamma = None, last_total_gamma or TotalGammaRecord()
    else:  # values with no time of Schwab's: the levels cannot be dated
        log.warning("%s levels not published: no value priced carries a time of Schwab's", tk)
        return previous and previous.snap
    levels = PublishedLevels(
        snap=snap,
        computed_ts_utc=fetched_ts,
        levels_ts_utc=levels_ts,
        chain_basis=capture.completeness_basis if capture is not None else CAPTURE_BASIS,
        priced_at=priced_at,
        surface_maker=surface_maker,
        # every ticker keeps its chain and what builds its heatmap: one put on screen shows at once
        sent_chain=chain,
        priced_chain=p.priced,
        overlaid_from=p.sources,
        contracts_by_symbol=listed,
        prior_day=prior,
        prior_capture_ts=prior_capture_ts,
        total_gamma=total_gamma,
    )
    level_store.publish(tk, levels)
    if (move := levels.total_gamma.move) is not (previous and previous.total_gamma.move):
        _record_total_gamma_move(tk, move, spot)
    _levels_changed(tk)
    if kept is None:
        live_ui.changed(app.state, tk, *CHAIN_PANELS)
    return snap


def _record_total_gamma_move(tk: str, move: TotalGammaMove | None, spot: float | None) -> None:
    """Hand each book of a new Gamma Total move to the Recorder, a row each (total_gamma_moves).

    At the levels' time, with the price they were computed at: the record of what the screen
    showed (operator, message 579). With no Recorder running it is logged, not recorded.
    """
    if move is None:
        return
    daemon = FEED.daemon
    if daemon is None or daemon.writer is None:
        log.warning("Gamma Total move of %s not recorded: no Recorder runs: %s", tk, move)
        return
    for change in move.changes:
        daemon.writer.total_gamma(
            {
                "levels_ts_utc": move.levels_ts_utc,
                "ticker": tk,
                "book": change.book,
                "absolute_gamma_strike_before": change.absolute_gamma_strike_before,
                "absolute_gamma_strike_after": change.absolute_gamma_strike_after,
                "LAST_PRICE": spot,
            }
        )


#: the levels whose crossing by the price is recorded, each under its name in the one list
#: (OPTION_LEVELS): Gamma Flip, where the regime changes; Gamma Call and Gamma Put, the range the
#: industry reads; and Gamma Total (docs/DATA_FLOW.md, level crosses)
CROSS_LEVELS = tuple(
    level
    for level in OPTION_LEVELS
    if level[0] in ("gamma_flip", "call_wall", "put_wall", "absolute_gamma_strike")
)


#: ticker -> the live price at its last streamed equity quote: the price before the next one (a
#: cross needs both, and the price row holds only the newest); read and written on the event loop
_last_tick_spot: dict[str, float | None] = {}


def _level_crosses_at(
    published: TerrainSnapshot, before: float | None, spot: float | None
) -> list[tuple[float, str, str]]:
    """(level value, level name, direction) for each `published` level the price crossed.

    Going from `before` to `spot` (terrain_read.crossed).
    """
    return [
        (getattr(published, k), name, side)
        for k, name in CROSS_LEVELS
        if (side := crossed(getattr(published, k), before, spot)) is not None
    ]


#: how long the pricing thread waits for the Recorder to commit a price's crosses (store first),
#: as the chain sweep waits for a capture's (chain_sweep.CAPTURE_WAIT_SEC)
CROSS_WAIT_SEC = 10.0


@dataclass(frozen=True, eq=False)
class _Crosses:
    """A price's level crosses handed to the Recorder (_log_level_crosses), with its answer."""

    ticker: str
    LAST_PRICE: float  # Schwab's LAST_PRICE, the price that crossed
    found_crosses: list[tuple[float, str, str]]  # as _level_crosses_at found them, for the log
    cross_events: list[LevelCrossEvent]
    stored_first: StoredFirst  # told once the Recorder commits them (CaptureWriter.store_crosses)


#: the prices' level crosses the Recorder did not commit in CROSS_WAIT_SEC, oldest first, kept
#: until it answers (_hold_answered_crosses); read and written on the pricing thread alone
_crosses_unanswered: list[_Crosses] = []


def _log_level_crosses(
    tk: str, spot: float, crosses: list[tuple[float, str, str]], now: float
) -> None:
    """Store the crosses _level_crosses_at found, hold them for live readers, tell the open pages.

    Every cross is stored as it happened, by the Recorder, the database's one writer, before it
    is held (store first: CaptureWriter.store_crosses). Runs on the pricing thread. Crosses the
    Recorder did not commit in CROSS_WAIT_SEC (held while the database refuses writes, and
    written once it takes them) are logged and kept until it answers (_hold_answered_crosses);
    refused, they are logged and not held.
    """
    events = [
        LevelCrossEvent(
            ticker=tk,
            ts_utc=now,
            level_name=name,
            level_value=value,
            direction=side,
            LAST_PRICE=spot,
        )
        for value, name, side in crosses
    ]
    daemon = FEED.daemon
    if daemon is None or daemon.writer is None:
        log.warning("level crosses of %s at %s not stored: no Recorder runs", tk, spot)
        return
    msg = {"ticker": tk, "ts_utc": now, "crosses": [asdict(e) for e in events]}
    handed = _Crosses(tk, spot, crosses, events, daemon.writer.store_crosses(msg))
    outcome = handed.stored_first.outcome(CROSS_WAIT_SEC)
    if outcome == CAPTURE_HELD:
        log.warning(
            "level crosses of %s at %s not committed by the Recorder in %g s: kept until it "
            "answers, shown once it commits them: %s",
            tk,
            spot,
            CROSS_WAIT_SEC,
            crosses,
        )
        _crosses_unanswered.append(handed)
    elif outcome == CAPTURE_STORED:
        _hold_crosses(handed)
    else:
        log.warning("level crosses of %s at %s not stored (%s): %s", tk, spot, outcome, crosses)


def _hold_crosses(handed: _Crosses) -> None:
    """Hold a price's crosses the Recorder committed for the live readers; tell the open pages."""
    ids = cross_ids(handed.stored_first)
    cross_store.add(
        handed.ticker,
        [StoredCross(**asdict(e), cross_id=i) for e, i in zip(handed.cross_events, ids)],
    )
    _levels_changed(handed.ticker)


def _hold_answered_crosses() -> None:
    """Take the Recorder's answer for each price's crosses not committed in their wait.

    On the pricing thread, at each of the daemon's beats (restamp_off_the_loop). Committed, they
    are held as crosses committed in their wait are (_hold_crosses); refused, none is held. Each
    answer is logged. Those still unanswered stay kept: a Recorder that died answers none of
    them, and the console's next start reads what was written.
    """
    for handed in list(_crosses_unanswered):
        outcome = handed.stored_first.outcome()
        if outcome == CAPTURE_HELD:
            continue
        _crosses_unanswered.remove(handed)
        log.warning(
            "level crosses of %s at %s %s by the Recorder after their wait: %s",
            handed.ticker,
            handed.LAST_PRICE,
            outcome,
            handed.found_crosses,
        )
        if outcome == CAPTURE_STORED:
            _hold_crosses(handed)


def _tick_ticker(sym: str) -> str | None:
    """Return the cached ticker a streamed symbol moves.

    The equity itself, or an option contract's underlying.
    """
    if not vendor_option_root(sym):
        return ticker_storage_key(sym)
    return level_store.listing_ticker(sym)


def _on_stream_tick(sym: str) -> None:
    """Take one tick of `sym`.

    Called by the live feed, on the event loop, for every streamed equity quote, every option
    quote carrying Greeks or volume, and every contract of a /quotes answer. An equity quote
    checks the ticker's levels for a cross at the live price (stored off the event loop); a
    ticker a page shows (_gamma_surface_wanted) is queued for a reprice with every value Schwab
    has sent, at most once a second (_reprice_from_tick; one waits per ticker, so the reprice
    that runs takes the newest). A ticker no page
    shows is priced by each chain the daemon delivers, and repriced when a page selects it
    (ticker_selected). Returns at once.
    """
    tk = _tick_ticker(sym)
    if tk and not vendor_option_root(sym):
        spot, _source, traded = resolve_spot(tk, now=time_et.now())
        before, _last_tick_spot[tk] = _last_tick_spot.get(tk), spot
        published = published_levels(tk)
        # a cross needs the price before and now (terrain_read.crossed); it happened at the
        # trade Schwab timed (TRADE_TIME_MILLIS), never at our clock (operator, message 586)
        if (
            published is not None
            and spot is not None
            and (crosses := _level_crosses_at(published.snap, before, spot))
        ):
            if traded is None:
                log.warning("%s crossed %s with no trade time from Schwab: not stored", tk, crosses)
            else:
                chain_pricing.submit(
                    _log_level_crosses,
                    tk,
                    spot,
                    crosses,
                    traded,
                ).add_done_callback(_pricing_job_ended)
    if tk and _gamma_surface_wanted(tk):
        _reprice_from_tick(tk)


#: the least time between two reprices a ticker's ticks queue (the operator's setting)
REPRICE_EVERY_SEC = 1.0
#: ticker -> when its ticks last queued a reprice (time_et.elapsed), and the one timer that
#: queues the next for a tick that came sooner
_repriced_at: dict[str, float] = {}
_reprice_timers: dict[str, threading.Timer] = {}
_reprice_lock = threading.Lock()


def _reprice_from_tick(tk: str) -> None:
    """Queue a reprice of `tk` for a tick of it, at most one each REPRICE_EVERY_SEC.

    A tick that comes that long after the last one queued does so at once. One that comes
    sooner starts the ticker's one timer for the rest of that time, so the newest values Schwab
    sent are priced when it ends and no tick is left unpriced.
    """
    with _reprice_lock:
        now = time_et.elapsed()
        wait = _repriced_at[tk] + REPRICE_EVERY_SEC - now if tk in _repriced_at else 0.0
        if wait > 0:
            if tk not in _reprice_timers:
                _arm_reprice(tk, wait)
            return
        _repriced_at[tk] = now
    _wait_to_price(tk, REPRICE)


def _arm_reprice(tk: str, wait: float) -> None:
    """Start `tk`'s one timer for `wait` seconds (the caller holds _reprice_lock).

    Its handler is the entry point that reads the clock as it wakes (AGENTS.md rule 11), and
    _reprice_due takes the time.
    """
    timer = threading.Timer(wait, lambda: _reprice_due(tk, time_et.elapsed()))
    timer.daemon = True
    _reprice_timers[tk] = timer
    timer.start()


def _reprice_due(tk: str, now: float) -> None:
    """Queue the reprice a tick of `tk` waited for, woken at `now`, while a page still shows it.

    Windows counts a timed wait in clock ticks, so the timer can wake a fraction of a millisecond
    before its second by time_et.elapsed (Microsoft, Sleep: "the wait can be anywhere between one
    and two ticks"); woken before it, the timer waits out the rest.
    """
    with _reprice_lock:
        if tk not in _reprice_timers:  # dropped by the stop
            return
        left = _repriced_at[tk] + REPRICE_EVERY_SEC - now
        if left > 0:
            _arm_reprice(tk, left)
            return
        del _reprice_timers[tk]
        _repriced_at[tk] = now
    if _gamma_surface_wanted(tk):
        _wait_to_price(tk, REPRICE)


def ticker_selected(tk: str) -> None:
    """Queue a reprice of `tk` (its key), which a page has just selected (live_ui)."""
    _wait_to_price(tk, REPRICE)


#: the levels' own process (push.confluence.CalcProcess): each chain's terrain is computed
#: there, one job a time, asked on the one pricing thread, which waits for it
LEVELS = CalcProcess()
#: prices every ticker's levels, off the event loop, one at a time
chain_pricing = ThreadPoolExecutor(max_workers=1, thread_name_prefix="chain-pricing")
#: builds every panel's frame, off the event loop, one at a time, behind no pricing (measured
#: 2026-12-28: in the pricing's queue a matrix frame waited 8 to 15 s for its turn behind
#: pricings of 4 to 5 s; the stream's reader kept up beside three busy threads at twice the
#: 2026-12-24 open's rate)
panel_frames = ThreadPoolExecutor(max_workers=1, thread_name_prefix="panel-frames")
#: the process the stored captures are read in at a start, and the one thread that waits for it.
#: Measured 2026-12-30: a day's capture is 4.0 s of decoding for SPY and 6.4 s for $SPX, two
#: days of each watchlist ticker, which every other thread waited beside, and each ticker's first
#: levels behind: 59 s from the console's start to SPY's, its chain of today in hand
READS = CalcProcess()
capture_reads = ThreadPoolExecutor(max_workers=1, thread_name_prefix="capture-reads")


def stored_captures(db_path: Path | str, ticker: str) -> list[StoredCapture]:
    """Return the ticker's captures (state.capture_store), its stored ones read in READS."""

    def read(path: Path | str, tk: str, days: int) -> list[StoredCapture]:
        return READS.run(last_capture_per_day, path, tk, days)

    return capture_store.captures(db_path, ticker, read)


def _read_captures(tk: str) -> None:
    """Read `tk`'s stored captures, then add the prior day's levels to its published ones.

    On the thread of their own (capture_reads); a read that fails is asked again at the ticker's
    next chain (_prior).
    """
    try:
        if stored_captures(get_db().db_path, tk):
            chain_pricing.submit(_add_prior_day, tk).result()
    except Exception as e:  # logged; the ticker's next chain asks again
        log.warning("the prior day's levels of %s failed: %s", tk, e, exc_info=True)


def _add_prior_day(tk: str) -> None:
    """Publish `tk`'s levels again with the prior day's, on the pricing thread, their one writer.

    Nothing of today's is priced again, so the market may be open or closed.
    """
    levels = published_levels(tk)
    if levels is None:
        return
    taken, prior = _prior(tk, levels, None, None, levels.computed_ts_utc)
    level_store.publish(tk, replace(levels, prior_capture_ts=taken, prior_day=prior))
    _levels_changed(tk)
    live_ui.changed(app.state, tk, *CHAIN_PANELS)


def stop_pricing() -> None:
    """End the levels' pricing, the panels' frames and the processes at the program's stop.

    Once its Recorder has ended. The job running ends; each still queued is cancelled. A pool
    never shut down runs every job queued before the interpreter exits
    (concurrent.futures.thread), and after the Recorder has ended one records nothing and no
    page shows it, so a backlog only held the stop.
    """
    chain_pricing.shutdown(wait=False, cancel_futures=True)
    panel_frames.shutdown(wait=False, cancel_futures=True)
    capture_reads.shutdown(wait=False, cancel_futures=True)
    MODEL.stop()
    LEVELS.stop()
    READS.stop()


#: what waits to be priced for a ticker: a chain the daemon DELIVERED, the ticker's STORED
#: captures (startup, for a ticker the daemon has not delivered yet), or a REPRICE of its held
#: chain (a page selecting the ticker, or a streamed tick of it or of one of its contracts while
#: a page shows it)
DELIVERED, STORED, REPRICE = "delivered", "stored", "reprice"
#: ticker -> (what, contracts, a chain's fetched time, the chain's spot): at most
#: one per ticker however far
#: pricing falls behind; a delivered chain replaces what waits, and whatever waits already prices
#: the newest ticks. Every pricing runs on the one pricing thread, so each ticker's chains are
#: priced in the order they were fetched.
_chains_waiting: dict[
    str,
    tuple[str, list[OptionContract] | None, float | None, tuple[float | None, float | None]],
] = {}
_chains_waiting_lock = threading.Lock()
#: the tickers the daemon has delivered a chain for since the console started: their stored
#: capture is older and is not priced as the book, unless it holds the close values
#: (_publish_levels)
_chains_delivered: set[str] = set()


def _on_chain(
    ticker: str,
    contracts: list[OptionContract] | None,
    ts: float,
    reason: str | None,
    spot: tuple[float | None, float | None] | None,
    capture: bool,
) -> None:
    """Take one chain: the feed's chain callback (streaming.assemble_chain_part), on the event loop.

    A whole chain the daemon fetched is priced on a pricing thread at its one spot (spot, trade
    time); a chain it could not deliver keeps the ticker's last levels, which then say why no
    newer chain came. A chain the sweep stored as its window's capture is kept as one
    (state.capture_store), in the shape the stored rows read back (its contracts are in expiry
    order already: the sweep asks the expiries ascending, option_contract.listed_expiries).
    """
    tk = ticker_storage_key(ticker)
    # a whole chain carries its spot (assemble_chain_part); one not delivered carries neither
    if contracts is None or spot is None:
        level_store.chain_failed(tk, f"chain fetch failed ({reason})")
        return
    if capture:
        capture_store.keep(tk, StoredCapture.taken(ts, spot, contracts))
    _wait_to_price(tk, DELIVERED, contracts, ts, spot)


def _wait_to_price(
    tk: str,
    what: str,
    contracts: list[OptionContract] | None = None,
    ts: float | None = None,
    spot: tuple[float | None, float | None] = (None, None),
) -> bool:
    """Queue a ticker's pricing (DELIVERED, STORED or REPRICE) for the pricing thread.

    A delivered chain replaces whatever waits for the ticker; anything else waits only for a
    ticker with nothing waiting, and stored captures only for one with nothing delivered.
    Returns whether it was queued.
    """
    with _chains_waiting_lock:
        held = _chains_waiting.get(tk)
        if what != DELIVERED and (held is not None or (what == STORED and tk in _chains_delivered)):
            return False
        if what == DELIVERED:
            _chains_delivered.add(tk)
        _chains_waiting[tk] = (what, contracts, ts, spot)
    if held is None:
        chain_pricing.submit(_price_waiting_chain)
    return True


def _price_waiting_chain() -> None:
    """Price one waiting ticker, every ticker the same.

    The longest waiting, a stored capture after every delivered chain. A reprice takes its turn
    behind the stored captures queued before it: a viewed ticker's ticks queue one again during
    each of its pricings. Nothing, once the stop dropped what waited (stop_terrain_loop).
    """
    with _chains_waiting_lock:
        if not _chains_waiting:
            return
        waiting = list(_chains_waiting)
        delivered = any(what == DELIVERED for what, *_ in _chains_waiting.values())
        tk = next(t for t in waiting if not (delivered and _chains_waiting[t][0] == STORED))
        what, contracts, ts, spot = _chains_waiting.pop(tk)
    _price_chain(tk, what, contracts, ts, spot, datetime.fromtimestamp(time_et.now(), ET))


def _price_chain(
    tk: str,
    what: str,
    contracts: list[OptionContract] | None,
    fetched_ts: float | None,
    spot: tuple[float | None, float | None],
    now: datetime,
) -> None:
    """Price a ticker's levels through THE producer of them (_publish_levels), at `now`.

    From a newly fetched chain, with the chain's own fetch time as its as-of (an older streamed
    value never overrides it); from the held chain with the newest values Schwab sent, the
    stream's and a /quotes answer's (REPRICE; the levels' time is the newest of them,
    levels_ts_utc); or from the ticker's newest stored captures (STORED, DATA_FLOW decision 7).
    Every pricing is at the job's own instant, so the daemon's newest beat is a beat of that
    instant and its contracts are judged by it.
    """
    if what == REPRICE:  # the held chain: the ticker's reason stays the chain's own
        try:
            _publish_levels(tk, now=now)
        except Exception as e:  # logged; the next tick or chain reprices
            log.warning("levels reprice failed for %s: %s", tk, e, exc_info=True)
        return
    try:
        if what == STORED:
            captures = stored_captures(get_db().db_path, tk)
            if captures:
                _publish_levels(tk, captures=captures, now=now)
            return
        # the chain as the sweep read it, once (chain_sweep.chain_messages)
        _publish_levels(tk, contracts, fetched_ts, chain_spot=spot, now=now)
        level_store.chain_priced(tk)
    except Exception as e:  # kept as the ticker's reason, and logged
        level_store.chain_failed(tk, f"pricing the chain failed: {type(e).__name__}: {e}")
        log.warning("pricing the chain of %s failed: %s", tk, e, exc_info=True)


#: what the console takes from the daemon's bus (start_order_flow_stream, at startup): each
#: streamed tick, each chain the daemon fetched, and each beat of the daemon's status, the last
#: restamped on the pricing thread
FEED_CALLBACKS: dict[str, Callable[..., None]] = {
    "on_tick_callback": _on_stream_tick,
    "on_chain_callback": _on_chain,
    "on_feed_callback": restamp_off_the_loop,
    "on_flow_callback": flow_changed,
}


STATUS_EVERY_SEC = 60.0
#: the window's chains part before a round is timed: by whether the daemon's beat is current
_CHAINS_UNTIMED = {
    True: "chains: the daemon's first round is running",
    False: "chains: NOT REPORTED (no current daemon heartbeat)",
}
#: the window's daemon-link part: by whether the daemon's beat is current
_DAEMON_LINK = {True: "daemon link: connected", False: "daemon link: NOT CONNECTED"}


def _record_state(st: lmp.Beat | None) -> str:
    """Return the Recorder's own line, as the daemon's heartbeat carries it (WriterStatus.line).

    Its rows are counted once committed, and what it holds unwritten is its backlog; no live
    read of the database (AGENTS.md rule 6).
    """
    if st is None or st["writer"] is None:
        return "record: NOT REPORTED"
    return f"record: {st['writer']['line']}"


def _status_line(now: float) -> str:
    """One line for the console window: is each part working at `now`, from its own check."""
    st = lmp.daemon_status(now)
    watchlist = lmp.watchlist()
    if st is None and watchlist is not None:
        prices = f"last watchlist: {len(watchlist)} tickers (daemon not reporting)"
    elif watchlist is not None:  # live as the price row says it (AGENTS.md rule 3)
        live = sum(1 for tk in watchlist if price_row(tk, now)["feed_live"])
        prices = f"live prices: {live} of {len(watchlist)} watchlist tickers"
    else:  # no list has arrived: the list is unknown
        prices = "live prices: WATCHLIST UNKNOWN (no current daemon heartbeat)"
    as_of = [
        levels.levels_ts_utc
        for _, levels in level_store.every_published()
        if levels.levels_ts_utc is not None  # a chain of no contract has no time of Schwab's
    ]
    newest = ct_label(max(as_of)) if as_of else "none"
    round_sec = None if st is None else st["chain_round_sec"]
    chains = (
        _CHAINS_UNTIMED[st is not None]
        if round_sec is None
        else f"chains: the daemon's last round of the watchlist took {fixed_text(round_sec, 0)} s"
    )
    return " | ".join(
        [
            "alive",
            f"session {session_label(datetime.fromtimestamp(now, ET))}",
            _DAEMON_LINK[st is not None],
            "Schwab socket: "
            + ("open" if st is not None and st["schwab_socket_open"] else "NOT OPEN"),
            prices,
            f"levels: {len(as_of)} tickers, newest as of {newest}",
            _record_state(st),
            chains,
        ]
    )


#: while the console waits at its start, what it waits for is logged this often, with how long
WAITING_LOG_EVERY_SEC = 5.0


def _wait_for(what: str, ready: Callable[[], bool], stop: threading.Event) -> None:
    """Wait until `ready()` or `stop`, logging what for and for how long.

    `ready()` is read every half second (no event announces it); the stop ends the wait at once.
    Then log how long it took once ready.
    """
    started = time_et.elapsed()
    next_log = started
    while not stop.is_set() and not ready():
        if time_et.elapsed() >= next_log:
            log.info("waiting for %s (%.0f s so far)", what, time_et.elapsed() - started)
            next_log += WAITING_LOG_EVERY_SEC
        stop.wait(0.5)
    if ready():
        log.info("done waiting for %s after %.1f s", what, time_et.elapsed() - started)


def refresh_not_live_pages(now: float) -> None:
    """Tell each open page whose ticker's levels are not live at `now` to read them again.

    The published levels' verdict is levels_state's; the page reads its levels again, so their
    not-live age (terrain_staleness) keeps counting while nothing new arrives: the close values
    after the ticker's own option close. The levels loop calls it every STATUS_EVERY_SEC; a page
    whose levels are live is told by each new chain instead. The price's own age needs no read:
    the price row carries it on every beat.
    """
    for tk in live_ui.selected(app.state):
        levels, verdict = terrain_cache_get(tk, now)
        if levels is not None and verdict["levels_state"] != lmp.LIVE:
            _levels_changed(tk)


def _terrain_loop(stop: threading.Event, status_every: float = STATUS_EVERY_SEC) -> None:
    """Run the levels loop until `stop`: the stored levels, then the status every `status_every`.

    Once the daemon has said what the watchlist is, the stored levels are queued behind the
    delivered chains (_load_stored_levels), and the price levels come once the bar writer has
    written the record the start read back (SERVICES.read_back); then every
    `status_every` seconds the status line is logged, each open page whose levels are not live is
    told to read them again (refresh_not_live_pages), the price levels of a new session or a new
    ticker are published, and last the matrix's record is kept (_keep_matrix_records).
    The loop waits for each status itself, and the stop ends that wait at once. The chains, and the
    bars each ticker's price levels are built from, arrive from the daemon (_on_chain,
    _bar_writer). A start step that fails is logged with its error and tried again at each
    status until it succeeds; the status goes on meanwhile.
    """
    _wait_for(
        "the capture daemon's heartbeat (it says what the watchlist is)",
        lambda: lmp.watchlist() is not None,
        stop,
    )
    watchlist = lmp.watchlist()
    if watchlist is None:  # the stop came first: the daemon never said what the watchlist is
        return
    ready = _levels_ready(watchlist, stop)
    clock = time_et.now
    while not stop.wait(status_every):
        try:
            now = clock()
            log.info(_status_line(now))
            refresh_not_live_pages(now)
            watchlist = lmp.watchlist()
            if watchlist is not None and not ready:
                ready = _levels_ready(watchlist, stop)
            elif watchlist is not None:
                _publish_missing_price_levels(watchlist, datetime.fromtimestamp(now, ET))
                _count_holds(watchlist, datetime.fromtimestamp(now, ET))
            _keep_matrix_records(clock)
        except Exception as e:  # the status line says it failed, never silence
            log.warning("levels loop: %s: %s", type(e).__name__, e, exc_info=True)
    log.info("Terrain loop stopped")


def _levels_ready(watchlist: list[str], stop: threading.Event) -> bool:
    """Run the levels loop's start: True once it has run, False when a step failed (logged).

    The stored crosses and levels of `watchlist` (the stored chains priced at once: their levels
    read no bar), then, once the bar writer has written the record the start read back, the
    price levels of each ticker that has none, so none is built before its recorded bars and
    candles are held.
    """
    try:
        cross_store.load(watchlist)
        queued = _load_stored_levels(watchlist)
        _wait_for(
            "the record read back, written by the bar writer", SERVICES.read_back.is_set, stop
        )
        started = datetime.fromtimestamp(time_et.now(), ET)
        _publish_missing_price_levels(watchlist, started)
        _count_holds(watchlist, started)
    except Exception as e:  # logged; the loop's next status tries its start again
        log.warning(
            "levels loop: its start failed, tried again at the next status: %s: %s",
            type(e).__name__,
            e,
            exc_info=True,
        )
        return False
    log.info(
        "Ready: the stored levels of %d of %d watchlist tickers are queued to price (session: %s); "
        "the daemon's chains price them from here.",
        queued,
        len(watchlist),
        session_label(started),
    )
    return True


def _load_stored_sessions(path: Path) -> None:
    """Schwab's /markets answers as the daemon recorded them in the stream database at `path`.

    Each date's newest answer alone, the one held (record_markets keeps an answer by its date, the
    date it was asked for; the daemon asks every date again each ET day, so the record holds
    hundreds of a date), found through the table's index by date and receipt time; held before a
    stored chain is priced, on the sessions of its expiries. No database or table yet, as at the
    first start before the daemon's, is no answer held. A database that cannot be read, or a row
    that cannot be taken, stops the console's start with its error.
    """
    rows = stored_rows(
        path,
        "stream_markets_raw",
        "SELECT market_hours FROM stream_markets_raw AS m WHERE status_code = 200 AND ts_recv = "
        "(SELECT MAX(ts_recv) FROM stream_markets_raw WHERE market_date = m.market_date AND "
        "status_code = 200) ORDER BY market_date",
    )
    for (answer,) in rows:
        record_markets(json.loads(answer))
    log.info("Recorded market answers held: %d", len(rows))


def _load_posted_price_levels(path: Path) -> int:
    """Each ticker's price levels as last posted, the Recorder's posted_price_levels at `path`.

    Each held for its own session (state.price_level_store.hold_posted), so it is shown, with its
    time, only while that is the market's session (a Monday start never shows Friday's as
    Monday's), until the bar writer's first build from the bars replaces it, as a bank opens on
    each account's posted balance and reconciles it with its journal. No database or table yet is
    none posted; one that cannot be read stops the start with its error. A row whose snapshot is
    not of the shape this program reads (posted by an earlier one) is logged and not held: its
    levels show once built from the bars. Returns how many were held.
    """
    rows = stored_rows(
        path,
        "posted_price_levels",
        "SELECT ticker, posted_snapshot FROM posted_price_levels ORDER BY ticker",
    )
    held = 0
    for ticker, posted in rows:
        try:
            snap = snapshot_from_posted(decode_json_blob(posted))
        except (KeyError, TypeError, ValueError) as e:  # a shape another program posted
            log.warning(
                "posted price levels of %s not held, shown once built from the bars: %s",
                ticker,
                e,
                exc_info=True,
            )
            continue
        hold_posted(ticker, snap)
        held += 1
    log.info("Posted price levels held: %d of %d", held, len(rows))
    return held


def _load_stored_bars(path: Path) -> int:
    """Schwab's CHART_EQUITY bars as the daemon recorded them in the stream database at `path`.

    The bars the record holds, the archive's (stream_archive) within STORED_BARS_SEC of its
    newest and then the live table's, in the order received, each read as the stream's
    (stream_spine.chart_fields) and queued for the bar writer, which keeps it as it keeps a
    streamed bar (_write_streamed_bar): Schwab's 1-minute history, which reaches back about 48
    days, then adds only the minutes not held, and the hold rates count the sessions the record
    holds before it (HOLD_WINDOW_SESSIONS). Queued before the writer starts, so they are written
    first. No database or table yet is no bar; one that cannot be read stops the start with its
    error. Returns how many were queued.
    """
    archived = unarchived(
        block
        for (block,) in stored_rows(
            path,
            "stream_archive",
            "SELECT archive_block FROM stream_archive WHERE archived_table = 'stream_bars_raw' "
            "AND last_ts_recv >= (SELECT MAX(last_ts_recv) FROM stream_archive "
            "WHERE archived_table = 'stream_bars_raw') - ? ORDER BY first_ts_recv, rowid",
            STORED_BARS_SEC,
        )
    )
    live = stored_rows(  # the table's columns, as the archive keeps each row (_archive_part)
        path,
        "stream_bars_raw",
        "SELECT ts_recv, key, content, timestamp FROM stream_bars_raw ORDER BY ts_recv, rowid",
    )
    for _ts_recv, key, content, _timestamp in [*archived, *live]:
        streamed_bars.put((f"bar1m.{key}", {"content": json.loads(content)}))
    log.info("Recorded 1-minute bars queued: %d", len(archived) + len(live))
    return len(archived) + len(live)


def _load_stored_price_history(path: Path) -> int:
    """Schwab's newest /pricehistory answer of each ticker's series, as the daemon recorded it.

    Each series' newest answer in the stream database at `path` (stream_pricehistory_raw, the
    whole answer), queued for the bar writer as the daemon pushes it, behind the recorded bars, so
    it is taken as a pushed one is (_write_price_history): the daily candles the prior day's levels
    read are held from the start, as the 1-minute bars are, until the daemon's answer replaces
    them. No database or table yet is no answer; one that cannot be read stops the start with its
    error. Each series is taken by itself, so they are read in the order of the table's index by
    ticker, series and receipt time: only the newest answers are read from the table, and none is
    sorted. Returns how many were queued.
    """
    rows = stored_rows(
        path,
        "stream_pricehistory_raw",
        "SELECT ticker, history_series, pricehistory FROM stream_pricehistory_raw AS p WHERE "
        "ts_recv = (SELECT MAX(ts_recv) FROM stream_pricehistory_raw WHERE ticker = p.ticker AND "
        "history_series = p.history_series) ORDER BY ticker, history_series",
    )
    for ticker, series, answer in rows:
        streamed_bars.put(
            (
                f"pricehistory.{ticker}.{series}",
                PriceHistory(ticker=ticker, history_series=series, pricehistory=json.loads(answer)),
            )
        )
    log.info("Recorded price history answers queued: %d", len(rows))
    return len(rows)


def _load_stored_matrix_record(path: Path) -> None:
    """Hold the Confluence matrix's record as the Recorder kept it in the database at `path`.

    Each ticker's marked sessions, oldest first (matrix_days, in the order of its index by ticker
    and session), the calls of the newest ET date that holds one (in the order of its index by
    date, ticker and time; which of them are held is matrix_record_store.add_call's rule
    alone, and only the calls it could keep are read out for it: a minute's first, the first
    after the closing calls begin (calc.matrix_report.closing_from) and a ticker's newest):
    the session the report card shows and, while it is not over, goes on with; then how
    many calls each session made and in how many quarter hours
    (matrix_calls, each call's time read in its index alone). No database or table yet is none
    held.
    """
    marked = stored_rows(
        path,
        "matrix_days",
        "SELECT ticker, day_mark FROM matrix_days ORDER BY ticker, call_et_date",
    )
    for tk, day in marked:
        matrix_record_store.add_day(tk, decode_json_blob(day))
    newest = stored_rows(path, "matrix_calls", "SELECT max(call_et_date) FROM matrix_calls")
    said = stored_rows(
        path,
        "matrix_calls",
        "SELECT ticker, call_ts, call_sheet FROM matrix_calls WHERE call_et_date = ? "
        "ORDER BY ticker, call_ts",
        *(day for (day,) in newest),
    )
    for tk, group in groupby(said, key=itemgetter(0)):
        rows = list(group)
        begins = closing_from(decode_json_blob(rows[0][2]))
        slots = [(call_ts > begins, call_ts // MINUTE_SEC) for _tk, call_ts, _sheet in rows]
        for at, (_tk, _call_ts, sheet) in enumerate(rows):
            if at == 0 or slots[at] != slots[at - 1] or at + 1 == len(rows):
                matrix_record_store.add_call(tk, newest[0][0], decode_json_blob(sheet))
    made: Counter[tuple[str, str]] = Counter()
    quarters: dict[tuple[str, str], set[float]] = defaultdict(set)
    for tk, call_et_date, call_ts in stored_rows(
        path, "matrix_calls", "SELECT ticker, call_et_date, call_ts FROM matrix_calls"
    ):
        made[tk, call_et_date] += 1
        quarters[tk, call_et_date].add(quarter_of(call_ts))
    for (tk, call_et_date), count in made.items():
        matrix_record_store.hold_calls_made(tk, call_et_date, count)
        matrix_record_store.hold_quarters_called(tk, call_et_date, len(quarters[tk, call_et_date]))
    log.info("Matrix record held: %d marked sessions, %d calls", len(marked), len(said))


def _keep_matrix_records(clock: Callable[[], float]) -> None:
    """Keep the matrix's record of every ticker (_keep_matrix_record), each on its own.

    `clock`: the one clock, read at each ticker's own turn. One reading for the whole list
    stamped a later ticker's call seconds before its price was read (measured 2026-12-24: 1.1
    to 4.1 s), so its 15 minutes began before its starting price.

    The levels loop's last step, every STATUS_EVERY_SEC, on the loop's thread alone and never
    the pricing thread: a failure here cannot reach a ticker's levels. Every ticker whose
    levels are published (a call is made of those alone) and every ticker a session of calls
    is held for (its session is marked though its levels are gone). A ticker's failure is
    logged, the next ticker's record is still kept, and the next status keeps the failed one
    again.
    """
    published = [tk for tk, _levels in level_store.every_published()]
    for tk in dict.fromkeys([*matrix_record_store.tickers(), *published]):
        try:
            _keep_matrix_record(tk, clock)
        except Exception as e:  # logged; the next ticker's record is still kept
            log.warning("matrix record of %s not kept: %s", tk, e, exc_info=True)


def _keep_matrix_record(tk: str, clock: Callable[[], float]) -> None:
    """Mark `tk`'s newest session of calls once it is over, and record this quarter hour's call.

    The session held is marked before a call of a newer one takes its place. In the regular
    session Schwab answered for the ET date then, the first status of each quarter hour from
    the open is a call: what the matrix says then (push.report_card.call_sheet), held once the
    Recorder has committed it (_committed). With nothing said then (no matrix, no live price
    or no live levels) the next status of the quarter hour makes the call. `clock` is read for
    the mark, and again as the call is made: the call's time is the instant its price is read,
    whatever the mark and the Recorder's answer took.
    """
    _hold_call(tk, lambda: None)  # a call the Recorder had not answered stored
    _mark_matrix_day(tk, datetime.fromtimestamp(clock(), ET))
    _hold_call(tk, lambda: _call_due(tk, datetime.fromtimestamp(clock(), ET)))


def _call_due(tk: str, now: datetime) -> tuple[str, CallSheet] | None:
    """Return (the ET date, the call) of `tk` when `now`'s quarter hour has none yet; else None."""
    session = push_report_card.regular_session(now)
    if session is None:
        return None
    today, opened, _closed = session
    begun = opened.timestamp()
    quarter = begun + NEAR_SEC * ((now.timestamp() - begun) // NEAR_SEC)
    held_date, sheets = matrix_record_store.calls(tk)
    if held_date == today and sheets[-1]["call_ts"] >= quarter:
        return None
    sheet = push_report_card.call_sheet(tk, now, RUNNING_COMMIT)
    return None if sheet is None else (today, sheet)


def _hold_call(
    tk: str, make: Callable[[], tuple[str, CallSheet] | None]
) -> tuple[str, CallSheet] | None:
    """Hold `tk`'s call for the report card once the Recorder has committed it (_committed).

    Returns the call held, None with none. The levels loop's quarter hour's call; no call
    is held while another thread holds one (_calls_lock: the record's, _hold_published).
    """
    with _calls_lock:
        said = _committed(
            _calls_handed,
            tk,
            make,
            lambda _said: f"call of {tk}",
            lambda writer, said: _store_call(writer, tk, said, first_view=True, matrix_answer=None),
        )
        if said is not None:
            matrix_record_store.add_call(tk, *said)
            live_ui.changed(app.state, tk, "report_card")
        return said


def _store_call(
    writer: CaptureWriter,
    tk: str,
    said: tuple[str, CallSheet],
    *,
    first_view: bool,
    matrix_answer: MatrixAnswer | None,
) -> StoredFirst:
    """Hand `tk`'s call (its ET date, the call) to the Recorder; its answer, told at its commit.

    The first view's is a row of matrix_calls, the report card's; a picked expiry's a row of
    matrix_view_calls, beside it: a session's scores are of one expiry. `matrix_answer`: the
    answer a page was sent, kept whole with the call; None for the quarter hour's, which no
    page was sent.
    """
    message: MatrixCallMessage = {
        "call_ts": said[1]["call_ts"],
        "call_et_date": said[0],
        "ticker": tk,
        "call_sheet": said[1],
        "matrix_answer": matrix_answer,
    }
    if first_view:
        return writer.store_matrix_call(message)
    return writer.store_matrix_view_call(message)


#: a call a page was sent, on its way to the record: (the ticker, (its ET date, the call),
#: the answer sent, whether it is of the first view, the Recorder's answer for it: None until
#: one takes it)
type _Published = tuple[str, tuple[str, CallSheet], MatrixAnswer, bool, StoredFirst | None]


def _keep_published(stop: threading.Event) -> None:
    """Record each forecast a page was sent, in the order sent, until `stop` (its own thread).

    The newest answer sent of a ticker's view waits for a newer one before its call is made
    (push.report_card.answers_due): until one is said NEWEST_WAITS_SEC after it, or none is
    sent for that long. Every forecast that waits is handed to the Recorder before any is
    waited for, so one
    commit of its takes them all: handed one at a time, each waited for a commit of its own
    (CaptureWriter's batch, 0.25 s), four a second at most, and 800 sent in 105 s were 107 s
    behind (measured 2026-12-27). Those the Recorder has not committed stay waiting
    (_published_waiting), in order, and are asked for again: at once while it commits, then
    after RECORD_WAITS_SEC's waits, the last of them from then on, so an outage is one line
    of the log each 30 s. The forecasts sent meanwhile join them at each pass, none dropped:
    they wait as the Recorder's own messages wait for a database that refuses writes. At the
    stop every forecast not yet handed is handed to the Recorder, which writes what it holds
    before it ends (CaptureWriter._thread): the pages have stopped, so none is sent after
    (stop_terrain_loop waits for this thread).
    """
    tried = 0
    newest: list[push_report_card.Sent] = []
    while not stop.is_set():
        held = _published_waiting[:]
        taken = push_report_card.every_sent(
            0.0 if held else push_report_card.NEWEST_WAITS_SEC if newest else 1.0
        )
        followed, last, newest = push_report_card.answers_due(
            newest + taken, every=not held and not taken
        )
        waiting = held + _published(followed, followed=True) + _published(last)
        _published_waiting[:] = _hold_published(_handed(waiting))
        tried = tried + 1 if len(_published_waiting) == len(waiting) and waiting else 0
        if tried and stop.wait(RECORD_WAITS_SEC[min(tried, len(RECORD_WAITS_SEC)) - 1]):
            break
    followed, last, _none = push_report_card.answers_due(
        newest + push_report_card.every_sent(0.0), every=True
    )
    _published_waiting[:] = _handed(
        _published_waiting[:] + _published(followed, followed=True) + _published(last)
    )


def _published(sent: list[push_report_card.Sent], *, followed: bool = False) -> list[_Published]:
    """Return the calls the answers `sent` to a page are, each as issued, none handed yet.

    `followed`: each was followed by a newer answer of its view (push.report_card.answers_due).
    A failure is that call's alone, logged; the next is still recorded.
    """
    calls: list[_Published] = []
    for tk, now, answer, read, first_view, closes in sent:
        try:
            sheet = push_report_card.call_of(
                tk, now, answer, read, RUNNING_COMMIT, closes, followed=followed
            )
        except Exception as e:  # logged; the next forecast is still recorded
            log.warning("matrix call of %s not recorded: %s", tk, e, exc_info=True)
            push_report_card.not_recorded(tk, "its record failed")
            continue
        if sheet is None:
            push_report_card.not_recorded(tk, "it said nothing")
            continue
        calls.append((tk, (et_date(now).isoformat(), sheet), answer, first_view, None))
    return calls


def _handed(waiting: list[_Published]) -> list[_Published]:
    """Return `waiting` with each call the Recorder does not hold handed to it.

    One no Recorder has taken yet, and one it lost or could not record (handed again as it
    was issued, never made anew); one kept as sent in stream_write_failures is recorded.
    With no Recorder, or a dead writer, none is handed: the next pass hands them.
    """
    writer = (
        _matrix_recorder(lambda n: f"{n} calls a page was sent", len(waiting)) if waiting else None
    )
    if writer is None:
        return waiting
    out: list[_Published] = []
    for tk, said, answer, first_view, stored in waiting:
        lost = (
            stored is not None and stored.outcome() == CAPTURE_REFUSED and not kept_as_sent(stored)
        )
        if stored is None or lost:
            stored = _store_call(writer, tk, said, first_view=first_view, matrix_answer=answer)
        out.append((tk, said, answer, first_view, stored))
    return out


def _hold_published(waiting: list[_Published]) -> list[_Published]:
    """Hold each call of `waiting` the Recorder has committed; return those it has not, in order.

    Store first, in the order said: the first is waited for CROSS_WAIT_SEC and the rest are
    read as they stand (one commit takes them all), and the first not committed ends the
    pass, so no later call is held before it. The first view's is held for the report card;
    a row the database refused, kept as sent in stream_write_failures, is recorded and said.
    """
    with _calls_lock:
        for at, (tk, said, _answer, first_view, stored) in enumerate(waiting):
            outcome = (
                CAPTURE_HELD if stored is None else stored.outcome(0.0 if at else CROSS_WAIT_SEC)
            )
            if outcome != CAPTURE_STORED and (stored is None or not kept_as_sent(stored)):
                if at == 0:
                    log.warning("matrix call of %s %s by the Recorder: kept as issued", tk, outcome)
                return waiting[at:]
            if outcome != CAPTURE_STORED:
                log.warning(
                    "matrix call of %s refused as a row, kept as sent in stream_write_failures", tk
                )
            if first_view:
                matrix_record_store.add_call(tk, *said)
                live_ui.changed(app.state, tk, "report_card")
    return []


#: the waits before the calls the Recorder did not take are asked for again (_keep_published):
#: 1 s, doubled to 30 s, as a request Schwab did not answer waits (AGENTS.md rule 19)
RECORD_WAITS_SEC = (1.0, 2.0, 4.0, 8.0, 16.0, 30.0)


#: calls are held for the report card by one thread at a time (_hold_call, _hold_published)
_calls_lock = threading.Lock()
#: each ticker's quarter hour's call (its ET date, the call) and marked session (when marked,
#: the mark) the Recorder has not answered stored, each with that answer (told once it commits
#: it), kept until it is (_committed): the levels loop's thread's alone
_calls_handed: dict[str, tuple[tuple[str, CallSheet], StoredFirst]] = {}
#: the calls a page was sent that the Recorder has not committed, oldest first: the record's
#: thread's (_keep_published), read by the levels loop's (_marked)
_published_waiting: list[_Published] = []
_days_handed: dict[str, tuple[tuple[float, DayMark], StoredFirst]] = {}


def _committed[T](
    handed: dict[str, tuple[T, StoredFirst]],
    tk: str,
    make: Callable[[], T | None],
    said: Callable[[T], str],
    hand: Callable[[CaptureWriter, T], StoredFirst],
) -> T | None:
    """Return `tk`'s record of the matrix once the Recorder has committed it; None until then.

    Store first, as a price's crosses are (_log_level_crosses): the record `make` returns is
    handed to the Recorder (`hand`) and held by the caller only once it is in the database,
    so the card never shows a call or a mark the record does not hold (operator 2026-12-26).
    One the Recorder has not committed in CROSS_WAIT_SEC (the database refuses writes) is
    kept in `handed` and read again at each status, with no wait; one it lost or could not
    record is handed again as it was issued, never made anew; while one is kept no other is
    made. A row the database refused, kept as sent in stream_write_failures, is recorded: it
    is held, and said. With no Recorder, or a dead writer (it would count the message
    unrecorded), nothing new is handed: the next status makes it again.
    """
    waiting = handed.get(tk)
    # lost or not recorded by the Recorder; one kept as sent is recorded, never handed again
    lost = (
        waiting is not None
        and waiting[1].outcome() == CAPTURE_REFUSED
        and not kept_as_sent(waiting[1])
    )
    asked = waiting is None or lost
    if waiting is None or lost:
        made = make() if waiting is None else waiting[0]
        writer = None if made is None else _matrix_recorder(said, made)
        if made is None or writer is None:
            return None
        waiting = (made, hand(writer, made))
        handed[tk] = waiting
    record, answer = waiting
    outcome = answer.outcome(CROSS_WAIT_SEC if asked else 0.0)
    if outcome != CAPTURE_STORED and not kept_as_sent(answer):
        log.warning(
            "matrix %s %s by the Recorder: kept as issued, asked again at the next status",
            said(record),
            outcome,
        )
        return None
    if outcome != CAPTURE_STORED:
        log.warning(
            "matrix %s refused as a row, kept as sent in stream_write_failures",
            said(record),
        )
    del handed[tk]
    return record


def _matrix_recorder[T](said: Callable[[T], str], record: T) -> CaptureWriter | None:
    """Return the Recorder's writer for the matrix's `record`; None, logged, when none can.

    None while no Recorder runs or its writer is dead (it would count the message
    unrecorded); `said`: the record in the log's words.
    """
    daemon = FEED.daemon
    writer = None if daemon is None else daemon.writer
    if writer is None or writer.state == WRITER_DEAD:
        log.warning("matrix %s not made: no Recorder runs to record it", said(record))
        return None
    return writer


def _position_record(tk: str, day: DayMark, now: datetime) -> None:
    """Keep in a session's mark `day` what it records of the dealers' position.

    Only on the session's own ET date, with its chain published: later its trades are no
    longer held and its open interest has moved. `position_marks`: each strike the day's trades
    moved, with that morning's open interest, for the next morning's check. `position_check`:
    the marks of the session before, when Schwab's hours say no session lies between, against
    this session's open interest (calc.dealer_position.position_check). `measured_marks`,
    `estimated_marks`, `measured_check`, `estimated_check`: the same of each part of the day's
    signed volume alone (calc.dealer_position.part_changes), said on the report card.
    """
    published = published_levels(tk)
    call_et_date = day["call_et_date"]
    if published is None or time_et.et_date(now).isoformat() != call_et_date:
        return
    chain = published.priced_chain
    traded = traded_today([c.symbol for c in chain if c.symbol], call_et_date)
    day["position_marks"] = position_marks(chain, position_changes(chain, traded))
    before = matrix_record_store.days(tk)
    if (
        before
        and "position_marks" in before[-1]
        and time_et.no_session_between(before[-1]["call_et_date"], call_et_date)
    ):
        day["position_check"] = position_check(before[-1]["position_marks"], chain)
    # each part of the day's signed volume alone, marked and checked the same way
    measured, estimated = part_changes(chain, traded)
    day["measured_marks"] = position_marks(chain, measured)
    day["estimated_marks"] = position_marks(chain, estimated)
    if before and time_et.no_session_between(before[-1]["call_et_date"], call_et_date):
        if "measured_marks" in before[-1]:
            day["measured_check"] = position_check(before[-1]["measured_marks"], chain)
        if "estimated_marks" in before[-1]:
            day["estimated_check"] = position_check(before[-1]["estimated_marks"], chain)


def _fund_record(tk: str, day: DayMark, now: datetime) -> None:
    """Keep in a session's mark `day` what it records of the ticker's leveraged funds.

    Only on the session's own ET date (push.confluence.fund_record): the check of the
    session before, when Schwab's hours say no session lies between, and today's funds with
    Schwab's change on the day, for the next morning's check.
    """
    call_et_date = day["call_et_date"]
    if time_et.et_date(now).isoformat() != call_et_date:
        return
    before = matrix_record_store.days(tk)
    if before and time_et.no_session_between(before[-1]["call_et_date"], call_et_date):
        fund_record(tk, day, before[-1], now)
    else:
        fund_record(tk, day, None, now)


def _mark_matrix_day(tk: str, now: datetime) -> None:
    """Mark `tk`'s newest session of calls once it is over: its row of the record, once.

    Its calls against the ticker's 1-minute bars of that session (calc.matrix_report.day_mark),
    the dealers' position's record (_position_record), the funds' (_fund_record) and the
    official close's (push.report_card.close_record), held once the Recorder has committed it
    (_committed).
    """
    marked = _committed(
        _days_handed,
        tk,
        lambda: _day_due(tk, now),
        lambda marked: f"session {marked[1]['call_et_date']} of {tk}",
        lambda writer, marked: writer.store_matrix_day(
            {
                "call_et_date": marked[1]["call_et_date"],
                "ticker": tk,
                "marked_ts": marked[0],
                "day_mark": marked[1],
            }
        ),
    )
    if marked is not None:
        matrix_record_store.add_day(tk, marked[1])
        live_ui.changed(app.state, tk, "report_card", "confluence")


def _day_due(tk: str, now: datetime) -> tuple[float, DayMark] | None:
    """Return (`now`, the mark) of `tk`'s newest session of calls once it is over; else None.

    None while the session is not over, Schwab's hours for it are not held, it is marked
    already, or a call of it is still with the Recorder (_calls_handed, _published_waiting):
    the mark reads the calls held.
    """
    call_et_date, sheets = matrix_record_store.calls(tk)
    held = None if call_et_date is None else time_et.session(call_et_date)
    hours = None if held is None else session_hours(held.regular_hours, now.timestamp())
    with_recorder = tk in _calls_handed or any(
        waits[0] == tk and waits[3] for waits in _published_waiting[:]
    )
    if call_et_date is None or hours is None or with_recorder:
        return None
    if any(day["call_et_date"] == call_et_date for day in matrix_record_store.days(tk)):
        return None
    day = day_mark(
        call_et_date,
        sheets,
        bar_store.bars_from(tk, hours.opened),
        hours,
        day_trades(tk, call_et_date),
        reads_followed(tk, call_et_date),
    )
    if day is None:
        return None
    _position_record(tk, day, now)
    _fund_record(tk, day, now)
    before = matrix_record_store.days(tk)
    push_report_card.close_record(tk, day, before[-1] if before else None)
    return now.timestamp(), day


def _load_stored_levels(watchlist: list[str]) -> int:
    """At startup, each watchlist ticker's newest full chain capture is priced once.

    DATA_FLOW decision 7, so a restart, a weekend or the close shows the last reading with its
    time: queued for the pricing thread behind every delivered chain (_wait_to_price), never for a
    ticker the daemon already delivered a chain for. Returns how many tickers were queued.
    """
    return sum(_wait_to_price(tk, STORED) for tk in watchlist)


def start_terrain_loop() -> None:
    """Start the levels thread (start_services), with its own stop."""
    if SERVICES.levels_stop is not None:
        return
    SERVICES.levels_stop = stop = threading.Event()
    threading.Thread(target=_terrain_loop, args=(stop,), name="terrain-loop", daemon=True).start()
    SERVICES.calls_recorder = threading.Thread(
        target=_keep_published, args=(stop,), name="matrix-calls", daemon=True
    )
    SERVICES.calls_recorder.start()


def stop_terrain_loop() -> None:
    """Stop the levels thread, and drop every pricing that waits (_chains_waiting).

    The program is stopping: what waits would be priced for pages that are closing, and the
    program's exit waits for the pricing thread, so only the pricing already running finishes.
    The chains stay stored and are priced at the next start (_load_stored_levels). The loop ends
    at once, in whatever wait it is.
    """
    stop, SERVICES.levels_stop = SERVICES.levels_stop, None
    if stop is not None:  # None: no loop was started
        stop.set()
    recording, SERVICES.calls_recorder = SERVICES.calls_recorder, None
    if recording is not None:  # it hands the Recorder every forecast a page was sent, then ends
        recording.join(timeout=CROSS_WAIT_SEC + RECORD_WAITS_SEC[0])
    with _reprice_lock:  # a timer that fires after this queues nothing (_reprice_due)
        for timer in _reprice_timers.values():
            timer.cancel()
        _reprice_timers.clear()
    with _chains_waiting_lock:
        _chains_waiting.clear()


# ── Per-strike gamma and volume bars for the histogram panel ─────────────────
# Today's per-strike dealer gamma and traded volume, plus the previous market day's last chain
# capture (the day-over-day migration), of every expiry and of each listed expiry.
# Read-only, no Schwab call. Bar heights use the same exposure math as the levels.
def _prior_capture(captures: list[StoredCapture], chain_ts: float) -> StoredCapture | None:
    """Return the previous market day's close capture before the day of the chain's.

    Of the ticker's two newest market days' captures (newest first): on a closed market today's
    rows ARE the newest capture, so the day before is the chain's day's, not the wall clock's
    (which picks that same capture and compares it with itself). None with none captured.
    """
    chain_day = et_date(float(chain_ts)).isoformat()
    return next((c for c in captures if c.et_date < chain_day), None)


def _prior_day(tk: str, prior: StoredCapture) -> TerrainSnapshot | None:
    """Return the levels of the prior day's close capture (_prior_capture).

    The one producer (compute_terrain) on that capture, at its own spot and time: its per-strike
    rows, its walls and flip. None for a capture stored without its spot: it has no levels.
    """
    if prior.chain_spot is None:
        return None
    return LEVELS.run(
        compute_terrain,
        tk,
        prior.capture_contracts,
        prior.chain_spot,
        now=datetime.fromtimestamp(prior.chain_began_ts, ET),
        sessions=sessions(),
    )


def _legs(legs: tuple[float, float] | None, total: float | None) -> CallPutTotal | None:
    """Return a cell's call/put pair and the strike's total; None when not known.

    The total is its one reader's (strike_total_oi, strike_total_volume), never added again here.
    """
    if legs is None or total is None:
        return None
    return {"call": legs[0], "put": legs[1], "total": total}


def _gamma_surface_cell_fields(
    bucket: Bucket | None, contracts: CellContracts
) -> tuple[
    float | None,
    float | None,
    float | None,
    CallPutTotal | None,
    CallPutTotal | None,
    CellContracts,
]:
    """ONE (strike, expiry) cell's gex/dex/vanna/oi/volume/contracts fields from its bucket.

    The bucket is its exposure bucket, Schwab's values and the book's computed values exact; a
    value not known is None (no
    contract listed there, or Schwab sent nothing for it). Returns (gex, dex, vanna, oi, volume,
    contracts).
    """
    if bucket is None:
        return None, None, None, None, None, contracts
    return (
        bucket_metric(bucket, "net_gex_1pct"),
        bucket_metric(bucket, "net_dex_dollars"),
        bucket_metric(bucket, "net_vanna"),
        _legs(strike_oi_legs(bucket), strike_total_oi(bucket)),
        _legs(strike_volume_legs(bucket), strike_total_volume(bucket)),
        contracts,
    )


def project_gamma_surface(
    chain: list[OptionContract], books: dict[ExpiryKey, Book]
) -> ProjectedSurface:
    """Shape the strike × expiry grid the gamma heatmap draws from `books`.

    `books` are the exposure_books compute_terrain priced `chain` into, so every cell is the
    number the levels and per-strike rows were computed from. No exposure math here. A contract
    with a missing or malformed expiry is counted, never given a column.
    """
    per_expiry = {e: expiry_book(books, e) for e in {exp for exp, _dte in books if exp is not None}}
    strike_set = {float(k) for ex in per_expiry.values() for k in ex}
    expiries = sorted(per_expiry)
    strikes = sorted(strike_set)
    # every vendor OSI symbol behind each cell's call and put, so the browser can ask the stream
    # for exactly the contracts it is showing: two can share a side ($SPX's AM-settled monthly
    # and SPXW's PM contract on a third Friday), and a side no contract is listed on names none
    legs_at: dict[tuple[str, float], CellContracts] = {
        (e, k): {"call": [], "put": []} for e in expiries for k in strikes
    }
    no_expiry = 0
    for c in chain:
        if c.expirationDate not in per_expiry:
            no_expiry += 1
            continue
        cell = None if c.strikePrice is None else legs_at.get((c.expirationDate, c.strikePrice))
        if c.symbol and c.putCall is not None and cell is not None:
            (cell["call"] if c.putCall.lower() == "call" else cell["put"]).append(str(c.symbol))
    # each column's DTE as the levels read it (expiry_days): None where its contracts disagree
    days = expiry_days(books)
    expirations: list[SurfaceColumn] = [
        {"expirationDate": e, "daysToExpiration": None if (d := days[e]) is None else int(d)}
        for e in expiries
    ]
    # Each cell carries every measure its bucket already holds -- GEX, DEX, vanna (call - put,
    # the dealer convention of calc.math_exposure_core._finish_bucket), OI and volume -- so one grid
    # serves every heatmap measure; a measure with no value is None (_gamma_surface_cell_fields).
    cells: list[ProjectedCell] = []
    for k in strikes:
        row: list[float | None]
        dex_row: list[float | None]
        vanna_row: list[float | None]
        oi_row: list[CallPutTotal | None]
        vol_row: list[CallPutTotal | None]
        contracts_row: list[CellContracts]
        row, dex_row, vanna_row, oi_row, vol_row, contracts_row = [], [], [], [], [], []
        for e in expiries:
            bucket = per_expiry[e].get(k)  # every column is one of per_expiry's
            gex, dex, vanna, oi, volume, contracts = _gamma_surface_cell_fields(
                bucket, legs_at[(e, k)]
            )
            row.append(gex)
            dex_row.append(dex)
            vanna_row.append(vanna)
            oi_row.append(oi)
            vol_row.append(volume)
            contracts_row.append(contracts)
        cells.append(
            {
                "strikePrice": k,
                "gex": row,
                "dex": dex_row,
                "vanna": vanna_row,
                "oi": oi_row,
                "strike_volume": vol_row,
                "contracts": contracts_row,
            }
        )
    # every column's buckets: what the cells' GEX and DEX sums leave out, counted and said
    buckets = [b for book in per_expiry.values() for b in book.values()]
    return {
        "expirations": expirations,
        "strikes": strikes,
        "cells": cells,
        "no_expiry": no_expiry,
        "gex_left_out": gex_left_out(buckets),
        "dex_left_out": dex_left_out(buckets),
    }


async def _watchlist_change(action: str, ticker: str) -> JSONResponse:
    """Ask the daemon for an add or a removal (streaming.watchlist_request).

    Its record is the answer: `ok` when it happened, else what happened (an invalid ticker with
    Schwab's /quotes answer, one already on the list, ...), whether the ticker is on the list
    after it (`on_list`: the page selects an added ticker by it, never by which of the answer and
    the beat arrives first), and the record's sentence for it (`text`). With no answer, `text`
    says why. The list itself reaches the page in its beat, its one source, which a change sends
    at once (live_ui.watchlist_changed).
    """
    not_done = f"{ticker} is not {'added' if action == 'add' else 'removed'}"
    try:
        rec = await watchlist_request(action, ticker)
    except ConnectionError as e:
        return JSONResponse({"ok": False, "text": f"{not_done}: {e}"}, status_code=503)
    except TimeoutError:
        return JSONResponse(
            {"ok": False, "text": f"{not_done}: the capture daemon did not answer"},
            status_code=504,
        )
    return JSONResponse(
        {
            "ok": rec.outcome in ("added", "removed"),
            "op": rec.outcome,
            "ticker": rec.ticker,
            "on_list": rec.on_list,
            "status": rec.status_code,
            "answer": rec.quotes,
            "text": rec.text,
        }
    )


@app.post("/api/watchlist")
async def post_watchlist(ticker: Annotated[str, Body(embed=True)]) -> JSONResponse:
    """Add a ticker.

    The daemon checks it with one /quotes request, sent again while Schwab refuses or fails it,
    and adds it when Schwab quotes it (capture.Daemon.watchlist_request).
    """
    return await _watchlist_change("add", ticker)


@app.delete("/api/watchlist/{ticker}")
async def delete_watchlist(ticker: str) -> JSONResponse:
    """Remove a ticker: Schwab is no longer asked for it; what was recorded for it stays."""
    return await _watchlist_change("remove", ticker)


@dataclass(frozen=True)
class FlowContract:
    """The body of /api/flow-contract: the field is required, null meaning none selected.

    A required body parameter of its own would read null as missing.
    """

    contract: str | None


@app.post("/api/flow-contract")
async def post_flow_contract(selected: FlowContract):
    """Select the contract on the Flow panel ({"contract": symbol}, or null for none).

    The daemon streams it on LEVELONE_OPTIONS and OPTIONS_BOOK on top of its option rule. Only a
    contract Schwab listed in a chain the console holds is taken.
    """
    contract = selected.contract
    if contract is not None and level_store.listing_ticker(contract) is None:
        return JSONResponse(
            {
                "ok": False,
                "contract": contract,
                "error": "not a contract in a chain the console holds",
            },
            status_code=409,
        )
    await select_flow_contract(contract)
    return {"ok": True, "contract": contract}


#: /api/health's Schwab reason when the console has no current heartbeat from the daemon
NO_DAEMON_HEARTBEAT = "the capture daemon's heartbeat is not current"


class SchwabCapability(TypedDict):
    """/api/health's Schwab state: AVAILABLE or UNAVAILABLE, and while UNAVAILABLE, why."""

    schwab: str
    schwab_reason: NotRequired[str | None]


class HealthAnswer(TypedDict):
    """/api/health: the app alive and Schwab's state (health)."""

    capabilities: SchwabCapability


@app.get("/api/health")
def health():
    """Answer whether the app is alive, and Schwab's state as the daemon's heartbeat says it."""
    # docs/ARCHITECTURE.md "Failure domains": application availability and capability
    # availability are separate, so `status` answers "is the app alive" and never folds a
    # vendor outage into it. Schwab is the capture daemon's: its heartbeat says whether its
    # Schwab socket is open and, when not, why (as its log says it); no current heartbeat is
    # UNAVAILABLE (unmeasurable is not ok).
    now = time_et.now()
    st = lmp.daemon_status(now)
    capability: SchwabCapability = {
        "schwab": "AVAILABLE" if st is not None and st["schwab_socket_open"] else "UNAVAILABLE"
    }
    if capability["schwab"] == "UNAVAILABLE":
        capability["schwab_reason"] = NO_DAEMON_HEARTBEAT if st is None else st["schwab_down"]
    answer: HealthAnswer = {"capabilities": capability}
    return answer


def checkout_head(checkout: str | Path) -> str | None:
    """`checkout`'s HEAD now, read from its git files as git lays them out (gitrepository-layout).

    A worktree's `.git` file names its git directory, whose `commondir`
    holds the shared refs; HEAD holds a commit, or names a branch whose commit is in its ref file
    or in `packed-refs`. No process is started, so no request waits on one. None, logged with
    why, when it cannot be read.
    """
    try:
        git = Path(checkout) / ".git"
        if git.is_file():  # a worktree: "gitdir: <its git directory>"
            git = Path(checkout) / git.read_text(encoding="utf-8").split(":", 1)[1].strip()
        common = (
            git / (git / "commondir").read_text(encoding="utf-8").strip()
            if (git / "commondir").is_file()
            else git
        )
        head = (git / "HEAD").read_text(encoding="utf-8").strip()
        if head.startswith("ref: "):
            ref = head[len("ref: ") :]
            loose = common / ref
            if loose.is_file():
                head = loose.read_text(encoding="utf-8").strip()
            else:
                packed = (common / "packed-refs").read_text(encoding="utf-8").splitlines()
                head = next(line.split(" ", 1)[0] for line in packed if line.endswith(" " + ref))
        if not _is_full_git_sha(head.lower()):
            log.warning("the checkout's HEAD is not a commit: %r", head)
            return None
        return head.lower()
    except (
        OSError,
        ValueError,
        IndexError,
        StopIteration,
    ) as e:  # ValueError: a file that is not text
        log.warning("the checkout's HEAD could not be read from its git files: %r", e)
        return None


# ── The running process's identity: the code it loaded, captured once at import; the checkout's
# HEAD read per request is reported beside it, never as it.
_IDENTITY_SHA_HEX_CHARS = frozenset("0123456789abcdef")


def _is_full_git_sha(value: str) -> bool:
    """Tell whether `value` is a 40-char lowercase-hex string; only that is true.

    A HEAD or ref file that holds anything else is no commit (checkout_head).
    """
    return len(value) == 40 and set(value) <= _IDENTITY_SHA_HEX_CHARS


#: captured once, at import, before uvicorn serves any request (one process, no --reload:
#: launch.CONSOLE)
RUNNING_COMMIT: str | None = checkout_head(APP_DIR)
#: the Python the process runs, which the checkout's .python-version pins (production's is its
#: .venv's): one interpreter for the process's life
RUNNING_PYTHON: str = platform.python_version()


class BuildAnswer(TypedDict):
    """/api/build: the commit the program runs, the checkout's, whether they differ, its Python."""

    running_commit: str | None
    checkout_commit: str | None
    differ: bool | None
    python_version: str


def build_answer(running: str | None, checkout: str | None, python: str) -> BuildAnswer:
    """/api/build's answer: the commit and the Python the running process loaded, for its life.

    The checkout's HEAD now is reported beside the commit, and whether the two differ (None while
    either is unknown).
    """
    return {
        "running_commit": running,
        "checkout_commit": checkout,
        "differ": None if running is None or checkout is None else running != checkout,
        "python_version": python,
    }


@app.get("/api/build")
def api_build():
    """Serve the commit and Python the process loaded, and the checkout's HEAD now."""
    return build_answer(RUNNING_COMMIT, checkout_head(APP_DIR), RUNNING_PYTHON)


#: a build of the price levels and its posting, one at a time (_publish_price_levels): the bar
#: writer and the levels loop both build, and the Recorder takes the postings in the order the
#: snapshots were built, so the ticker's row holds the newest
_posting_lock = threading.Lock()


def _publish_price_levels(ticker: str, now: datetime) -> None:
    """Publish a ticker's price-level snapshot: THE producer of it.

    Materialized for the market's session at `now` (market_session_date: today's while a session
    is open, the newest one's while Closed) from its completed Schwab 1m bars, by the bar writer
    after each of the ticker's bars, and by the levels loop for a ticker with none yet for the
    session (a restart, a new session). It reads the bars from the prior session's regular open
    on (levels_start), the oldest a level reads. The routes read what it published
    (canonical_price_level_snapshot). Each changed snapshot is posted to the Recorder, which
    replaces the ticker's row with it (_post_price_levels), built and posted in turn
    (_posting_lock). A failed build is logged; the routes serve the last published snapshot with
    its as-of time, or say the levels are absent.
    """
    tk = ticker_storage_key(ticker)
    day, daily = market_session_date(now), bar_store.series(tk, "1d")
    with _posting_lock:
        before = canonical_price_level_snapshot(tk, now)
        try:
            start = levels_start(daily, day, sessions()).timestamp()
            snap = materialize_price_level_snapshot(
                tk,
                day,
                bar_store.bars_from(tk, start),
                daily=daily,
                bar_source=bar_store.BAR_SOURCE,
            )
        except Exception as e:  # logged; the ticker's next bar builds them
            log.warning("price levels for %s not built: %s", tk, e, exc_info=True)
            return
        if snap is before:  # the same object when its bars did not change
            return
        _post_price_levels(tk, snap, now)
    _levels_changed(tk)


def _post_price_levels(tk: str, snap: PriceLevelSnapshot, now: datetime) -> None:
    """Post `tk`'s new price-level snapshot to the Recorder, posted at `now`: its row replaced.

    The balance the next start shows at once (_load_posted_price_levels), as a bank keeps each
    account's posted balance beside its journal. With no Recorder running it is logged, not
    posted.
    """
    daemon = FEED.daemon
    if daemon is None or daemon.writer is None:
        log.warning("price levels of %s not posted: no Recorder runs", tk)
        return
    daemon.writer.post(
        {"ticker": tk, "posted_ts": now.timestamp(), "posted_snapshot": posted_snapshot(snap)}
    )


def _publish_missing_price_levels(tickers: Iterable[str], now: datetime) -> None:
    """Build the price levels of each ticker with none published for the market's session at `now`.

    As at the console's start, or a new session.
    """
    for tk in tickers:
        if canonical_price_level_snapshot(tk, now) is None:
            _publish_price_levels(tk, now)


def _count_holds(tickers: Iterable[str], now: datetime) -> None:
    """Count each ticker's level holds not counted of the bars it holds, and tell its pages.

    As at the console's start, or after a session's close, on the levels loop's thread: a
    count takes seconds (measured 2026-12-28: 9 s of the 13.8 s a first matrix frame of QQQ
    took), so no page's request makes one. A page reads them (push.liquidity.held_counts)
    and says so while they are not counted.
    """
    for tk in tickers:
        if push_liquidity.count_holds(tk, now):
            live_ui.changed(app.state, tk, *HOLD_PANELS)


#: every panel the page shows, sent by its socket for the page's selected ticker
#: (live_ui.LiveUiServer): each kind's producer, given what it reads of what the page asked.
#: Each is sent at once and again when its inputs change: CHAIN_PANELS on a new chain
#: (_publish_levels), LEVELS_PANELS on each publication of the levels (_levels_changed),
#: BARS_PANELS on a new bar, FLOW_PANELS on each streamed equity quote and book and
#: OPTION_PANELS on each option contract's (flow_changed)
PAGE_PANELS: dict[str, Callable[[live_ui.Asked], Mapping[str, Any]]] = {
    "experimental": lambda a: push_experimental.experimental(a.ticker, a.now),
    "expiries": lambda a: push_expiries.expiries(a.ticker, a.now),
    "vanna": lambda a: push_strike_bars.strike_bars("vanna", a.ticker, a.now, a.params),
    "charm": lambda a: push_strike_bars.strike_bars("charm", a.ticker, a.now, a.params),
    "terrain": lambda a: push_terrain.terrain_asked(a.ticker, a.now, a.params),
    "strikes": lambda a: push_strikes.strikes(a.ticker, a.now, a.params),
    "surface": lambda a: push_surface.gamma_surface(
        a.ticker, a.now, a.params, requested=_gamma_surface_wanted(a.ticker)
    ),
    "chain": lambda a: push_chain.chain(a.ticker, a.now, a.params),
    "levels": lambda a: push_levels.levels_payload(a.ticker, tf_asked(a.params), a.at),
    "bars": lambda a: push_bars.bars(a.ticker, a.now, a.params),
    "forming": lambda a: push_bars.forming(a.ticker, a.now, a.params),
    "tape": lambda a: push_tape.tape(a.ticker, a.now),
    "book": lambda a: push_book.book(a.ticker, a.now, a.params),
    "book_heatmap": lambda a: push_book_heatmap.book_heatmap(a.ticker, a.params),
    "contract": lambda a: push_contract.options_microstructure(
        push_contract.contract_asked(a.params), a.now
    ),
    "option_book": lambda a: push_option_book.option_book(a.ticker, a.now, a.params),
    "desk": lambda a: push_desk.desk_events_payload(
        a.ticker, tf_asked(a.params), a.at, a.params.get("limit")
    ),
    "confluence": lambda a: push_report_card.sent_matrix(a.ticker, a.at, a.params),
    "report_card": lambda a: push_report_card.report_card(a.ticker, a.at),
    "liquidity": lambda a: push_liquidity.liquidity_snapshot(a.ticker, a.at),
}
CHAIN_PANELS = ("expiries",)
#: the panels a new bar moves; each `bars` answer carries the bars Schwab has not sent whole at
#: the same instant (push.bars.bars), so a chart draws a new bar and the newest as it stands at once
BARS_PANELS = ("bars", "liquidity", "desk", "report_card")
#: the chain screens and the Options Book show each contract's newest streamed values (push.chain,
#: push.option_book), and the live price
FLOW_PANELS = ("book", "book_heatmap", "tape", "contract", "chain", "option_book")
#: the panels an option contract's own quote, trade or book moves: its Flow panel, the chain
#: screens, the Options Book and the matrix (its strikes' resting size, trades and the dealers'
#: position moved by them; operator 2026-12-24: "these numbers and data need to be calculated in
#: real time. there can be no delay.")
OPTION_PANELS = ("contract", "chain", "option_book", "confluence")
#: the panels that say a level's hold rate (push.liquidity.held_counts)
HOLD_PANELS = ("liquidity", "confluence")
#: the panels computed from the ticker's live price (each level's distance and side, the spot
#: they are measured from; today's gap and open; each zone's side of the price and the zones
#: nearest it; the bar forming from its trades; the Desk's walls the price is through; the
#: matrix, whole): the socket sends them again with each of its price rows
PRICED_PANELS = ("levels", "experimental", "liquidity", "forming", "desk", "confluence")
