"""Prices straight from the capture daemon to the browser over the page's socket.

The daemon owns the Schwab connection. This server reads the latest value of every
LEVELONE_EQUITIES field (live_market_plane, fed by capture.Daemon.follow_market), knows
whether the feed is alive (the daemon's own heartbeat, applied every HEARTBEAT_SEC), and
pushes the FINISHED displayed row (live_price_rows.price_row -- the one producer) to every
browser that asked for the symbol, the moment a Schwab message changes it.

The page's socket is /ws on the program's own web server (server.app, page_socket), the one
address the page talks to. A page that stops reading is dropped (PageSocket).

Protocol (JSON text frames):
  browser -> {"op": "subscribe", "symbols": ["SPY", "AAPL", ...],   (replaces the set, the
              "running_commit": "<sha>",                            commit of the program that
                                                                     served the page: null
                                                                     when it knew none,
              "ticker": "SPY",                                      page's selected ticker (null
              "panels": {"expiries": {}, "vanna": {"scope": ...}}}  for none) and the panels it
                                                                     shows, each with its own
                                                                     parameters; a kind read
                                                                     with different parameters
                                                                     names each reader's panel
                                                                     "<kind>:<reader>", kind_of)
  server  -> {"type": "symbols", "symbols": [{requested, key, display}, ...],
              "reload": false}                                       (on subscribe: whether
                                                                     the page was served by
                                                                     another commit than the
                                                                     program runs, when it
                                                                     loads itself again;
                                                                     what each asked-for symbol
                                                                     is -- "SPX" is key "$SPX",
                                                                     shown "SPX")
  server  -> {"type": "quotes", "rows": [price_row, ...]}            (snapshot on subscribe,
                                                                     then every change)
  server  -> {"type": <kind>, "ticker": key, ...body}                (each panel the page shows of
                                                                     the selected ticker, its
                                                                     producer's body (`panels`,
                                                                     server.PAGE_PANELS) for the
                                                                     page's parameters: on
                                                                     subscribe, then each time it
                                                                     changes; a producer that
                                                                     failed: {"failed": words})
  server  -> {"type": "feed", "feed": {...}, "rows": [...]}           (every HEARTBEAT_SEC:
                                                                     the daemon's whole status
                                                                     and a fresh row per symbol,
                                                                     so a dead feed reads dead
                                                                     within FEED_HEARTBEAT_
                                                                     MAX_AGE_SEC; the console
                                                                     takes its status from here)
              and with it "news": {"items": [...], "left_out": words} (the header's news line,
                                                                     push.news.news, on every
                                                                     page, a ticker selected or
                                                                     not: on a page's first beat,
                                                                     then on the first beat after
                                                                     a story comes, changes or
                                                                     goes, or the Central day
                                                                     turns)

Delivery is latest-value-per-symbol per client (conflation, as Lightstreamer MERGE /
LSEG conflated feeds do): a slow browser gets the newest row for each symbol it is behind
on, never a queue of stale ones, and never loses a symbol's only update.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Callable, Mapping
from concurrent.futures import Executor
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast, override

from starlette.datastructures import State
from starlette.websockets import WebSocket, WebSocketDisconnect
from uvicorn.protocols.websockets.websockets_sansio_impl import WebSocketsSansIOProtocol

import live_market_plane as lmp
import live_price_rows
import time_et
from instrument_identity import display_symbol, ticker_storage_key
from push import news as push_news
from push.asked import PanelAsk
from push.strike_rows import expiry_chosen

log = logging.getLogger(__name__)

#: The console's pages and routes (server.app) and the page's socket (/ws), served by the program
#: on this computer alone: the operator opens the console here only, so no other machine on the
#: network reaches it (its port: capture.open_sockets)
CONSOLE_HOST = "127.0.0.1"
#: the names a browser reaches the console by: its address and localhost, this computer by name
#: (RFC 6761 §6.3); a request naming any other host (server's TrustedHostMiddleware) and a page
#: of any other origin (page_socket) are refused
CONSOLE_NAMES = (CONSOLE_HOST, "localhost")
#: feed verdict + row beat cadence (the heartbeat that keeps "live" honest)
HEARTBEAT_SEC = 1.0


class PageSocket(WebSocketsSansIOProtocol):
    """uvicorn's WebSocket protocol for the program's web server.

    A page that stops reading is dropped: its connection aborted, because a close frame cannot
    reach a page that does not read and asyncio's close waits for the bytes it never takes.

    A page has stopped reading when asyncio's flow control keeps writing paused (its buffers full)
    for HEARTBEAT_SEC, or when it does not answer uvicorn's keepalive ping in time.
    """

    _stalled: asyncio.TimerHandle | None = None

    @override
    def pause_writing(self) -> None:
        super().pause_writing()
        self._stalled = self.loop.call_later(HEARTBEAT_SEC, self._drop, "a beat unread")

    @override
    def resume_writing(self) -> None:
        super().resume_writing()
        if self._stalled is not None:  # asyncio resumes only after a pause, which set it
            self._stalled.cancel()

    @override
    def keepalive_timeout(self) -> None:
        self._drop("the keepalive ping unanswered")

    @override
    def connection_lost(self, exc: Exception | None) -> None:
        if self._stalled is not None:
            self._stalled.cancel()
        super().connection_lost(exc)

    def _drop(self, why: str) -> None:
        """Abort the page's connection, naming the page by its address (uvicorn's `client`).

        The same address uvicorn's line for the page's accepted /ws carries, so the log says
        which page stopped reading and how long it was served.
        """
        log.warning("live ui: a page stopped reading (%s); dropping it: %s", why, self.client)
        self.transport.abort()


def _json(frame: dict[str, Any]) -> str:
    """Return a frame as the page reads it: compact JSON, a value JSON cannot hold as its text."""
    return json.dumps(frame, separators=(",", ":"), default=str)


def kind_of(name: str) -> str:
    """Return the kind of panel `name`: its kind, or "<kind>:<reader>" for one of several readers.

    Readers of one kind that ask for different parameters (two windows of the strikes) each name
    their own panel; each is the kind's one producer's answer for its parameters.
    """
    return name.partition(":")[0]


@dataclass(frozen=True)
class Asked:
    """What a page asks one panel for: its selected ticker's key, the time, its parameters."""

    ticker: str
    now: float
    params: PanelAsk

    @property
    def at(self) -> datetime:
        """Return `now` as the Eastern time the levels' producers take."""
        return datetime.fromtimestamp(self.now, time_et.ET)


def of_another_build(page_commit: object, running_commit: str | None) -> bool:
    """Whether a page was served by another commit than the program runs now.

    A page holds the scripts of the program that served it, and names that program's commit (the
    page's meta ed-running-commit): after a deploy it reads served fields by names the new
    program may no longer send. False while either commit is not known.
    """
    return (
        isinstance(page_commit, str)
        and running_commit is not None
        and page_commit != running_commit
    )


def left_out_line(
    apply_failures: int, tick_failures: int, page_refused: int
) -> lmp.LeftOutLine | None:
    """Return the header's count of what the program left out since it started, None when nothing.

    Its `line` and `why` name each count above 0: the records the console failed to apply
    (console_feed.Feed.apply_failures), the reprices its tick failed (Feed.tick_failures) and the
    page frames this server could not take (`page_refused`); each one is logged with what arrived.
    `cls` "neg".
    """
    counts = (
        (apply_failures, "records not applied"),
        (tick_failures, "reprices failed"),
        (page_refused, "page frames refused"),
    )
    shown = [f"{n} {what}" for n, what in counts if n]
    if not shown:
        return None
    return {
        "line": " · ".join(shown),
        "why": "counted since the program started; each is in the daemon's log with what arrived",
        "cls": "neg",
    }


class _Client:
    __slots__ = (
        "ws",
        "symbols",
        "pending",
        "view",
        "panels",
        "marked",
        "news_sent",
        "wake",
        "panel_wake",
    )

    def __init__(self, ws: WebSocket) -> None:
        self.ws = ws
        self.symbols: frozenset[str] = frozenset()
        self.pending: set[str] = set()  # symbols changed since the last send
        #: the version of the header's news line this page was last sent (LiveUiServer.news_at);
        #: None: none yet
        self.news_sent: int | None = None
        #: the page's selected ticker (its key) and each panel it shows, with its parameters;
        #: None: no ticker selected, so no panel
        self.view: tuple[str, dict[str, PanelAsk]] | None = None
        self.panels: set[str] = set()  # the selected ticker's panels changed since the last send
        self.marked = 0  # the server's count of marks (LiveUiServer.marks) at its newest one
        self.wake = asyncio.Event()  # a price row is pending (_pump)
        self.panel_wake = asyncio.Event()  # a panel is marked (_pump_panels)


@dataclass(frozen=True)
class _Built:
    """One panel's frame for one ticker and parameters, built once for every page showing it."""

    #: the server's count of marks when its build began: it holds every change marked by then
    marked: int
    panel_frame: asyncio.Future[str]


def _shows(c: _Client, ticker: str, name: str, params: PanelAsk) -> bool:
    """Return whether page `c` shows panel `name` of `ticker` as asked with `params`."""
    return c.view is not None and c.view[0] == ticker and c.view[1].get(name) == params


class LiveUiServer:
    #: the event loop it serves on (serve_live_ui), where a producer's change is marked (changed),
    #: and the thread that loop runs on
    loop: asyncio.AbstractEventLoop
    loop_thread: int

    def __init__(
        self,
        heartbeat_fn: Callable[[float], lmp.DaemonStatus],
        record_heartbeat: Callable[[lmp.Beat], object] = lmp.record_feed_heartbeat,
        clock: Callable[[], float] = time_et.now,
        *,
        panels: dict[str, Callable[[Asked], Mapping[str, Any]]],
        priced: tuple[str, ...] = (),
        on_select: Callable[[str], object],
        running_commit: str | None = None,
        lane: Executor | None = None,
    ) -> None:
        self.heartbeat_fn = heartbeat_fn
        #: where each panel's frame is built: the program's one thread for them
        #: (server.panel_frames), or asyncio's own threads (None)
        self.lane = lane
        #: the commit the program runs (server.RUNNING_COMMIT), set against each page's own
        self.running_commit = running_commit
        self.panels = panels  # each panel's producer, what the page asked (Asked) -> its body
        self.priced = priced  # the kinds whose body is computed from the ticker's live price
        # told each ticker a page newly selects (its key), or picks another expiry of
        self.on_select = on_select
        self.clock = clock  # the time each row is finished at, and each beat
        self.record_heartbeat = (
            record_heartbeat  # where the daemon keeps its own record of each beat
        )
        #: the page socket's counts, served on each beat (`page_socket`)
        self.stats = {"clients": 0, "rows_sent": 0, "beat_send_failures": 0, "page_refused": 0}
        self.clients: set[_Client] = set()
        #: the version of the header's news line (mark_news), and the Central day its times were
        #: last written on (beat_loop; None before the first beat)
        self.news_at = 0
        self.news_day: str | None = None
        #: how many times a panel was marked changed, and each panel's newest frame by its name,
        #: ticker and parameters: one build for every page that shows it (_built)
        self.marks = 0
        self.built: dict[tuple[str, str, str], _Built] = {}
        #: each symbol's finished row, built once for every page (_row)
        self.rows: dict[str, live_price_rows.PriceRow] = {}
        #: set by a change the pages are sent at once, not a beat later: the next beat goes now
        #: (watchlist_changed)
        self.beat_early = asyncio.Event()

    # -- plane side -------------------------------------------------------------------

    def on_row(self, ticker: str) -> None:
        """Plane row listener: mark the symbol changed for every browser watching it.

        A browser whose selected ticker it is gets its priced panels again too: they are computed
        from that price.
        """
        self.rows.pop(ticker, None)  # its row is built again, once, at its next read (_row)
        for c in self.clients:
            if ticker in c.symbols:
                c.pending.add(ticker)
                c.wake.set()
        self.mark_all(ticker, self.priced)

    def mark_all(self, ticker: str, kinds: tuple[str, ...]) -> None:
        """Mark each panel of the `kinds` changed for every browser showing it for its `ticker`."""
        self.marks += 1
        for c in self.clients:
            if c.view is None or c.view[0] != ticker:
                continue
            names = {n for n in c.view[1] if kind_of(n) in kinds}
            if names:
                c.panels.update(names)
                c.marked = self.marks
                c.panel_wake.set()

    def mark_news(self) -> None:
        """Mark the header's news line changed: every browser's next beat carries it."""
        self.news_at += 1

    def beat(self) -> lmp.Beat:
        """Return the daemon's whole status, recorded here and sent with every beat.

        The status covers the Schwab socket, the symbols held per service, the watchlist
        and health; this is the console's one record of it. It carries this server's own counts
        (`page_socket`: its pages, the rows sent, the beats a page did not take, and what pages
        sent that it could not take, `page_refused`), and the header's line of what the program
        left out (left_out_line).
        """
        status = self.heartbeat_fn(self.clock())
        hb: lmp.Beat = {
            **status,
            "page_socket": dict(self.stats),
            "left_out": left_out_line(
                status["apply_failures"], status["tick_failures"], self.stats["page_refused"]
            ),
        }
        self.record_heartbeat(hb)
        return hb

    # -- browser side -----------------------------------------------------------------

    async def _send(self, c: _Client, payload: dict[str, Any]) -> None:
        await self._send_text(c, _json(payload))
        if "rows" in payload:  # a symbols frame carries none
            self.stats["rows_sent"] += len(payload["rows"])

    async def _send_text(self, c: _Client, text: str) -> None:
        """Send one frame to page `c`: the one way every frame (beat, rows, panels) reaches a page.

        A page is served while it is in `self.clients`. Its connection ends at the first send that
        finds it gone (starlette's WebSocketDisconnect, after which starlette refuses every send on
        that socket) or when its read ends (serve_client): it leaves `self.clients` at once, so the
        beat, which walks a copy of the pages taken before its sends, and its own pump send it
        nothing more and end as on any disconnect.
        """
        if c not in self.clients:
            raise WebSocketDisconnect(code=1006)
        try:
            await c.ws.send_text(text)
        except WebSocketDisconnect:
            self._ended(c)
            raise

    def _ended(self, c: _Client) -> None:
        """Stop serving page `c`: its connection has ended."""
        self.clients.discard(c)
        self.stats["clients"] = len(self.clients)

    async def _pump(self, c: _Client) -> None:
        """Send page `c` each price row as it changes: no panel's work holds a price.

        The panels have their own sender (_pump_panels). In one loop a row waited for every
        panel marked with it to be built, the matrix among them, before the next row went.
        """
        while True:
            await c.wake.wait()
            c.wake.clear()
            now = self.clock()
            syms, c.pending = c.pending, set()
            rows = [self._row(s, now) for s in syms if s in c.symbols]
            if rows:
                await self._send(c, {"type": "quotes", "rows": rows})

    def _row(self, symbol: str, now: float) -> live_price_rows.PriceRow:
        """Return `symbol`'s finished row, built once for every page that holds the symbol.

        Built at its first read after Schwab changed it (on_row) or a beat began (beat_loop),
        by the one producer (live_price_rows.price_row), and read by each page from here.
        """
        if symbol not in self.rows:
            self.rows[symbol] = live_price_rows.price_row(symbol, now)
        return self.rows[symbol]

    async def _pump_panels(self, c: _Client) -> None:
        """Send page `c` each panel marked changed: the one frame built for every page (_built).

        A panel the page no longer shows as it was marked (another ticker picked, or
        the panel asked with other parameters, while an earlier panel was built) is
        neither built nor sent: its subscribe marked what the page shows now (_read),
        and each frame built for the ticker it left held the lane ahead of the one it
        waits for (measured 2026-12-29: a matrix frame about 2 s).
        """
        while True:
            await c.panel_wake.wait()
            c.panel_wake.clear()
            kinds, c.panels = c.panels, set()
            marked = c.marked
            if c.view is None:  # no ticker selected: no panel to send
                continue
            ticker, shown = c.view
            for name in sorted(kinds & shown.keys()):
                if not _shows(c, ticker, name, shown[name]):
                    continue
                frame = await self._built(name, ticker, shown[name], marked)
                if _shows(c, ticker, name, shown[name]):
                    await self._send_text(c, frame)

    async def _built(self, name: str, ticker: str, params: PanelAsk, marked: int) -> str:
        """Return panel `name`'s frame holding every change marked by `marked`, built once.

        One producer, every page a consumer: pages that show the same panel of the same ticker
        with the same parameters are sent the same frame. Before, each page had its own built
        (four pages on the matrix: four builds of it at every price). A frame whose build began
        at or after the page's mark holds its change and is the page's; an older one still being
        built is waited for, then one new build begins, which every page waiting takes. So a
        panel is never built twice at once, in the lane (_frame). Frames no page shows are
        dropped when a build begins.
        """
        key = (name, ticker, json.dumps(params, sort_keys=True, default=str))
        while (held := self.built.get(key)) is None or held.marked < marked:
            if held is not None and not held.panel_frame.done():
                # never cancelled with this page: the other pages wait on the same build
                await asyncio.shield(held.panel_frame)
                continue
            shown = {
                (n, c.view[0], json.dumps(p, sort_keys=True, default=str))
                for c in self.clients
                if c.view is not None
                for n, p in c.view[1].items()
            }
            self.built = {k: b for k, b in self.built.items() if k in shown}
            build = asyncio.get_running_loop().run_in_executor(
                self.lane, self._frame, name, ticker, params
            )
            self.built[key] = _Built(self.marks, build)
        return await asyncio.shield(held.panel_frame)

    def _frame(self, name: str, ticker: str, params: PanelAsk) -> str:
        """Return panel `name`'s frame as the page reads it: its producer's body, as JSON text.

        Its time is read as its turn begins, never when it was queued: a frame that waits its
        turn is built on the levels published meanwhile, and a time older than they are gave
        their age as less than none (the matrix read "-1s old", 2026-12-28).

        In the lane, off the loop: the program gives the panels one thread of their own
        (server.panel_frames), so the panels are one busy thread beside the loop that takes
        Schwab's stream however many a page shows, and a frame waits behind no pricing (measured
        2026-12-28: in the pricing's queue a matrix frame came every 8 to 15 s). A producer that
        works a while never holds the beat, and the frame's
        JSON (a chain's runs to hundreds of kilobytes) is written there too, never on the loop
        that takes Schwab's stream (encoding there took about a fifth of the loop at the open). A
        producer that raises is this panel's failure alone, said in words
        (`failed`), its traceback logged, as a route's 500 was; the page's other panels and its
        prices keep coming.
        """
        try:
            body = self.panels[kind_of(name)](Asked(ticker, self.clock(), params))
            return _json({"type": name, "ticker": ticker, **body})
        except Exception as e:
            log.exception("live ui: panel %s of %s not produced", name, ticker)
            failed = f"the program could not produce this panel: {type(e).__name__}: {e}"
            return _json({"type": name, "ticker": ticker, "failed": failed})

    async def _read(self, c: _Client) -> None:
        while (msg := await c.ws.receive())["type"] == "websocket.receive":
            frame = msg["text"] if "text" in msg else msg["bytes"]
            try:
                loaded: object = json.loads(frame)
            except (TypeError, ValueError) as e:
                self._refused("live ui: a page frame that is not JSON (%s): %.200r", e, frame)
                continue
            req = cast(dict[str, Any], loaded) if isinstance(loaded, dict) else {}
            raw: object = req.get("symbols") if req.get("op") == "subscribe" else None
            if not isinstance(raw, list):
                self._refused(
                    "live ui: a page frame that is not a subscribe with symbols: %.200r", frame
                )
                continue
            keys: list[str]
            identity: list[dict[str, str]]
            keys, identity = [], []
            for s in cast(list[object], raw):
                if not isinstance(s, str) or not (k := ticker_storage_key(s)):
                    self._refused("live ui: a subscribed symbol not a string, or blank: %.200r", s)
                    continue
                identity.append({"requested": s, "key": k, "display": display_symbol(k)})
                if k not in keys:
                    keys.append(k)
            # what each asked-for symbol is goes out before its symbols are the page's: a beat
            # in between carries only symbols the page already knows, never a row ahead of it
            await self._send(
                c,
                {
                    "type": "symbols",
                    "symbols": identity,
                    "reload": of_another_build(req.get("running_commit"), self.running_commit),
                },
            )
            c.symbols = frozenset(keys)
            c.pending = set(keys)  # snapshot: the current row for each, now
            selected, asked_panels = req.get("ticker"), req.get("panels")
            was, c.view = (
                c.view,
                (ticker_storage_key(selected), self._shown(asked_panels))
                if isinstance(selected, str) and selected.strip()
                else None,
            )
            if c.view is not None:
                ticker, shown = c.view
                if was is not None and was[0] != ticker:
                    was = None  # another ticker: every panel is new
                if was is None or picked_expirations(was[1]) != picked_expirations(shown):
                    self.on_select(ticker)
                # snapshot: the current body of each panel newly shown or asked with other
                # parameters
                c.panels |= {
                    n for n, p in shown.items() if was is None or n not in was[1] or was[1][n] != p
                }
                # a page's first frame of a panel is built for it: what stands is as of an
                # earlier change
                self.marks += 1
                c.marked = self.marks
            c.wake.set()
            c.panel_wake.set()

    def _refused(self, what: str, *arrived: object) -> None:
        """Count what a page sent that this server cannot take, and log it with what arrived."""
        self.stats["page_refused"] += 1
        log.warning(what, *arrived)

    def _shown(self, shown: Any) -> dict[str, PanelAsk]:
        """Return the panels a subscribe names that the program has, each with its parameters.

        Each panel's parameters are the page's JSON object as sent (PanelAsk), each value read and
        checked by the panel that asks for it.
        """
        if not isinstance(shown, dict):
            self._refused("live ui: a subscribe's panels not an object: %.200r", shown)
            return {}
        out: dict[str, PanelAsk] = {}
        for name, params in cast(dict[str, object], shown).items():
            if kind_of(name) in self.panels and isinstance(params, dict):
                out[name] = cast(PanelAsk, params)
            else:
                self._refused(
                    "live ui: a subscribed panel unknown, or its parameters not an object: "
                    "%.200r %.200r",
                    name,
                    params,
                )
        return out

    async def serve_client(self, ws: WebSocket) -> None:
        c = _Client(ws)
        self.clients.add(c)
        self.stats["clients"] = len(self.clients)
        tasks = [asyncio.create_task(job(c)) for job in (self._pump, self._pump_panels, self._read)]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in tasks:
                if t.done() and not t.cancelled() and t.exception() is not None:
                    e = t.exception()
                    log.info("live ui client ended: %s: %s", type(e).__name__, e)
        finally:
            # its connection has ended: it leaves the pages before its tasks are awaited, so no
            # beat sends to it meanwhile
            self._ended(c)
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def beat_loop(self) -> None:
        while True:
            try:
                feed = self.beat()
            except Exception as e:  # a failed beat leaves the feed unproven (it ages out)
                log.warning("live ui heartbeat: %s: %s", type(e).__name__, e, exc_info=True)
                feed = None
            now = self.clock()
            if (day := time_et.ct_day(now)) != self.news_day:
                # the Central day turned: each story's time reads by the new day (ct_dated)
                self.news_day = day
                self.mark_news()
            self.rows.clear()  # each beat's rows are as of the beat: a value's age and state move
            # the header's news line as it is now, built once for the pages it is new to: a
            # page's first beat, and the first after a story came, changed or went, or the day
            # turned
            news_at = self.news_at
            news = (
                push_news.news(now) if any(c.news_sent != news_at for c in self.clients) else None
            )
            for c in list(self.clients):
                # one browser can neither stop the beat nor hold it past a beat: an error is
                # logged and the next browser still gets its beat; a browser that does not take
                # its beat within a beat is not reading, and PageSocket drops it, which ends this
                # send
                try:
                    rows = [self._row(s, now) for s in sorted(c.symbols)]
                    frame: dict[str, Any] = {"type": "feed", "feed": feed, "rows": rows}
                    if c.news_sent != news_at:
                        frame["news"] = news
                    await self._send(c, frame)
                    c.news_sent = news_at
                except WebSocketDisconnect:  # its connection ended, now or since this beat took
                    # its copy of the pages (a drop is PageSocket's log line), and its handler
                    # ends with it (serve_client's)
                    self.stats["beat_send_failures"] += 1
                except Exception as e:  # logged; the other browsers' beats go out
                    self.stats["beat_send_failures"] += 1
                    log.warning(
                        "live ui beat to one browser: %s: %s", type(e).__name__, e, exc_info=True
                    )
            early = asyncio.ensure_future(self.beat_early.wait())
            await asyncio.wait({early}, timeout=HEARTBEAT_SEC)
            early.cancel()
            self.beat_early.clear()


def changed(state: State, ticker: str, *kinds: str) -> None:
    """Mark panels `kinds` of `ticker` (its key) changed for the pages showing them.

    While the program serves the pages (`state.prices`, the web server's app state); callable
    from any thread. On the loop's own thread (the bus intake, for every quote and book Schwab
    streams) they are marked at once: a hand-off to its own loop would write its wake-up socket
    for each one, a system call per message the intake cannot spare (at the open it left the
    option intake a minute behind Schwab). From another thread (the pricing thread's
    producer) the loop is handed one call for them all.
    """
    prices = state.prices
    if prices is None:
        return
    if threading.get_ident() == prices.loop_thread:
        prices.mark_all(ticker, kinds)
    else:
        prices.loop.call_soon_threadsafe(prices.mark_all, ticker, kinds)


def watchlist_changed(state: State) -> None:
    """Send every page its beat at once, while the program serves the pages: the list changed.

    The beat carries the daemon's watchlist (lmp.DaemonStatus), the page's one source of it.
    Called on the program's loop, where the daemon acts on an add or a removal
    (capture.Daemon.watchlist_request).
    """
    prices = state.prices
    if prices is not None:
        prices.beat_early.set()


def news_changed(state: State) -> None:
    """Mark the header's news changed for every page, while the program serves the pages.

    Called on the program's loop, where the daemon's follower takes each news message
    (capture.Daemon._took_news).
    """
    prices = state.prices
    if prices is not None:
        prices.mark_news()


def selected(state: State) -> set[str]:
    """Return the tickers (keys) the open pages have selected; callable from any thread."""
    prices = state.prices
    if prices is None:
        return set()
    return {c.view[0] for c in list(prices.clients) if c.view is not None}


def picked_expirations(shown: Mapping[str, PanelAsk]) -> frozenset[str]:
    """Return the expirationDates a view's panels pick, each one expiry (expiry_chosen).

    A panel that names no expiry, or None for no one expiry, picks none.
    """
    chosen = [expiry_chosen(params) for params in shown.values()]
    return frozenset(
        c.expirationDate for c in chosen if not isinstance(c, str) and c.expirationDate is not None
    )


def picked(state: State) -> set[tuple[str, str]]:
    """Return each (ticker key, expirationDate) an open page shows; callable from any thread."""
    prices = state.prices
    if prices is None:
        return set()
    return {
        (c.view[0], expiration)
        for c in list(prices.clients)
        if c.view is not None
        for expiration in picked_expirations(c.view[1])
    }


async def page_socket(ws: WebSocket) -> None:
    """Serve the page's socket, /ws on the program's web server (server.app).

    Served while the program serves prices (serve_live_ui, the app's state `prices`); refused
    before and after, and the page's reconnect keeps its schedule.

    Served to the console's own pages alone: a browser names the page that opens a socket in its
    Origin, and one another site serves is refused with HTTP 403, as RFC 6455 §10.2 asks of a
    server meant for certain sites (docs/SOURCES.md rfc6455-origin). The console's own are its
    address on this computer, by its number and by its name, localhost (RFC 6761 §6.3). A client
    that is no browser sends no Origin and is served (§10.2: the check is not meant to stop one).
    """
    _, port = ws.scope["server"]
    origin = ws.headers.get("origin")
    if origin is not None and origin not in {f"http://{name}:{port}" for name in CONSOLE_NAMES}:
        log.warning("live ui: refused the page socket to a page from %s, not the console", origin)
        await ws.close()
        return
    prices = ws.app.state.prices
    if prices is None:
        await ws.close()
        return
    await ws.accept()
    await prices.serve_client(ws)


async def serve_live_ui(
    stop: asyncio.Event,
    *,
    state: State,
    heartbeat_fn: Callable[[float], lmp.DaemonStatus],
    panels: dict[str, Callable[[Asked], Mapping[str, Any]]],
    priced: tuple[str, ...] = (),
    on_select: Callable[[str], object],
    running_commit: str | None = None,
    lane: Executor | None = None,
    record_heartbeat: Callable[[lmp.Beat], object] = lmp.record_feed_heartbeat,
    clock: Callable[[], float] = time_et.now,
) -> None:
    """Serve the pages' price socket (page_socket) until `stop` is set.

    The price server is the web server's app `state.prices` while it serves, None before and
    after. Each beat is recorded with `record_heartbeat` (the daemon's own plane); `panels` are
    the selected ticker's panels (server.PAGE_PANELS), each kind's producer
    (ticker, now, parameters) -> its body; `priced` the kinds computed from the ticker's live
    price, sent again with each of its price rows; `on_select` is told each ticker a page newly
    selects (server.ticker_selected); `lane` is where each panel's frame is built
    (LiveUiServer._frame). The pages' connections end with the
    program's web server (capture.serve_console).
    """
    srv = LiveUiServer(
        heartbeat_fn,
        record_heartbeat,
        clock,
        panels=panels,
        priced=priced,
        on_select=on_select,
        running_commit=running_commit,
        lane=lane,
    )
    lmp.add_row_listener(srv.on_row)
    beats = asyncio.create_task(srv.beat_loop())
    srv.loop, srv.loop_thread = asyncio.get_running_loop(), threading.get_ident()
    state.prices = srv
    log.info("live ui: serving price rows to the pages on /ws")
    try:
        await stop.wait()
    finally:
        state.prices = None
        beats.cancel()
        await asyncio.gather(beats, return_exceptions=True)
        lmp.remove_row_listener(srv.on_row)
