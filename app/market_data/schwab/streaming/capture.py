"""The capture daemon: the ONE Schwab streaming connection (Schwab allows one per account).

    python -m app.market_data.schwab.streaming.capture_main  (its window: launch.window)

It is the only part of Ed Console that talks to Schwab. Beside the loop below, its chain sweep
(run_chains) fetches full option chains on its own threads, up to feed.schwab_client
REQUESTS_AT_ONCE requests at a time, without end:
every watchlist ticker, each in its turn in one rotation, a ticker on a page before each other.

  0. WATCHLIST The one list of tickers Schwab is asked for (Watchlist): the daemon holds it,
             is its only writer, and keeps every change as a `watchlist` record (the writer
             stores it in the database's stream_watchlist; the newest is read at startup).
             The console, in this program, asks for an add or a removal (console_frame):
             {"op": "watchlist", "action": "add"|"remove", "ticker": T, "id": n}. An added
             ticker is checked with one /quotes request, sent again while Schwab refuses or
             fails it: one Schwab names in errors.invalidSymbols, or does not quote, is not
             added, nor one whose check Schwab never answered. The record carries the
             request's id and Schwab's answer back to the console.

  1. WANTED  What Schwab's stream is asked for (wanted): every watchlist ticker on each equity
             service (with the market context every page asks for, MARKET_CONTEXT, on
             LEVELONE_EQUITIES, CHART_EQUITY and NEWS_HEADLINE), and the option contracts the
             option rule picks (pick_options: the contract selected on the Flow panel, then every
             ticker's contracts dealt in turn, each ticker's in shown_first's order of its newest
             chain, none expired). Feed's one connection (feed.connection.Connection) asks for
             it, matches Schwab's answers, publishes every frame on the bus and reconnects.

What Schwab offers (its answers on the live connection): LEVELONE_EQUITIES, CHART_EQUITY, NYSE_BOOK
(exchange book), NASDAQ_BOOK (market-maker quotes), LEVELONE_OPTIONS, OPTIONS_BOOK and
NEWS_HEADLINE answer code 0; both books accepted 30 symbols. TIMESALE_* and ACTIVES_* answer
code 11 (not available) -- there is no trade-by-trade tape and no trade side.
"""

from __future__ import annotations

import asyncio
import atexit
import bisect
import contextlib
import ctypes
import gc
import json
import logging
import logging.handlers
import math
import os
import queue
import signal
import socket
import sys
import threading
from collections.abc import Awaitable, Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from functools import partial
from http import HTTPStatus
from itertools import zip_longest
from pathlib import Path
from types import FrameType
from typing import Any, NoReturn, TextIO, TypedDict, cast, override

import uvicorn

import db
import live_market_plane as lmp
import live_price_rows
import runtime_layout
import server
import time_et
from app.market_data.schwab.streaming.live_push import MARKET_CONTEXT
from app.market_data.schwab.streaming.live_ui import (
    CONSOLE_HOST,
    PageSocket,
    news_changed,
    picked,
    selected,
    serve_live_ui,
    watchlist_changed,
)
from app.market_data.schwab.streaming.program_lock import (
    EXIT_REFUSED,
    EXIT_STOPPED,
    Ports,
    StopRequest,
    acquire_owner_lock,
    record_ports,
    release_owner_lock,
)
from app.options.order_flow import streaming as console_feed
from app.options.order_flow.state import (
    restore_look_back_records,
    restore_stock_records,
    take_look_back,
    take_recorded_quote,
)
from calc.terrain_engine import nearest_position
from config import build_config, load_dotenv_file
from feed.chain_sweep import (
    SIGN_IN_NOT_BUILT,
    SIGN_IN_REFUSED,
    TOKEN_FILE_HELD,
    ChainSweep,
    asked_again_if_refused,
)
from feed.connection import (
    SERVICES,
    SYMBOL_LIMIT,
    Connection,
    SymbolLimit,
    bus_message,
    stated_limit,
)
from feed.schwab_client import (
    FeedClient,
    SchwabClientState,
    build_client_from_token,
    check_ticker,
    end_waits,
    not_answered,
    safe_get_quotes,
)
from instrument_identity import INDEX_FUTURES, is_future, ticker_storage_key
from json_blob_codec import decode_json_blob, decode_text_blob
from option_contract import GREEK_FIELDS, OptionContract, read_chain
from state import futures_store, news_store
from stream_spine import (
    LATEST,
    LOG,
    CaptureWriter,
    HealthRegistry,
    LevelOneRecord,
    LookBackSeed,
    MessageBus,
    NewsMessage,
    VerbatimMessage,
    WatchlistMessage,
    held_key,
    seeded,
    topic_key,
)
from time_et import (
    ET,
    Session,
    ct_label,
    et_date,
    option_close_product,
    option_market_open,
    options_closed_at,
    session_label,
    sessions,
    sessions_since,
    settles_at,
)

log = logging.getLogger("capture")

#: every watchlist ticker is streamed on each of these
EQUITY_SERVICES = ("LEVELONE_EQUITIES", "CHART_EQUITY", "NEWS_HEADLINE", "NYSE_BOOK", "NASDAQ_BOOK")
#: the market context every page asks for (live_push.MARKET_CONTEXT) is streamed on these,
#: whatever the watchlist holds
MARKET_CONTEXT_SERVICES = ("LEVELONE_EQUITIES", "CHART_EQUITY", "NEWS_HEADLINE")


# ---------------------------------------------------------------------------- the watchlist

#: the bus topic of the watchlist record (stream_spine writes it to stream_watchlist)
WATCHLIST_TOPIC = "watchlist"
WATCHLIST_SRC = "daemon_watchlist"
#: what a watchlist record says happened
ADDED, REMOVED, INVALID, NOT_ANSWERED, NOT_CHECKED, ON_LIST, NOT_ON_LIST, A_FUTURE = (
    "added",
    "removed",
    "invalid",
    "not answered",
    "not checked",
    "already on the list",
    "not on the list",
    "a future",
)
#: the sentence the screen shows for each (`answer`: Schwab's /quotes answer to the check as
#: sent, or why no check was made; `status`: that answer's HTTP status)
WATCHLIST_TEXT = {
    ADDED: "{ticker} is added to the watchlist",
    REMOVED: "{ticker} is removed from the watchlist",
    INVALID: "{ticker} is not added: Schwab does not quote it ({quotes})",
    NOT_ANSWERED: "{ticker} is not added: Schwab answered its check {status_code} ({quotes})",
    NOT_CHECKED: "{ticker} is not added: it was not checked with Schwab ({quotes})",
    ON_LIST: "{ticker} is already on the watchlist",
    NOT_ON_LIST: "{ticker} is not on the watchlist",
    A_FUTURE: (
        "{ticker} is not added: the watchlist holds stocks and indexes, whose option chains it "
        "asks for; a future is shown by typing its symbol"
    ),
}


def stored_watchlist(db_path: str | Path) -> list[str]:
    """Return the watchlist as the newest stored record holds it, read once at startup.

    The record is stream_watchlist, written by the daemon's writer; the watchlist is empty
    when none was ever stored.
    """
    rows = db.stored_rows(
        db_path,
        "stream_watchlist",
        "SELECT watchlist FROM stream_watchlist ORDER BY rowid DESC LIMIT 1",
    )
    return [t for (watchlist,) in rows for t in json.loads(watchlist)]


def stored_limits(db_path: str | Path) -> list[SymbolLimit]:
    """Return each service's symbol limit as Schwab last stated it, and when, read at startup.

    The record is stream_subscriptions, every answer of Schwab's as sent, written by the
    daemon's writer: the newest refusal that states a service's limit
    (feed.connection.stated_limit) is that service's, with the time it was received. A service
    Schwab has stated none for in the rows the record keeps (stream_spine.KEPT_BY_TIME) has none
    here, and the connection asks it for everything until Schwab states one; one stated
    LIMIT_STANDS_SEC ago is asked past once (feed.connection.Connection.ask).
    """
    rows = db.stored_rows(
        db_path,
        "stream_subscriptions",
        "SELECT ts_recv, service, code, msg FROM stream_subscriptions WHERE code = ? "
        "ORDER BY ts_recv",
        SYMBOL_LIMIT,
    )
    stated = (stated_limit(service, code, msg, ts) for ts, service, code, msg in rows)
    return list({limit.service: limit for limit in stated if limit is not None}.values())


def watchlist_message(
    watchlist: list[str],
    *,
    outcome: str,
    ticker: str,
    request_id: Any,
    handled_ts: float,
    status_code: int | None = None,
    quotes: Any = None,
) -> tuple[str, WatchlistMessage]:
    """Return the watchlist after one request as its bus record, made at `handled_ts`.

    The record holds the whole list, what happened to `ticker` (`outcome`), the console's
    request id, and Schwab's /quotes answer to the check (an add) with its HTTP status, as sent,
    and the sentence the screen shows for it (WATCHLIST_TEXT).
    """
    return WATCHLIST_TOPIC, {
        "src": WATCHLIST_SRC,
        "handled_ts": handled_ts,
        "watchlist": list(watchlist),
        "outcome": outcome,
        "ticker": ticker,
        "request_id": request_id,
        "status_code": status_code,
        "quotes": quotes,
        "text": WATCHLIST_TEXT[outcome].format(
            ticker=ticker, status_code=status_code, quotes=json.dumps(quotes)
        ),
    }


# ---------------------------------------------------------------------------- the option rule

#: lays out and orders every ticker's chain for the option rule (strike_ladders, shown_first), off
#: the event loop, one at a time in the order asked. A thread of its own: in the levels' pricing
#: queue (server.chain_pricing) a chain's contracts would wait for every pricing ahead of them
chain_ordering = ThreadPoolExecutor(max_workers=1, thread_name_prefix="chain-ordering")


def read_in_turn(contracts: list[dict[str, Any]]) -> list[OptionContract]:
    """Return a chain's contracts, each read (read_chain) in the levels' pricing queue.

    The sweep's thread waits here for the chain's turn (server.chain_pricing), so reading a
    chain is no busy thread of its own beside the loop that takes Schwab's stream: a
    chain's reading, a pricing and a panel's frame take turns. Measured 2026-12-28 with
    the frames already in that queue: the reading held 11% of the interpreter's lock on the
    sweep's thread, the loop 32%, and the loop answered 5 to 9 s late; with the reading in
    the queue it answers in 0.01 to 0.5 s. The chain whole, one turn: a contract takes 59
    microseconds, so SPY's 13,114 are 0.8 s, less than a reprice (1.4 s); a turn of 500 each
    time round the queue (5 s) read 100 contracts a second, and $SPX's chain of 30,578 took
    5 minutes to deliver.
    """
    return server.chain_pricing.submit(read_chain, contracts).result()


def _trading(
    c: OptionContract, expiration: str, at: datetime, product: str, held: Mapping[str, Session]
) -> bool:
    """Tell whether `c`, expiring at `expiration`, has time to expiry left at `at` (settles_at).

    A contract whose settlement is not yet known (an AM-settled one whose date /markets has not
    answered) has not settled.
    """
    ends = settles_at(
        expiration, at, sessions=held, settlement_type=c.settlementType, product=product
    )
    return ends is None or ends > at


def shown_first(
    contracts: list[OptionContract],
    price: float,
    now: float,
    product: str,
    held: Mapping[str, Session],
) -> tuple[str, ...]:
    """`contracts` (a chain as the sweep delivers it) in the option rule's order at `now`.

    The contracts the heatmap shows come first. A contract's distance is the larger of two counts:
    its expiration's place among the chain's expirations, nearest first, and twice its strike's
    count of listed strikes from the one nearest `price` (nearest_position, the heatmap's centre
    row; twice, since the window reaches both ways from it). The nearest distance first, so the
    order grows as the heatmap's window does: as many strikes as expirations (strike_window's
    rows of the nearest expirations). Of equal distances the highest Schwab gamma, as sent (one
    Schwab sent none of, or as -999, last); then the nearest expiration, the strike nearest
    `price` (the lower of two equally near), calls before puts. A contract has expired once its
    time to expiry has run out (_trading, on the ticker's option market `product` and Schwab's
    /markets answers `held`: the end of its expiry date's option day, 16:15 ET on a full day,
    while Schwab's expirationDate says 16:00) and is left out (it stays in the records; it is
    never streamed); so is one whose strike or expiration is not a number, whose side is not CALL
    or PUT, or that has no symbol to stream (rule 2).
    """
    at = datetime.fromtimestamp(now, ET)
    # Schwab's expirationDate orders as its instant: every one is sent in one UTC form
    listed = [
        (expiration, c.strikePrice, c.putCall, c.symbol, c.GAMMA)
        for c in contracts
        if c.symbol
        and c.strikePrice is not None
        and (expiration := c.expirationDate) is not None
        and c.putCall is not None
        and _trading(c, expiration, at, product, held)
    ]
    expirations = sorted({expires for expires, *_ in listed})
    strikes = sorted({strike for _e, strike, *_ in listed})
    centre = nearest_position(strikes, price) if strikes else 0
    # (distance, gamma sent or not, its order, the row): each sorts first by its distance
    rows: list[tuple[Any, ...]] = []
    for expires, strike, side, symbol, gamma in listed:
        distance = max(
            bisect.bisect_left(expirations, expires),
            2 * abs(bisect.bisect_left(strikes, strike) - centre),
        )
        row = (expires, abs(strike - price), strike, side, symbol)
        if gamma is not None:
            rows.append((distance, 0, -gamma, *row))
        else:  # no gamma: after every contract as near that has one
            rows.append((distance, 1, *row))
    return tuple(r[-1] for r in sorted(rows))


#: one expiration of a chain: Schwab's expirationDate, when its last contract's time to expiry
#: runs out (None while none of theirs is known), each listed strike's symbols
type Ladder = tuple[str, float | None, dict[float, list[str]]]


def strike_ladders(
    contracts: list[OptionContract], now: float, product: str, held: Mapping[str, Session]
) -> list[Ladder]:
    """Return a chain's expirations, soonest first.

    Each is (expiration time, when its time to expiry runs out, each listed strike's contract
    symbols): the latest settlement of its contracts (time_et.settles_at at `now`, on the
    ticker's option market `product` and Schwab's /markets answers `held`). A contract whose
    strike or expiration is not a number, or that has no symbol to stream, is left out (rule 2).
    """
    at = datetime.fromtimestamp(now, ET)
    by: dict[str, dict[float, list[str]]] = {}
    ends: dict[str, list[float]] = {}
    for c in contracts:
        if c.symbol and c.strikePrice is not None and (expiration := c.expirationDate) is not None:
            by.setdefault(expiration, {}).setdefault(c.strikePrice, []).append(c.symbol)
            settles = settles_at(
                expiration,
                at,
                sessions=held,
                settlement_type=c.settlementType,
                product=product,
            )
            if settles is not None:
                ends.setdefault(expiration, []).append(settles.timestamp())
    return [
        (expires, max(ends[expires]) if expires in ends else None, by_strike)
        for expires, by_strike in sorted(by.items())
    ]


def expiry_symbols(ladders: list[Ladder], expiration: str) -> frozenset[str]:
    """Return every contract symbol a chain's ladders list for `expiration`; none it lists none."""
    return frozenset(
        s
        for expires, _ends, by_strike in ladders
        if expires == expiration
        for strike_symbols in by_strike.values()
        for s in strike_symbols
    )


def saved_window(ladders: list[Ladder], now: float) -> frozenset[str]:
    """Return the contracts recorded of one ticker: every contract of one expiration.

    It is the soonest whose time to expiry has not run out at `now` (today's when one is
    listed, through the end of its option day, else the nearest), every listed strike of it:
    the Confluence matrix reads each strike of its expiry, and its readings are checked on this
    record session by session.
    """
    for _expires, ends, symbols in ladders:
        if ends is None or ends > now:
            return frozenset(s for strike_symbols in symbols.values() for s in strike_symbols)
    return frozenset()


#: the header's sign-in word and what to do, by why the sweep holds no sign-in (WAIT_CAUSES)
_SIGN_IN_WAITS = {
    SIGN_IN_REFUSED: ("REFUSED", "REFUSED: run python reauth_schwab.py"),
    SIGN_IN_NOT_BUILT: ("NO SIGN-IN", "NO SIGN-IN: run python reauth_schwab.py"),
    TOKEN_FILE_HELD: ("WAITING", "WAITING: another program holds the token file"),
}


def sign_in_line(waiting: str | None, cause: str = SIGN_IN_REFUSED) -> lmp.SignInLine:
    """Return the header's Schwab sign-in from the chain sweep's `waiting` and its `cause`.

    (ChainSweep.waits, waiting_cause.) Its `word` (the header's cell), `line` (what to do, the
    header's alert while none is held), `why` (the full reason) and `cls` ("neg" while Schwab
    refuses it or none is held: nothing is asked of Schwab's REST endpoints, so chains, /quotes
    answers and price history stop where they are). REFUSED only when Schwab refused it.
    """
    match waiting:
        case None:
            return {
                "word": "accepted",
                "line": "accepted",
                "why": "Schwab accepts the daemon's sign-in",
                "cls": "",
            }
        case why:
            word, line = _SIGN_IN_WAITS[cause]
            return {"word": word, "line": line, "why": why, "cls": "neg"}


def _sign_in(wait: tuple[str, str] | None) -> lmp.SignInLine:
    """Return the header's sign-in for the chain sweep's `wait` (ChainSweep.wait: why, cause)."""
    return sign_in_line(None) if wait is None else sign_in_line(*wait)


def _not_started() -> NoReturn:
    """Raise ConnectionError: before run the daemon has no Schwab client to make a check with."""
    raise ConnectionError("the Schwab connection has not started")


def _stored_chains_ended(task: asyncio.Future[None]) -> None:
    """Handle the start's stored chains' end: one that ended on an error is logged with it.

    The option rule then waits for each ticker's chain from the sweep, as before any was stored.
    """
    if not task.cancelled() and task.exception() is not None:
        e = task.exception()
        log.error("stored chains: ended on %s: %s", type(e).__name__, e, exc_info=e)


def _request_ended(task: asyncio.Future[None]) -> None:
    """Handle a watchlist request's end: one that ended on an error is logged with its traceback."""
    if not task.cancelled() and task.exception() is not None:
        e = task.exception()
        log.error("watchlist request: ended on %s: %s", type(e).__name__, e, exc_info=e)


# ---------------------------------------------------------------------------- the daemon


class Daemon:
    def __init__(
        self,
        bus: MessageBus,
        health: HealthRegistry,
        watchlist: Iterable[str] = (),
        *,
        limits: Iterable[SymbolLimit] = (),
        clock: Callable[[], float] = time_et.now,
        on_page: Callable[[], Iterable[str]] = frozenset,
        picked: Callable[[], Iterable[tuple[str, str]]] = frozenset,
    ) -> None:
        self.bus = bus
        self.health = health
        #: the tickers the open pages have selected, read each time it is needed (shown)
        self.on_page = on_page
        #: each (ticker, expirationDate) an open page shows, read each time the rule runs
        self.picked = picked
        #: the time a chain is put in the option rule's order at (shown_first's `now`, read as it
        #: arrives)
        self.clock = clock
        #: the one list of tickers Schwab is asked for, in its order (stored_watchlist at startup)
        self.watchlist: list[str] = list(watchlist)
        #: the option contracts the option rule picked, in its order (pick_options)
        self.option_order: tuple[str, ...] = ()
        #: the contract Ed selected on the Flow panel (the console's {"op": "flow_contract"}),
        #: streamed on both option services on top of the rule
        self.flow_contract: str | None = None
        #: per watchlist ticker: its newest whole chain while it waits for a price, that chain in
        #: the rule's order (shown_first), its strikes per expiration (strike_ladders) and its
        #: recorded contracts (saved_window, as last placed); every contract the writer records
        #: (saves)
        self._chains: dict[str, list[OptionContract]] = {}
        #: per watchlist ticker: when the chain it holds was fetched (a newer one stands)
        self._chain_ts: dict[str, float] = {}
        self._ranked: dict[str, tuple[str, ...]] = {}
        self._ladders: dict[str, list[Ladder]] = {}
        self._windows: dict[str, frozenset[str]] = {}
        self.saved_options: frozenset[str] = frozenset()
        self.chains: ChainSweep | None = None  # its round time, its tickers
        self.writer: CaptureWriter | None = None  # its state rides the heartbeat
        #: the daemon's one Schwab client (run): the checks; none before run
        self.schwab_client: Callable[[], FeedClient] = _not_started
        #: the one Schwab stream connection, asking for what is wanted (wanted) within each
        #: service's symbol limit as Schwab last stated it (`limits`: stored_limits at startup)
        self.connection = Connection(bus, health, self.wanted, time_et.now, limits)

    def wanted(self) -> dict[str, tuple[str, ...]]:
        """Return what Schwab is asked for, per service, in the order it is asked.

        That is every watchlist ticker on each equity service, then the market context on
        MARKET_CONTEXT_SERVICES, the option contracts in the rule's order on each option
        service (the connection cuts each at the symbol limit Schwab states for it), and the
        index futures on FUTURES_SERVICES.
        """
        out = {svc: tuple(self.watchlist) for svc in EQUITY_SERVICES}
        for svc in MARKET_CONTEXT_SERVICES:
            out[svc] = tuple(dict.fromkeys([*self.watchlist, *MARKET_CONTEXT]))
        for svc in lmp.OPTION_SERVICES:
            out[svc] = self.option_order
        for svc in lmp.FUTURES_SERVICES:
            out[svc] = INDEX_FUTURES
        return out

    def shown(self) -> list[str]:
        """Return the watchlist tickers a page has selected, in the watchlist's order."""
        on_page = set(self.on_page())
        return [tk for tk in self.watchlist if tk in on_page]

    def page_selected(self, ticker: str) -> None:
        """Act on a page newly selecting `ticker`, or picking another expiry of it (on_select).

        Its levels are repriced (server.ticker_selected) and the option rule runs again, so
        Schwab's stream is asked for its contracts first, the picked expiry's before them.
        """
        server.ticker_selected(ticker)
        self.pick_options()

    def pick_options(self) -> None:
        """Run the option rule: the ticker on a page first (AGENTS.md rule 7).

        It runs when a ticker's chain is put in the rule's order (_rank), on a watchlist change,
        on the Flow panel's selection and when a page selects a ticker or picks an expiry. The
        contract selected on the Flow panel streams on both option services when a watchlist
        ticker's chain lists it, not expired; then every contract of each expiry a page picked
        (picked), so what a page shows is live whatever expiry it shows; then every ticker's
        recorded contracts (its window, _place), so what the writer records of a ticker no page
        shows is still streamed; then every contract of the tickers a page shows (shown); then
        every other ticker's. Each of the four in the rule's
        order (shown_first), dealt across its tickers, each ticker's first, then each one's
        second. No number of ours caps them: every one is asked until Schwab states its symbol
        limit for the service (code 19), and from then, on every connection and after a restart
        (stored_limits), the first that many of this order are (wanted). A ticker without a chain
        and a price yet has none. When what is wanted changes,
        the difference is asked (ask: one UNSUBS and one ADD per service).
        """
        ranked = {tk: self._ranked[tk] for tk in self.watchlist if tk in self._ranked}
        flow = [c for c in [self.flow_contract] if any(c in r for r in ranked.values())]
        on_expiry = [
            (tk, expiry_symbols(self._ladders[tk], expiration))
            for tk, expiration in sorted(set(self.picked()))
            if tk in ranked and tk in self._ladders
        ]
        chosen = [[s for s in ranked[tk] if s in symbols] for tk, symbols in on_expiry]
        recorded = [
            [s for s in order if s in self._windows[tk]]
            for tk, order in ranked.items()
            if tk in self._windows
        ]
        on_page = [ranked[tk] for tk in self.shown() if tk in ranked]
        self.option_order = tuple(
            dict.fromkeys(
                # every ticker's first, then every ticker's second, ...
                s
                for rows in ([flow], chosen, recorded, on_page, list(ranked.values()))
                for row in zip_longest(*rows)
                for s in row
                if s is not None
            )
        )
        self.connection.ask()

    def _keep_options(self) -> None:
        """Set the option contracts recorded (saved_options).

        They are each ticker's window and the Flow panel's.
        """
        self.saved_options = frozenset(c for c in [self.flow_contract] if c is not None).union(
            *self._windows.values()
        )

    def _place(self, ticker: str, now: float) -> None:
        """Place `ticker`'s recorded window (saved_window) at `now`."""
        if ticker in self._ladders:
            window = saved_window(self._ladders[ticker], now)
            if window != self._windows.get(ticker):
                self._windows[ticker] = window
                self._keep_options()

    def saves(self, topic: str, msg: dict[str, Any]) -> bool:
        """Tell whether the writer records a bus message (CaptureWriter.saves).

        It records an option quote or an option book only for a contract in saved_options;
        every other message always.
        """
        option = topic.startswith("optquote.") or (
            topic.startswith("book.") and msg["service"] == "OPTIONS_BOOK"
        )
        return not option or topic_key(topic) in self.saved_options

    async def _rank(self, ticker: str, now: float) -> None:
        """Put `ticker`'s waiting chain in the rule's order (shown_first) and redo the pick.

        The order is taken at its live price and `now`, on the ordering thread (chain_ordering),
        never on the event loop and behind no pricing; while its row has no price, the chain
        waits and the order stands. That thread takes one chain at a time in the order asked, so
        a ticker's newest chain is ordered last and its order is the one that stands. A ticker
        removed meanwhile takes nothing.
        """
        price = live_price_rows.spot(ticker)
        if price is not None:
            chain = self._chains.pop(ticker)
            ranked = await asyncio.get_running_loop().run_in_executor(
                chain_ordering,
                shown_first,
                chain,
                price,
                now,
                option_close_product(ticker),
                sessions(),
            )
            if ticker in self.watchlist:
                self._ranked[ticker] = ranked
                self.pick_options()

    async def _took_quote(self, sym: str, msg: VerbatimMessage) -> None:
        """Take one equity quote's current record on the bus into the plane.

        Its price row goes to the option rule (_took_row).
        """
        if lmp.record_from_level_one_equity(sym, msg["content"], received_ts=msg["ts_recv"]):
            await self._took_row(ticker_storage_key(sym))

    async def _took_row(self, ticker: str) -> None:
        """Act on `ticker`'s price row published.

        A watchlist ticker's window is placed and its waiting chain ordered (the window first:
        the rule streams it).
        """
        if ticker in self.watchlist:
            now = self.clock()
            self._place(ticker, now)
            if ticker in self._chains:
                await self._rank(ticker, now)

    async def _took_chain(self, ticker: str, record: list[dict[str, Any]]) -> None:
        """Order a watchlist ticker's newest whole chain on the bus (its parts) at its live price.

        The chain is the sweep's one read of it (chain_sweep.chain_messages); its ladders are
        laid out on the ordering thread (chain_ordering), never on the event loop, whose one
        reader takes Schwab's stream (docs/DATA_FLOW.md §4); a ticker removed meanwhile takes
        nothing. A failed fetch carries no contracts and changes nothing.
        """
        if ticker in self.watchlist and all("contracts" in part for part in record):
            chain: list[OptionContract] = [ct for part in record for ct in part["contracts"]]
            await self._take_chain(ticker, chain, record[0]["ts_recv"])

    async def _take_chain(self, ticker: str, chain: list[OptionContract], fetched: float) -> None:
        """Lay out, place and order `ticker`'s chain fetched at `fetched`; a newer one stands.

        Its ladders on the ordering thread (chain_ordering), its recorded window placed at once,
        its order taken at its live price (_rank). A chain fetched before the one the ticker holds
        changes nothing, whichever was laid out first: a start's stored chain never replaces the
        sweep's.
        """
        now = self.clock()
        ladders = await asyncio.get_running_loop().run_in_executor(
            chain_ordering, strike_ladders, chain, now, option_close_product(ticker), sessions()
        )
        older = ticker in self._chain_ts and fetched < self._chain_ts[ticker]
        if ticker in self.watchlist and not older:
            self._chain_ts[ticker] = fetched
            self._chains[ticker], self._ladders[ticker] = chain, ladders
            self._place(ticker, now)
            await self._rank(ticker, now)

    async def take_stored_chains(self, db_path: str | Path) -> None:
        """At a start, take each watchlist ticker's newest stored chain into the option rule.

        Its newest capture (state.capture_store, the record read once: AGENTS.md rule 6), as a
        chain the sweep delivers is taken (_take_chain): its recorded window at once, and its
        contracts asked for as soon as its price arrives, not once the sweep reaches the ticker,
        minutes into a start. The contracts the capture lists that have expired since are left out
        by the rule's own reading of `now`; a chain the sweep delivers is newer and stands. Each
        is read as the levels' prior day is (server.stored_captures), on that thread: never on
        the event loop, nor ahead of a chain that waits to be ordered.
        """
        loop = asyncio.get_running_loop()
        for ticker in list(self.watchlist):
            held = await loop.run_in_executor(
                server.capture_reads, server.stored_captures, db_path, ticker
            )
            if held:
                await self._take_chain(ticker, held[0].capture_contracts, held[0].chain_began_ts)

    async def _took_news(self, sym: str, msg: NewsMessage) -> None:
        """Take one news message Schwab sent for `sym` into the header's news line.

        The bus hands this reader every news message, once, in the order published: a story is
        its own item, never a newer version of the last one sent for its symbol
        (stream_spine.VERSIONED). The store takes Feed's read of Schwab's item, which the message
        carries beside it (`headline`, feed.connection.news_headline). The pages are sent the
        line when it changed.
        """
        if news_store.take(sym, msg["headline"], msg["timestamp"]):
            news_changed(server.app.state)

    async def _took_future(self, future: str, msg: VerbatimMessage) -> None:
        """Take one index future's current record on the bus: its multiplier and its price row.

        The row is the plane's, as a stock's is (_took_quote): a page that selects the future
        is pushed it. No option rule reads it: a future has no chain here.
        """
        futures_store.take(future, msg["content"])
        lmp.record_from_level_one_future(future, msg["content"], received_ts=msg["ts_recv"])

    async def follow_market(self, stop: asyncio.Event) -> None:
        """Follow the market until `stop`, or a follower's end.

        Each equity quote goes into the plane, whose rows the browsers and the option rule read
        (_took_quote), each ticker's newest whole chain into the option rule (_took_chain), and
        every news message into the header's news line (_took_news), and each index future's
        record into its multiplier and the plane (_took_future).
        """

        async def follow(prefix: str, take: Callable[[str, Any], Awaitable[None]]) -> None:
            sub = self.bus.subscribe(prefix, policy=LATEST)
            try:
                while True:
                    topic, record = await sub.get()
                    await take(topic.split(".", 1)[1], record)
            finally:
                self.bus.unsubscribe(sub)

        tasks: set[asyncio.Task[object]] = {
            asyncio.create_task(follow("quote.", self._took_quote)),
            asyncio.create_task(follow("chain.", self._took_chain)),
            asyncio.create_task(follow("news.", self._took_news)),
            asyncio.create_task(follow("futquote.", self._took_future)),
            asyncio.ensure_future(stop.wait()),
        }
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        for task in done:
            task.result()  # a follower's error, raised for run to name

    def console_frame(self, req: dict[str, Any]) -> None:
        """Act on a request from the console in this program.

        It is a watchlist request ({"op": "watchlist"}, answered on the bus) or the contract
        selected on the Flow panel ({"op": "flow_contract", "contract": symbol or null}). Any
        other is said in the log and acted on in no way: nothing the console asks goes unsaid.
        """
        if req["op"] == "watchlist":
            task = asyncio.ensure_future(self.watchlist_request(req))
            task.add_done_callback(_request_ended)
        elif req["op"] == "flow_contract":
            self.flow_contract = req["contract"]
            log.info("flow contract: %s", self.flow_contract)
            self.pick_options()
            self._keep_options()
        else:
            log.error("console: a request the daemon has no act for, not acted on: %.200r", req)

    async def watchlist_request(self, req: dict[str, Any]) -> None:
        """Act on one add or removal from the console.

        The request is {"op": "watchlist", "action", "ticker", "id"}, answered with the
        watchlist record (watchlist_message), which the writer stores and the console receives.
        A future is not added (A_FUTURE): the list's tickers are asked for on the stock services
        and by the chain sweep. An added ticker is checked first with one /quotes request
        (check_ticker), sent again
        while Schwab refuses or fails it (AGENTS.md rule 3's waits), and added only when Schwab
        quotes it; an answer that is still no answer (NOT_ANSWERED) is said with its status, never
        as Schwab's word that it does not quote the ticker. On the list, Schwab is asked for it at
        once on every service and by the chain sweep, and a removed one is asked for no more. A
        change of the list is sent to every page at once, in its beat (live_ui.watchlist_changed).
        """
        ticker, rid = ticker_storage_key(str(req["ticker"])), req["id"]
        status_code = quotes = None

        def told(outcome: str, **answered: Any) -> None:  # the list now, what happened, at once
            self.bus.publish(
                *watchlist_message(
                    self.watchlist,
                    outcome=outcome,
                    ticker=ticker,
                    request_id=rid,
                    handled_ts=self.clock(),
                    **answered,
                )
            )

        if req["action"] == "remove":
            if ticker not in self.watchlist:
                told(NOT_ON_LIST)
                return
            self.watchlist, outcome = [t for t in self.watchlist if t != ticker], REMOVED
            for held in (self._chains, self._ranked, self._ladders, self._windows):
                held.pop(ticker, None)  # added again, it waits for its next chain
            self._keep_options()
        else:
            if ticker in self.watchlist:
                told(ON_LIST)
                return
            if is_future(ticker):  # every watchlist ticker is asked for on the stock services
                told(A_FUTURE)
                return
            try:
                client = self.schwab_client()
                # sent again while Schwab refuses it or fails it, on rule 3's waits; the stop
                # ends them (the session's)
                resp = await asyncio.to_thread(
                    asked_again_if_refused,
                    partial(safe_get_quotes, client, [ticker]),
                    client.feed_session.ending,
                    not_answered,
                )
                quoted, status_code, quotes = check_ticker(resp, ticker)
            except Exception as e:  # the check could not be made: not added, and why
                log.warning(
                    "watchlist: %s not checked: %s: %s", ticker, type(e).__name__, e, exc_info=True
                )
                told(NOT_CHECKED, quotes=f"{type(e).__name__}: {e}")
                return
            if not quoted:
                log.warning(
                    "watchlist: %s not added: Schwab's /quotes answered %s: %s",
                    ticker,
                    status_code,
                    json.dumps(quotes),
                )
                said = INVALID if status_code == HTTPStatus.OK else NOT_ANSWERED
                told(said, status_code=status_code, quotes=quotes)
                return
            if ticker in self.watchlist:  # added by another request during the check
                told(ON_LIST)
                return
            self.watchlist, outcome = [*self.watchlist, ticker], ADDED
        log.info("watchlist: %s %s; the list: %s", ticker, outcome, ",".join(self.watchlist))
        if self.chains is not None:
            self.chains.watchlist = list(self.watchlist)
        self.pick_options()  # every ticker's share changes with the list
        self.connection.ask()
        told(outcome, status_code=status_code, quotes=quotes)
        watchlist_changed(server.app.state)  # the pages' beat carries the list now

    def option_record(self, symbol: str) -> LevelOneRecord | None:
        """Return `symbol`'s current LEVELONE_OPTIONS record on the bus, (topic, record).

        It is returned while this connection holds the contract on LEVELONE_OPTIONS and every
        Greek the record carries was received in this hold; None otherwise. The chain sweep reads
        each contract's Greeks from it, and asks the quotes endpoint for every contract it returns
        None for: an ended hold's record stands on the bus (its last values, D5), but its Greeks
        are never taken as this hold's.
        """
        since = self.connection.held_since("LEVELONE_OPTIONS", symbol)
        record = self.bus.current.get(held_key("LEVELONE_OPTIONS", symbol))
        if since is None or record is None:
            return None
        received = record[1]["field_ts"]
        greeks = [received[f.upper()][1] for f in GREEK_FIELDS if f.upper() in received]
        return record if all(t >= since for t in greeks) else None

    def status(self, now: float) -> lmp.DaemonStatus:
        """Return what the console and browsers are told every second (live_ui's beat).

        It is taken at `now` (`status_ts`), which the page's formatter shows as the header's clock
        and day (static/js/ed-format.js).
        It carries the console's counts of the bus records it failed to apply and of its tick
        callback's failures (console_feed.Feed).
        """
        # open while a stream exists and Schwab sent a frame within DEAD_SEC; why not, only when not
        socket_open = self.connection.socket_open(now)
        session = session_label(datetime.fromtimestamp(now, ET))
        return {
            "status_ts": now,
            "market_session": session,
            "market_session_text": time_et.SESSION_WORDS[session],
            "schwab_socket_open": socket_open,
            "schwab_down": None if socket_open else self.connection.schwab_down,
            "watchlist": list(self.watchlist),
            "chain_round_sec": self.chains.round_sec if self.chains is not None else None,
            "chains_began": self.chains.began if self.chains is not None else None,
            "chains_waiting": self.chains.waiting if self.chains is not None else None,
            "held_symbols": {k: sorted(v) for k, v in self.connection.held.items()},
            "health": self.health.report(now),
            "writer": self.writer.status() if self.writer is not None else None,
            "sign_in": None if self.chains is None else _sign_in(self.chains.wait),
            "apply_failures": console_feed.FEED.apply_failures,
            "tick_failures": console_feed.FEED.tick_failures,
        }

    async def run(self, schwab_client: Callable[[], FeedClient], stop: asyncio.Event) -> None:
        """Run the stream connection until stop (Connection.run: it reconnects with backoff).

        It runs on the daemon's one Schwab client (`schwab_client()`), which also makes the
        watchlist's checks.
        """
        self.schwab_client = schwab_client
        await self.connection.run(schwab_client, stop)


# ---------------------------------------------------------------------------- process


#: days of the daemon's log kept, one file a day (the operator's setting)
LOG_DAYS_KEPT = 45


class DailyLog(logging.StreamHandler[TextIO]):
    """The daemon's log in `folder`, one file a day (runtime_layout.daemon_log_path).

    Days go by each line's own time: the first line of a day opens that day's file, then the
    files past the newest LOG_DAYS_KEPT are deleted. No file is renamed, so another process
    holding one open never stops a line; a file it cannot delete (held open) is logged and tried
    again the next day. A day's file the disk will not open goes to logging's own error report
    (handleError, as any failed line does), never to the code that logged; the next line tries
    it again.
    """

    def __init__(self, folder: Path):
        super().__init__()
        self.folder, self.day = folder, None

    def emit(self, record: logging.LogRecord) -> None:
        day = date.fromtimestamp(record.created)
        if day != self.day:
            try:
                self._open(day)
            except OSError:
                self.handleError(record)
                return
        super().emit(record)

    def _open(self, day: date) -> None:
        stream = open(runtime_layout.daemon_log_path(self.folder, day), "a", encoding="utf-8")
        if self.day is not None:
            self.stream.close()
        self.day, self.stream = day, stream
        for old in sorted(self.folder.glob("stream_capture.????-??-??.log"))[:-LOG_DAYS_KEPT]:
            try:
                old.unlink()
            except OSError as e:
                log.warning(
                    "log: %s not deleted, tried again the next day: %s: %s",
                    old.name,
                    type(e).__name__,
                    e,
                )

    def close(self) -> None:
        self.acquire()  # logging.Handler's own lock, as StreamHandler.flush takes it
        try:
            if self.day is not None:
                self.stream.close()
        finally:
            self.release()
        super().close()


def stop_on_interrupt(stop: asyncio.Event, loop: asyncio.AbstractEventLoop) -> None:
    """Make Ctrl+C (or Ctrl+Break) in the program's window ask for its one clean stop.

    It is the one `launch.py stop` asks for (stop_on_request): everything held is written, then
    it exits EXIT_STOPPED and its window closes. A second press ends it at once
    (KeyboardInterrupt, main).
    """

    def interrupted(_signum: int, _frame: FrameType | None) -> None:
        log.warning("Ctrl+C: stopping cleanly; press it again to end at once")
        for sig in INTERRUPTS:
            signal.signal(sig, signal.default_int_handler)
        loop.call_soon_threadsafe(stop.set)

    for sig in INTERRUPTS:
        signal.signal(sig, interrupted)


#: how long the stop request's waiter waits at a time (stop_on_request)
STOP_WAIT_SEC = 0.25


async def stop_on_request(stop: asyncio.Event, request: StopRequest) -> None:
    """Wait on the program's stop request and, once asked, set the program's one stop.

    This is the one waiter on the request (program_lock.StopRequest, which launch.py stop sets);
    the stop it sets is the one Ctrl+C sets, so everything held is written and the program exits
    EXIT_STOPPED. It waits STOP_WAIT_SEC at a time on a thread of its own, never one of the
    loop's shared threads, which the pages' panels and the chain sweep can all hold; a stop from
    anywhere else ends it within that wait; a request asked twice stops it once.
    """
    loop = asyncio.get_running_loop()
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="stop request") as own:
        while not stop.is_set():
            if await loop.run_in_executor(own, request.wait, STOP_WAIT_SEC):
                log.info("capture daemon: stop requested (launch.py stop)")
                stop.set()


#: the window's interrupts: Ctrl+C, and Ctrl+Break where Windows has it
INTERRUPTS = (signal.SIGINT, signal.SIGBREAK) if sys.platform == "win32" else (signal.SIGINT,)


def _start_log() -> logging.handlers.QueueListener:
    """Send every line, with its time to the millisecond, to the day's log file and the window.

    The file is runtime_layout.daemon_log_path under <runtime>/logs, written as the line is
    logged. The window is the error output (the daemon runs under `python` in it), written by a
    thread of its own from a queue (logging.handlers.QueueListener), so a window that holds its
    writes (a selection the operator makes to read it, a slow console) never stops the daemon: no
    line waits on it. From here an error reaches both (main logs one that ends the daemon).
    WINDOW_ONLY's lines go to the window alone: what Schwab streamed is recorded in
    the database, not a second time in the file. Returns the window's writer, which the program
    stops as it ends (main), and an interpreter's exit otherwise.
    """
    folder = runtime_layout.logs_dir()
    folder.mkdir(parents=True, exist_ok=True)
    window: queue.SimpleQueue[logging.LogRecord] = queue.SimpleQueue()
    day = DailyLog(folder)
    day.addFilter(lambda record: record.name != WINDOW_ONLY.name)
    logging.basicConfig(
        level=logging.INFO,
        handlers=[day, logging.handlers.QueueHandler(window)],
        format="%(asctime)s.%(msecs)03d %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    writer = logging.handlers.QueueListener(window, logging.StreamHandler())
    writer.start()
    # at exit the writer prints every line still queued, then ends: none is lost with the process
    atexit.register(writer.stop)
    logging.getLogger("httpx2").setLevel(logging.WARNING)  # each request's line is log_request's
    return writer


#: the count of middle-generation collections gc.set_threshold takes before the oldest generation
#: is looked at, at the largest it takes (a C int): no session reaches it
NO_FULL_COLLECTION = 2**31 - 1


def set_collector() -> None:
    """Set Python's collector so its full collection does not run by itself in the session.

    A full collection stops every thread while it visits every long-lived object the program
    holds, and the program replaces long-lived objects all session, which is what sets one off
    (docs/SOURCES.md: cpython-gc-design, python-gc-module). The young and middle generations
    keep Python's own thresholds; the oldest is collected once after each close
    (collect_after_close). The log's line carries the thresholds read back from the collector.
    """
    young, middle, _oldest = gc.get_threshold()
    gc.set_threshold(young, middle, NO_FULL_COLLECTION)
    log.info(
        "garbage collection: thresholds %d, %d, %d: no full collection in the session, one "
        "after each close",
        *gc.get_threshold(),
    )


#: the timer the program asks Windows for, in milliseconds: the finest timeBeginPeriod takes
TIMER_MS = 1


def set_timer() -> None:
    """Ask Windows for a 1 ms timer for this program, so a timed wait ends when it is due.

    A thread that wants the interpreter waits Python's switch interval (5 ms), then asks the
    thread that holds it to let go; Windows ends a timed wait on its timer's next tick, and a
    process that asked for nothing finer has the default's, 15.6 ms (docs/SOURCES.md:
    cpython-gil-timed-wait, windows-timer-resolution). So every wait for the interpreter, at
    each array step, each hand-over between threads and each answer from a socket, took a tick
    here (measured 2026-12-29 beside one busy thread and beside three: one array sum 15.6 and
    62.5 ms at the median as started, 0.2 and 16.8 ms with the timer asked; a matrix frame of
    SPY's captured day 0.39 and 0.86 s, then 0.33 and 0.51 s; the stream's reader no further
    behind at twice the 2026-12-24 open's rate beside three pricing threads, 0.25 to 0.28 s
    either way). The request is this process's alone and ends with it (since Windows 10, version
    2004, it "no longer affects global timer resolution"); an interpreter that ends the ordinary
    way gives it back first, as Microsoft asks. Another system keeps its waits to the
    millisecond by itself and is asked nothing. The log's line says which.
    """
    if sys.platform != "win32":
        log.info("timer: this system's own")
        return
    winmm = ctypes.WinDLL("winmm")
    if winmm.timeBeginPeriod(TIMER_MS):  # TIMERR_NOCANDO: finer than this system gives
        log.warning("timer: Windows refused %d ms ticks: a timed wait ends on its own", TIMER_MS)
        return
    atexit.register(winmm.timeEndPeriod, TIMER_MS)
    log.info("timer: Windows gives this program %d ms ticks", TIMER_MS)


FEED_STATUS_EVERY_SEC = 60.0


async def record_feed_status(
    daemon: Daemon, stop: asyncio.Event, every: float = FEED_STATUS_EVERY_SEC
) -> None:
    """Record every `every` seconds (once a minute) the status of each Schwab feed.

    Per feed: checked at X (the same X for every feed), is the socket open, when Schwab last
    sent anything, how many symbols are subscribed, and when this feed last carried data -- so a
    quiet feed and a dead one read differently in the database.
    """
    while True:
        now = daemon.connection.clock()
        try:
            stream = daemon.connection.stream
            last_frame = stream.last_frame_ts if stream is not None else None
            st = daemon.status(now)
            for svc in SERVICES:
                daemon.bus.publish(
                    f"feedstatus.{svc}",
                    {
                        "checked_ts": now,
                        "feed_service": svc,
                        "schwab_socket_open": st["schwab_socket_open"],
                        "schwab_last_frame_ts": last_frame,
                        "symbols_held": len(daemon.connection.held[svc]),
                        "last_data_ts": daemon.health.last(svc),
                    },
                )
        except Exception as e:  # this round's rows are missing and the log says why; the next
            # round still runs (the console's status line reports the record's age)
            log.warning("feed status round failed: %s: %s", type(e).__name__, e, exc_info=True)
        if await time_et.set_within(stop, every):
            return


class _PagesServer(uvicorn.Server):
    """The console's web server inside this program.

    The program's interrupt handler
    (INTERRUPTS) is the one stop, so the server takes no signal of its own: uvicorn's would stop
    the pages first and wait out every open page before the program heard it.
    """

    @override
    @contextlib.contextmanager
    def capture_signals(self):
        yield


class _Pages(TypedDict):
    """The uvicorn settings the console's web server is given (PAGES)."""

    timeout_graceful_shutdown: int
    log_config: None
    access_log: bool
    ws: type[PageSocket]
    ws_per_message_deflate: bool


#: the console's web server's settings (serve_console): each page request is not the window's
#: (PUSH and REQUEST lines are); the page's socket (/ws) drops a page that stops reading
#: (live_ui.PageSocket) and sends its frames uncompressed
PAGES: _Pages = {
    "timeout_graceful_shutdown": 10,
    "log_config": None,
    "access_log": False,
    "ws": PageSocket,
    "ws_per_message_deflate": False,
}


#: the seconds of the record a start reads back a step (db.each_stored_block), each block about
#: 15 MB of text in regular hours: a minute of the option stream is about 27,000 messages, an hour
#: of the watchlist's stock quotes about 30,000 (2026-12-24), an hour of the look-back's
#: checkpoints 60 of about 0.1 MB each, written as hex (2026-12-29)
OPTION_BLOCK_SEC = 60.0
QUOTE_BLOCK_SEC = 3600.0
CHECKPOINT_BLOCK_SEC = 3600.0
#: a block of the look-back's checkpoints as a start reads them back (restore_look_back): its
#: rows as one JSON array, each one's stored bytes as hex
CHECKPOINTS_READ = (
    "SELECT json_group_array(json_array(cut_ts, previous_cut_ts, hex(look_back_changes))) FROM ("
    "SELECT cut_ts, previous_cut_ts, look_back_changes FROM lookback_checkpoints "
    "WHERE cut_ts >= ? AND cut_ts < ? ORDER BY cut_ts)"
)


def restore_look_back(db_path: str | Path, started: float, clock: Callable[[], float]) -> None:
    """Rebuild the option contracts' look-back records at a start, as they stood at its stop.

    The checkpoints of `started`'s ET day (lookback_checkpoints, the Recorder's: AGENTS.md rule
    6's one read of the record by the live program) rebuild the records to the newest one's cut
    (state.restore_look_back_records). They are read an hour a step, each one's stored bytes
    as hex (db.each_stored_block: a row a step gives up Python's lock at every row; measured
    2026-12-29 on that day's 1,193 checkpoints beside two busy threads, 62 s a row a step and
    5 s an hour a step, the same rows to the byte). Each LEVELONE_OPTIONS message the Recorder
    kept from that cut until this run began (`started`) is then put on a bus of its own as the
    stream put it
    (feed.connection.bus_message), its contract's record begun from the checkpoint's seed
    (stream_spine.seeded), and taken into the look-back alone (state.take_look_back): it is read
    as it was live, and never recorded again. One received at the cut that the checkpoint holds
    restates what its seed holds and adds nothing (a step is a rise of TOTAL_VOLUME), so where the
    cut fell among the messages received with it makes no difference. A contract's seed is read
    only when the replay reaches it (_seed), so a start reads the seeds of the contracts it
    replays, never the day's. No checkpoint of the day: nothing is restored, and the records begin
    with this run. None of this run's own versions is taken until it ends
    (streaming.restore_records). Timed on `clock`, and logged.
    """
    began = clock()
    of = et_date(started)
    day = of.isoformat()
    restored = restore_look_back_records(
        (
            (cut_ts, previous_cut_ts, bytes.fromhex(stored))
            for cut_ts, previous_cut_ts, stored in db.each_stored_block(
                db_path,
                "lookback_checkpoints",
                CHECKPOINTS_READ,
                (datetime(of.year, of.month, of.day, tzinfo=ET).timestamp(), started),
                CHECKPOINT_BLOCK_SEC,
            )
        ),
        day,
    )
    if restored is None:
        log.info("look-back: no checkpoint of %s: its records begin with this run", day)
        return
    cut, seeded_at = restored
    bus = MessageBus()
    reader = bus.subscribe("", policy=LATEST)  # before the seeds: they are no message
    begun: set[str] = set()
    stored_seeds: dict[float, dict[str, LookBackSeed]] = {}
    replayed = 0
    for ts_recv, key, content, timestamp in db.each_stored_block(
        db_path,
        "stream_options_quotes_raw",
        "SELECT json_group_array(json_array(ts_recv, key, content, timestamp)) FROM ("
        "SELECT ts_recv, key, content, timestamp FROM stream_options_quotes_raw "
        "WHERE ts_recv >= ? AND ts_recv < ? ORDER BY ts_recv, rowid)",
        (cut, started),
        OPTION_BLOCK_SEC,
    ):
        if key not in begun:  # its record begun from its seed, before its first message
            begun.add(key)
            seed = _seed(db_path, day, key, seeded_at, stored_seeds)
            if seed is not None:
                bus.current[held_key("LEVELONE_OPTIONS", key)] = (f"optquote.{key}", seeded(seed))
        kind, msg = bus_message("LEVELONE_OPTIONS", key, json.loads(content), timestamp, ts_recv)
        bus.publish(f"{kind}.{key}", msg)
        for record in reader.taken(len(reader.changed)):
            take_look_back(record)
        replayed += 1
    log.info(
        "look-back: %s's records restored to %s and %d messages since replayed, in %.1f s",
        day,
        ct_label(cut),
        replayed,
        clock() - began,
    )


def _seed(
    db_path: str | Path,
    day: str,
    key: str,
    seeded_at: dict[str, float],
    stored_seeds: dict[float, dict[str, LookBackSeed]],
) -> LookBackSeed | None:
    """Return contract `key`'s seed as of the restored cut (state.OrderFlowState.restore).

    From the seeds column of the checkpoint it last changed in (`seeded_at`), read once a
    checkpoint and kept in `stored_seeds`. None for a contract no checkpoint restored holds:
    its record begins with its first message replayed.
    """
    if key not in seeded_at:
        return None
    at = seeded_at[key]
    if at not in stored_seeds:
        ((stored,),) = db.stored_rows(
            db_path,
            "lookback_checkpoints",
            "SELECT look_back_seeds FROM lookback_checkpoints WHERE cut_et_date = ? AND cut_ts = ?",
            day,
            at,
        )
        stored_seeds[at] = decode_json_blob(stored)
    return stored_seeds[at][key]


def replay_quotes(db_path: str | Path, started: float, clock: Callable[[], float]) -> None:
    """Take the ET day's recorded LEVELONE_EQUITIES messages before `started` into the quote steps.

    At a start (AGENTS.md rule 6), so a price's response is read against the day's minutes, not
    this run's. The stocks' records begin from the newest the day's look-back checkpoints kept
    whole (state.OrderFlowState.stocks_kept, one every STOCKS_KEPT_SEC), each stock's record on
    the bus as of that cut, and the messages received after the cut are replayed; with none
    kept, the day's from its midnight in ET. Each is put on a bus of its own as the stream put it
    (feed.connection.bus_message), so each stock's record is whole as it was live, and its
    version taken into the quote steps alone (state.take_recorded_quote): no print, never
    recorded again. None of this run's own versions is taken until it ends
    (streaming.restore_records). Timed on `clock`, and logged.
    """
    began = clock()
    day = et_date(started)
    since = datetime(day.year, day.month, day.day, tzinfo=ET).timestamp()
    bus = MessageBus()
    reader = bus.subscribe("", policy=LATEST)
    for (stored,) in db.stored_rows(
        db_path,
        "lookback_checkpoints",
        "SELECT look_back_stocks FROM lookback_checkpoints WHERE cut_et_date = ? "
        "AND look_back_stocks IS NOT NULL ORDER BY cut_ts DESC LIMIT 1",
        day.isoformat(),
    ):
        cut, records = restore_stock_records(decode_text_blob(stored))
        since = math.nextafter(cut, math.inf)  # the quotes received after the cut
        for topic, version in records:  # each record as of the cut, before its messages
            bus.current[held_key("LEVELONE_EQUITIES", topic_key(topic))] = (topic, version)
        log.info("quote steps: the stocks' records restored to %s", ct_label(cut))
    replayed = 0
    for ts_recv, key, content, timestamp in db.each_stored_block(
        db_path,
        "stream_quotes_raw",
        "SELECT json_group_array(json_array(ts_recv, key, content, timestamp)) FROM ("
        "SELECT ts_recv, key, content, timestamp FROM stream_quotes_raw "
        "WHERE ts_recv >= ? AND ts_recv < ? ORDER BY ts_recv, rowid)",
        (since, started),
        QUOTE_BLOCK_SEC,
    ):
        kind, msg = bus_message("LEVELONE_EQUITIES", key, json.loads(content), timestamp, ts_recv)
        bus.publish(f"{kind}.{key}", msg)
        for record in reader.taken(len(reader.changed)):
            take_recorded_quote(record)
        replayed += 1
    log.info(
        "quote steps: %d of the day's stock quotes replayed, in %.1f s",
        replayed,
        clock() - began,
    )


async def serve_console(
    daemon: Daemon, writer: CaptureWriter, stop: asyncio.Event, sock: socket.socket
) -> None:
    """Serve the console's pages and routes (server.app) and the page's socket until `stop`.

    The page's socket is on `sock`. They read the daemon's one bus (console_feed.bind_daemon):
    one program, one copy of every value, its look-back records and its stocks' quote steps
    restored from the record first, in turn (restore_look_back, replay_quotes, of the messages
    before this run's start), before its reader of the bus, its other services and the Schwab
    connection start (console_feed.restore_records: each replay alone has Python's lock), and
    the look-back checkpointed to it (the Recorder's CaptureWriter.checkpoint). The program's
    services beside the pages start before them and stop after them (server.start_services,
    stop_services): this, the program's one start, owns them, not the web app's lifespan, which
    every test client of server.app runs.
    """
    started = daemon.clock()
    console_feed.bind_daemon(
        daemon, on_checkpoint=writer.checkpoint, on_read_change=writer.level_read
    )
    console_feed.restore_records(
        (
            ("LEVELONE_OPTIONS", partial(restore_look_back, writer.db_path, started, daemon.clock)),
            ("LEVELONE_EQUITIES", partial(replay_quotes, writer.db_path, started, daemon.clock)),
        )
    )
    server.start_services()  # the recorded sessions, the levels loop and the bar writer
    try:
        web = _PagesServer(uvicorn.Config(server.app, **PAGES))
        host, port = sock.getsockname()[:2]
        log.info("console: serving the pages on http://%s:%s", host, port)
        serving = asyncio.create_task(web.serve(sockets=[sock]), name="console web server")
        await asyncio.wait(
            {serving, asyncio.ensure_future(stop.wait())}, return_when="FIRST_COMPLETED"
        )
        web.should_exit = True
        await serving
    finally:
        server.stop_services()


#: the daemon's window alone (_start_log), never its log file
WINDOW_ONLY = logging.getLogger("capture.window")

#: each streamed bus topic kind -> the Schwab service it is (a book message names its own); each
#: message holds Schwab's item as sent as its `content`
STREAM_ITEM = {
    "quote": "LEVELONE_EQUITIES",
    "bar1m": "CHART_EQUITY",
    "optquote": "LEVELONE_OPTIONS",
    "news": "NEWS_HEADLINE",
    "futquote": "LEVELONE_FUTURES",
    "futbar1m": "CHART_FUTURES",
    "book": None,
}


def pushed_fields(item: dict[str, Any]) -> str:
    """Return one pushed Schwab item, readable on one line.

    Each field Schwab sent in it is shown, a single value as sent, a list (a book's levels) as
    how many it holds.
    """
    return ", ".join(
        f"{k} [{len(cast(list[Any], v))}]" if isinstance(v, list) else f"{k} {v}"
        for k, v in item.items()
        if k != "key"
    )


async def show_stream(bus: MessageBus, stop: asyncio.Event, every: float = 1.0) -> None:
    """Show the stream in the daemon's window, every `every` seconds.

    Per Schwab service: the messages Schwab pushed
    (PUSH: none of it was asked for; the REQUEST lines are the REST calls), how many symbols they
    came for, and the newest one's fields as Schwab sent them (pushed_fields), so the operator
    can watch what the stream carries.
    """
    sub = bus.subscribe("", policy=LOG)
    try:
        while not stop.is_set():
            await asyncio.sleep(every)
            seen: dict[str, list[Any]] = {}
            while not sub.queue.empty():
                topic, msg = sub.queue.get_nowait()
                kind, key = topic.partition(".")[0], topic_key(topic)
                if kind not in STREAM_ITEM:
                    continue
                service = STREAM_ITEM[kind]
                if service is None:
                    service = msg["service"]
                if service not in seen:
                    seen[service] = [0, set(), None]
                entry = seen[service]
                entry[0] += 1
                entry[1].add(key)
                entry[2] = (key, msg["content"])
            for service, (n, symbols, (symbol, item)) in sorted(seen.items()):
                WINDOW_ONLY.info(
                    "PUSH %s: %d messages, %d symbols | newest %s: %s",
                    service,
                    n,
                    len(symbols),
                    symbol,
                    pushed_fields(item),
                )
    finally:
        bus.unsubscribe(sub)


#: trading sessions the stream's tables keep (the operator's setting, for the disk's size:
#: docs/decisions.md, message 606), and how often keep_sessions
#: and collect_after_close look
SESSIONS_KEPT = 5
KEEP_EVERY_SEC = 60.0


def _last_option_close(now: datetime) -> datetime | None:
    """Return the last option market's newest close, while every option market is closed.

    None while one is open at `now`, while today's market is unknown (Schwab's /markets answer
    for today is not held), and when no window held has ended.
    """
    return options_closed_at(now) if option_market_open(now) is False else None


async def keep_sessions(
    writer: CaptureWriter,
    clock: Callable[[], float],
    stop: asyncio.Event,
    every: float = KEEP_EVERY_SEC,
) -> None:
    """Keep the newest SESSIONS_KEPT sessions, once after each close of the last option market.

    Once after each close of the last option market (time_et.options_closed_at), the writer
    removes every row received before the newest SESSIONS_KEPT sessions began
    (time_et.sessions_since, from Schwab's /markets answers; CaptureWriter.prune). While today's
    market is unknown or open, or fewer sessions are held, nothing is removed: never on a
    guess, and the log says so once for that close. It looks every `every` seconds until `stop`.
    """
    kept_for = warned_for = None
    while True:
        now = datetime.fromtimestamp(clock(), ET)
        closed = _last_option_close(now)
        if closed is not None and closed != kept_for:
            since = sessions_since(now, SESSIONS_KEPT)
            if since is not None:
                writer.prune(since.timestamp())
                log.info(
                    "keep: removing rows received before %s (the newest %d sessions stay)",
                    ct_label(since.timestamp()),
                    SESSIONS_KEPT,
                )
                kept_for = closed
            elif closed != warned_for:
                log.warning(
                    "keep: fewer than %d sessions held from Schwab's /markets; nothing removed",
                    SESSIONS_KEPT,
                )
                warned_for = closed
        if await time_et.set_within(stop, every):
            return


def collect_garbage(clock: Callable[[], float]) -> None:
    """Run one full garbage collection and log how long it took and what it found.

    Freed: the unreachable objects it collected. Not freed: those it found and could not free
    (Python keeps them in gc.garbage). Both are the oldest generation's own counts
    (gc.get_stats), which a full collection adds to.
    """
    before, began = gc.get_stats()[-1], clock()
    gc.collect()
    after = gc.get_stats()[-1]
    log.info(
        "garbage collection after the close: %.2f s, %d objects freed, %d it could not free",
        clock() - began,
        after["collected"] - before["collected"],
        after["uncollectable"] - before["uncollectable"],
    )


async def collect_after_close(
    clock: Callable[[], float], stop: asyncio.Event, every: float = KEEP_EVERY_SEC
) -> None:
    """Run one full garbage collection after each close of the last option market.

    The session runs with none (set_collector), so what only a full collection frees waits for
    this one. A close the program was not running for needs none: a program that has just
    started holds nothing a session left. Nor does a day with no session, or a stop: the
    process's memory goes back with it.
    """
    collected = clock()  # nothing is left to collect up to here: the start, then each close
    while True:
        closed = _last_option_close(datetime.fromtimestamp(clock(), ET))
        if closed is not None and closed.timestamp() > collected:
            collect_garbage(clock)
            collected = closed.timestamp()
        if await time_et.set_within(stop, every):
            return


def _worker_ended(worker: asyncio.Future[None]) -> None:
    """Handle the chain sweep's end: one that ended on an error is logged with its traceback."""
    if not worker.cancelled() and worker.exception() is not None:
        e = worker.exception()
        log.error("chain sweep: ended on %s: %s", type(e).__name__, e, exc_info=e)


async def run_chains(
    daemon: Daemon,
    db_path: Path | str,
    schwab_client: Callable[[], FeedClient],
    stop: asyncio.Event,
    *,
    failures: CaptureWriter,
) -> None:
    """Run the chain sweep (feed.chain_sweep.ChainSweep) on its own thread.

    So the stream never waits on a chain; each chain is read in the levels' pricing queue
    (read_in_turn) and each of its parts published on the event loop, and
    the bus keeps each ticker's newest whole chain (stream_spine.MessageBus._chain). The sweep
    reads
    each option's LEVELONE_OPTIONS record from the bus for its Greeks. A chain whose history write
    fails is kept by `failures`, the daemon's writer (its failures ride the heartbeat). A sweep
    that ends on an error is logged with it (_worker_ended): its thread has no error output of
    its own to reach. It ends with the sweep.
    """
    loop = asyncio.get_running_loop()
    halt = threading.Event()
    sweep = ChainSweep(
        db_path,
        daemon.watchlist,
        lambda topic, msg: loop.call_soon_threadsafe(daemon.bus.publish, topic, msg),
        failures=failures,
        streamed=daemon.option_record,
        shown=daemon.shown,
        read=read_in_turn,
    )
    daemon.chains = sweep
    worker = loop.run_in_executor(None, sweep.work, schwab_client, halt)
    worker.add_done_callback(_worker_ended)
    stopped = asyncio.ensure_future(stop.wait())
    try:
        await asyncio.wait({worker, stopped}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stopped.cancel()
        halt.set()
        await asyncio.gather(worker, return_exceptions=True)


class OneSchwabClient:
    """The daemon's one Schwab client, for the stream and every chain request.

    Called, it returns it: built (`build()`, a SchwabClientState) when first asked for, then
    kept for the daemon's life. Its session is the one owner of the token: it refreshes it (one
    refresh at a time, schwab_client.OneRefreshSession) and writes it to the token file. A build
    that fails raises, and the next ask builds again; a built client is never replaced. The
    daemon's stop ends its waits for Schwab's server errors (end_waits).
    """

    def __init__(self, build: Callable[[], SchwabClientState]) -> None:
        self._build = build
        self._built: list[FeedClient] = []
        self._building = threading.Lock()

    def __call__(self) -> FeedClient:
        with self._building:
            if not self._built:
                state = self._build()
                if not state.ok or state.client is None:
                    raise ConnectionError(f"no Schwab client ({state.message})")
                self._built.append(state.client)
            return self._built[0]

    def end_waits(self) -> None:
        """End the built client's waits for Schwab's server errors (schwab_client.end_waits)."""
        with self._building:
            for client in self._built:
                end_waits(client)


def open_sockets() -> socket.socket:
    """Open the program's one listening socket before anything serves it.

    It serves the console's pages and the page's price socket (/ws), on the port ED_CONSOLE_PORT
    names, read as it opens (a test's program: a free port of its own). The port it holds is
    known at once (port 0: the system's pick as it binds, no gap for another program to take it).
    A port another program holds ends the start here, naming it.
    """
    return socket.create_server((CONSOLE_HOST, int(os.environ.get("ED_CONSOLE_PORT", "8000"))))


async def run(lock_fd: int, request: StopRequest) -> int:
    """Run the whole daemon until the stop.

    The stop is Ctrl+C in its window (stop_on_interrupt) or its stop `request` set by launch.py
    stop (stop_on_request). Its writer, its web server, the price rows' beat, the chain sweep,
    the market follower, the stop request's waiter and the Schwab connection each run until the
    stop; one that ends first ends the daemon with an error naming it, which
    its window runs again (launch.window). The port its socket holds goes in its lock (`lock_fd`),
    where launch.py reads it.
    """
    pages = open_sockets()
    record_ports(lock_fd, Ports(console=pages.getsockname()[1]))
    load_dotenv_file()
    cfg = build_config()
    schwab_client = OneSchwabClient(
        lambda: build_client_from_token(
            api_key=cfg.api_key, app_secret=cfg.app_secret, token_path=cfg.token_path
        )
    )
    stop = asyncio.Event()
    stop_on_interrupt(stop, asyncio.get_running_loop())
    bus, health = MessageBus(), HealthRegistry()
    writer = CaptureWriter()
    daemon = Daemon(
        bus,
        health,
        stored_watchlist(writer.db_path),
        limits=stored_limits(writer.db_path),
        on_page=lambda: selected(server.app.state),
        picked=lambda: picked(server.app.state),
    )
    daemon.writer = writer
    writer.saves = daemon.saves
    wsub = bus.subscribe("", policy=LOG)  # the record of every message
    tasks = [
        asyncio.create_task(writer.run(wsub, stop=stop), name="writer"),
        asyncio.create_task(
            run_chains(daemon, writer.db_path, schwab_client, stop, failures=writer),
            name="chain sweep",
        ),
        asyncio.create_task(record_feed_status(daemon, stop), name="feed status"),
        asyncio.create_task(show_stream(bus, stop), name="stream window"),
        asyncio.create_task(keep_sessions(writer, daemon.clock, stop), name="keep"),
        asyncio.create_task(collect_after_close(daemon.clock, stop), name="collection"),
        asyncio.create_task(daemon.follow_market(stop), name="market follower"),
        asyncio.create_task(
            serve_live_ui(
                stop,
                state=server.app.state,
                heartbeat_fn=daemon.status,
                panels=server.PAGE_PANELS,
                priced=server.PRICED_PANELS,
                on_select=daemon.page_selected,
                running_commit=server.RUNNING_COMMIT,
                lane=server.panel_frames,
            ),
            name="live ui",
        ),
        asyncio.create_task(serve_console(daemon, writer, stop, pages), name="console"),
        asyncio.create_task(stop_on_request(stop, request), name="stop request"),
    ]
    # the option rule takes each ticker's stored chain as the connection starts: its contracts
    # are asked for as soon as its price arrives (Daemon.take_stored_chains); it ends when taken
    stored = asyncio.create_task(daemon.take_stored_chains(writer.db_path), name="stored chains")
    stored.add_done_callback(_stored_chains_ended)
    try:
        await asyncio.sleep(0)  # servers subscribe before the first message
        tasks.append(asyncio.create_task(daemon.run(schwab_client, stop), name="schwab connection"))
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        ended = None if stop.is_set() else done.pop()
    finally:
        stop.set()
        schwab_client.end_waits()  # no request waits on Schwab's server errors past the stop
        stored.cancel()  # a start stopped before every stored chain was taken
        await asyncio.gather(*tasks, stored, return_exceptions=True)
        server.stop_pricing()  # the Recorder has ended: the pricing still queued is let go
    if ended is not None:
        raise RuntimeError(
            f"the capture daemon's {ended.get_name()} ended before the stop"
        ) from ended.exception()
    return EXIT_STOPPED


def main() -> int:
    if sys.argv[1:]:  # everything it needs comes from the console; no switch can move it
        print(f"the capture daemon takes no arguments (got {sys.argv[1:]})", file=sys.stderr)
        return EXIT_REFUSED
    # a worktree must not run a live daemon against production's runtime
    binding = runtime_layout.live_binding_error()
    if binding is not None:
        print(f"CAPTURE DAEMON REFUSED: {binding}", file=sys.stderr, flush=True)
        return EXIT_REFUSED
    window = _start_log()
    set_collector()  # before the program holds anything large
    set_timer()
    request = StopRequest()  # before the lock: a program the lock names can always be asked
    try:
        fd, lock = acquire_owner_lock()
        try:
            return asyncio.run(run(fd, request))
        except KeyboardInterrupt:
            log.info("capture daemon: stopped by Ctrl+C in its window")
            return 0
        except BaseException:
            log.exception("capture daemon: ended by an error")
            raise
        finally:
            release_owner_lock(fd, lock)
    finally:
        request.close()
        window.stop()  # every line still queued is printed in the window


def end(code: int) -> NoReturn:
    """End the program's process with `code` once main has returned: nothing is left to write.

    main returns once every task has ended, the Recorder has written and committed everything
    delivered before the stop and its thread is joined, the lock is released and the window has
    printed every line. The log file and the error output are flushed (os._exit flushes no
    buffer), then the process ends at once: the interpreter's own end would first collect, then
    free object by object, everything the session held (Py_FinalizeEx), seconds of work over a
    heap that is mostly paged out, with nothing left to write (docs/SOURCES.md python-os-exit).
    An error that ends main is raised there instead, and the interpreter ends with its traceback.
    """
    logging.shutdown()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)
