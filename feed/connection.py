"""Feed's one Schwab stream connection (Schwab allows one per account).

Connection logs in, asks Schwab for what the daemon wants on each service, matches each answer
to its request, hands every frame's data to the bus, and reconnects with backoff when the
connection breaks:

  SUBSCRIBE  What the daemon wants (its `wanted`), per service, cut at the symbol limit Schwab
             stated for the service. No number of ours caps a service: one Schwab has stated no
             limit for is asked for everything, and when Schwab refuses with its symbol limit
             (code 19) the service is asked again once, a SUBS of the first that many. The limit
             is the service's, not the connection's: it stands on every connection after, and a
             start is given the one Schwab last stated, from the record of its answers
             (`limits`), so no request past a limit Schwab has stated is sent again; a refusal
             that states another number replaces it. A change is asked once: UNSUBS what left,
             then SUBS (a service's first request) or ADD what came. Any other refusal is not
             asked again on this connection. Requests are split so none exceeds Schwab's 64 KB
             message limit (a larger request closes the socket).
  ANSWERS    Every Schwab answer is matched to its own request by its requestid, logged and
             recorded (stream_subscriptions) exactly as sent -- a refused ADD is answered twice
             (code 19, then code 24 "ADD command failed"), and both are its answers.
  FAN-OUT    Every Schwab message is published once on the bus: the database writer
             (the one database), the console and the pages' price socket all read from it.
  HEALTH     Any frame from Schwab -- data or Schwab's own heartbeat -- proves the connection is
             alive. None for DEAD_SEC, or a request unanswered while Schwab's stream, by the time
             Schwab put on the frames read, moved on REQUEST_TIMEOUT_SEC past it: reconnect with
             backoff and subscribe once again. There is nothing else to recover. These are the one
             judge of a live connection: the websockets library pings and never times out a pong,
             so a reader behind its socket is late, never cut off (connect).
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, cast

from schwab.client import Client
from schwab.streaming import UnparsableMessage

import time_et
from feed.schwab_client import Json
from feed.stream import TimedStream, answer_code, label, sent_at
from numeric_contract import fixed_text, schwab_number
from state.news_store import NewsHeadline
from stream_spine import (
    SERVICE_TOPIC,
    BookMessage,
    HealthRegistry,
    MessageBus,
    NewsMessage,
    VerbatimMessage,
    book_msg,
    subscription_msg,
    verbatim_msg,
)
from time_et import ct_label

log = logging.getLogger("capture")

#: How often the connection checks for silence and for a request Schwab has not answered
#: (Connection.watch); its frames are read and its requests sent as they come.
READ_SEC = 1.0
#: No frame at all from Schwab (data or heartbeat) for this long -> the connection is dead.
DEAD_SEC = 30.0
#: Reconnect waits, in order; the last repeats. Each is waited between half of it and all of it at
#: random, the first too (jitter: docs/SOURCES.md rfc-6455-reconnect and aws-backoff-jitter).
RECONNECT_BACKOFF_SEC = (1.0, 2.0, 5.0, 10.0, 30.0, 60.0)
#: a connection that lasted this long starts the reconnect waits over
STEADY_CONNECTION_SEC = 300.0
#: Schwab closes the stream on a message over 65,535 bytes, the whole message as sent: 1009 "Text
#: message too large: 65,536 > 65,535", while one of 65,535 is answered
MAX_REQUEST_BYTES = 65_535
#: A request Schwab does not answer in this long, by Schwab's time on the frames read, means the
#: connection is broken. Schwab's time, not the reader's: an answer Schwab sent waits behind the
#: frames before it until the reader takes them, and a reader running behind is not Schwab silent.
REQUEST_TIMEOUT_SEC = 15.0

SERVICES = (
    "LEVELONE_EQUITIES",
    "CHART_EQUITY",
    "NYSE_BOOK",
    "NASDAQ_BOOK",
    "LEVELONE_OPTIONS",
    "OPTIONS_BOOK",
    "NEWS_HEADLINE",
    "LEVELONE_FUTURES",
    "CHART_FUTURES",
)
#: the services whose item is a book: its message names its service (book_msg)
BOOK_SERVICES = ("NYSE_BOOK", "NASDAQ_BOOK", "OPTIONS_BOOK")
#: Schwab's answer code for a request past its symbol limit (Schwab Streamer API §1.4, Response
#: Codes: 19 REACHED_SYMBOL_LIMIT, which does not sever the connection)
SYMBOL_LIMIT = 19
#: how long a symbol limit Schwab stated stands, seconds: then a service is asked past it once,
#: so a limit Schwab has raised is found: once a day
LIMIT_STANDS_SEC = 86_400.0


@dataclass(frozen=True)
class SymbolLimit:
    """A service's symbol limit, as Schwab stated it in one answer (stated_limit), and when."""

    service: str
    symbol_limit: int
    #: when the answer that stated it was received (UTC seconds): one stated LIMIT_STANDS_SEC
    #: ago is asked past once (Connection.ask)
    limit_stated_ts: float


def stated_limit(service: str, code: int | None, msg: str, at: float) -> SymbolLimit | None:
    """Return the symbol limit Schwab states for `service` in one answer; None: it states none.

    Schwab states it in the message of a refusal of code SYMBOL_LIMIT, after the service's name:
    "You've reached the maximum number of symbols allowed.  (LEVELONE_OPTIONS=3000,
    DISCARDED=1362)". The one reader of that statement: of an answer as it arrives
    (Connection.answered) and of the recorded answers a start reads (capture.stored_limits).
    `at` is when the answer was received.
    """
    stated = re.search(rf"{service}=(\d+)", msg) if code == SYMBOL_LIMIT else None
    return SymbolLimit(service, int(stated[1]), at) if stated else None


#: The highest field number Schwab accepts on each service: every number above it, asked alone, is
#: answered code 22 "SUBS command failed"
#: (tests/fixtures/real_schwab_field_number_replies_2026_10_12.json). The daemon asks for every
#: number up to it, so each field Schwab sends, documented or not, is kept. The two futures
#: services are asked for the fields Schwab's Streamer API lists (0 to 40, 0 to 6): no answer of
#: Schwab's to a number past them is recorded yet.
HIGHEST_FIELD = {
    "LEVELONE_EQUITIES": 150,
    "LEVELONE_OPTIONS": 150,
    "CHART_EQUITY": 300,
    "NYSE_BOOK": 300,
    "NASDAQ_BOOK": 300,
    "OPTIONS_BOOK": 300,
    "NEWS_HEADLINE": 300,
    "LEVELONE_FUTURES": 40,
    "CHART_FUTURES": 6,
}
FIELDS = {svc: ",".join(str(f) for f in range(top + 1)) for svc, top in HIGHEST_FIELD.items()}

#: why Schwab is not connected while no attempt has failed since the stream last logged in: it is
#: logging in, or its connection has just ended and the reason is on its way
SCHWAB_CONNECTING = "NOT CONNECTED: the stream is logging in, or its connection has just ended"


def keys_that_fit(symbols: list[str], room: int) -> int:
    """How many of `symbols`, from the first, fit in `room` bytes as a request's keys.

    The keys are the symbols joined by commas, each as JSON writes it; at least one is taken.
    """
    size = -1  # n symbols take n - 1 commas
    for n, symbol in enumerate(symbols):
        size += len(json.dumps(symbol)) - 1  # its characters as JSON writes them, and a comma
        if size > room:
            return max(n, 1)
    return len(symbols)


def news_headline(item: dict[str, Any]) -> NewsHeadline:
    """Return one NEWS_HEADLINE item's fields as sent: the one reader of them.

    No Schwab document lists the service and schwab-py names none of its fields, so they are read
    by their numbers, as their values in Schwab's own messages show them (docs/SOURCES.md,
    schwab-news-headline-recorded): 1 the story's time in milliseconds, a number as sent
    (AGENTS.md rule 2); 2 the headline id, 3 the status, 4 the headline, 9 the source and 11 the
    language, each text as sent. A field Schwab did not send, or sent as another kind, is None.
    """

    def text(field: str) -> str | None:
        value = item.get(field)
        return value if isinstance(value, str) else None

    return NewsHeadline(
        story_ms=schwab_number(item.get("1")),
        headline_id=text("2"),
        headline_status=text("3"),
        headline=text("4"),
        news_source=text("9"),
        language=text("11"),
    )


def bus_message(
    service: str, key: str, item: dict[str, Any], timestamp: int | None, ts_recv: float
) -> tuple[str, VerbatimMessage | NewsMessage | BookMessage]:
    """Return (topic kind, bus message) for one Schwab item, its `key` and its frame's `timestamp`.

    The message carries the timestamp of Schwab's frame and the time it was received; a news
    message, beside Schwab's item, its fields read once (`headline`, news_headline).
    """
    kind, src = SERVICE_TOPIC[service]
    at: dict[str, Any] = {"src": src, "timestamp": timestamp, "ts_recv": ts_recv}
    if service == "NEWS_HEADLINE":
        news = verbatim_msg(key=key, content=item, **at)
        return kind, {**news, "headline": news_headline(item)}
    if service in BOOK_SERVICES:
        return kind, book_msg(key=key, service=service, content=item, **at)
    return kind, verbatim_msg(key=key, content=item, **at)


def _publisher(
    service: str, bus: MessageBus, health: HealthRegistry
) -> Callable[[dict[str, Any], float], None]:
    """schwab-py handler for one service: every item -> the bus.

    Each item goes with the timestamp Schwab put on the frame and the time the stream read the
    frame (`received`, TimedStream). The service counts as alive only when a frame delivered
    data, not merely arrived. A frame with no list of items, and an item with no symbol, cannot
    be taken: each is logged as it came and the stream goes on.
    """

    def handler(msg: dict[str, Any], received: float) -> None:
        published = False
        timestamp = sent_at(msg)
        content = msg.get("content")
        if not isinstance(content, list):
            log.warning("%s: a frame with no list of items, not taken: %.500r", service, msg)
            return
        for item in cast(list[Json], content):
            if not isinstance(item, dict) or not isinstance(key := item.get("key"), str) or not key:
                log.warning("%s: an item with no symbol, not taken: %.500r", service, item)
                continue
            kind, out = bus_message(service, key, item, timestamp, received)
            bus.publish(f"{kind}.{key}", out)
            published = True
        if published:
            health.beat(service, received)

    return handler


def _dispatch(
    publishers: dict[str, Callable[[dict[str, Any], float], None]],
    msg: dict[str, Any],
    received: float,
) -> None:
    """Hand a frame's data, its fields named (label), to their services' publishers.

    Each goes with the time the stream read the frame (`received`). A data entry of a service
    the program takes none of is logged as Schwab sent it. A notice is a heartbeat (Streamer API
    §1.3), which carries no data; one that is not is no data entry either, and is logged as
    Schwab sent it.
    """
    data: list[dict[str, Any]] = msg["data"] if "data" in msg else []
    for d in data:
        service = d["service"]
        if service in publishers:
            publishers[service](label(service, d), received)
        else:
            log.warning("schwab: data of a service the program takes none of: %.500r", d)
    notify: list[dict[str, Any]] = msg["notify"] if "notify" in msg else []
    for d in notify:
        if "heartbeat" not in d:
            log.warning("schwab: a notice that is no heartbeat: %.500r", d)


@dataclass(eq=False)
class _Sent:
    """One request this connection sent, and how many answers Schwab has sent to it."""

    service: str
    command: str
    keys: list[str]
    sent_ts: float
    answer_count: int = 0


class Connection:
    """The one Schwab stream connection, asking for what `wanted` returns per service, in order.

    `clock` is the program's one clock (time_et's), handed in by the daemon that runs it: a
    request's send time, the silence check and the backoff are read on it. `limits` is each
    service's symbol limit as Schwab last stated it before this program started
    (capture.stored_limits); a service not in it has been stated none.
    """

    def __init__(
        self,
        bus: MessageBus,
        health: HealthRegistry,
        wanted: Callable[[], dict[str, tuple[str, ...]]],
        clock: Callable[[], float],
        limits: Iterable[SymbolLimit],
    ) -> None:
        """Start with no connection made: nothing asked or held, each limit as `limits` says."""
        self.bus = bus
        self.wanted = wanted
        self.clock = clock
        #: what this connection has asked Schwab for, and what Schwab accepted (code 0)
        self.asked: dict[str, frozenset[str]] = {s: frozenset() for s in SERVICES}
        self.held: dict[str, frozenset[str]] = {s: frozenset() for s in SERVICES}
        #: when Schwab's answer began each held symbol's hold: a record's field received before
        #: it is of an ended hold (held_since)
        self.since: dict[str, dict[str, float]] = {s: {} for s in SERVICES}
        #: the symbol limit Schwab stated for each service (stated_limit), None while it has
        #: stated none or holds more than it: the one a start was given (`limits`), then the
        #: one each refusal states. It is the service's, no connection's: it stands when a
        #: connection ends (disconnect), and is asked past once LIMIT_STANDS_SEC after it was stated
        self.limit: dict[str, SymbolLimit | None] = dict.fromkeys(SERVICES)
        self.limit.update({stated.service: stated for stated in limits})
        #: requests waiting to be sent, and every request sent on this connection by requestid
        self._requests: list[tuple[str, str, list[str]]] = []
        self._sent: dict[int, _Sent] = {}
        self.wake = asyncio.Event()  # a request is waiting: the connection sends it now
        self.stream: TimedStream | None = None
        #: each service's items -> the bus (_dispatch)
        self.publishers = {svc: _publisher(svc, bus, health) for svc in SERVICES}
        #: why Schwab is not connected, for /api/health (read while the socket is not open):
        #: SCHWAB_CONNECTING, or NOT CONNECTED since the first failure in a row (_down_since) with
        #: the last one's reason, as the log has it
        self.schwab_down = SCHWAB_CONNECTING
        self._down_since: float | None = None

    def socket_open(self, now: float) -> bool:
        """Tell whether a stream exists and Schwab sent a frame within DEAD_SEC of `now`."""
        return self.stream is not None and now - self.stream.last_frame_ts < DEAD_SEC

    def ask(self) -> None:
        """Queue what this connection has not asked Schwab for.

        Per service, what is wanted cut at the symbol limit Schwab stated for it within
        LIMIT_STANDS_SEC (none stated: all of it): UNSUBS what left, then SUBS (when nothing
        asked stays: its first request on this connection, or the first since Schwab stated a
        limit) or ADD what came, in the service's order. A limit stated longer ago is asked past
        once, all of the order (operator 2026-11-28: once a day), so a limit Schwab has raised
        is found; its refusal states the limit again, now. What Schwab refuses is not asked again on
        this connection. Nothing is queued while no connection is open: a connection asks for
        everything when it opens.
        """
        if self.stream is None:
            return
        now = self.clock()
        for svc, order in self.wanted().items():
            stated = self.limit[svc]
            cut = (
                stated.symbol_limit
                if stated is not None and now - stated.limit_stated_ts < LIMIT_STANDS_SEC
                else None  # none stated, or stated a day ago: all of the order
            )
            want = order[:cut]
            have = self.asked[svc]
            drop, add = sorted(have.difference(want)), [s for s in want if s not in have]
            if drop:
                self._requests.append((svc, "UNSUBS", drop))
            if add:
                self._requests.append((svc, "ADD" if have - set(drop) else "SUBS", add))
            self.asked[svc] = frozenset(want)
        self.wake.set()

    async def send_requests(self, stream: TimedStream) -> None:
        """Send every queued request in parts, each message as sent at most MAX_REQUEST_BYTES.

        Each part carries as many symbols as its whole message holds: the request is made with
        no keys, its message measured as schwab-py sends it (json.dumps), and the keys that fit
        the rest put in. Nothing waits for an answer: the reader matches each answer to its
        request (answered). A SUBS replaces all a service holds, so only its first part is SUBS
        and the rest are ADD.
        """
        while self._requests:
            svc, first, symbols = self._requests.pop(0)
            part = 0
            while symbols:
                cmd = "ADD" if first == "SUBS" and part else first
                params = {"keys": ""}
                if cmd != "UNSUBS":
                    params["fields"] = FIELDS[svc]
                req, rid = stream._make_request(service=svc, command=cmd, parameters=params)
                room = MAX_REQUEST_BYTES - len(json.dumps({"requests": [req]}))
                taken = keys_that_fit(symbols, room)
                chunk, symbols = symbols[:taken], symbols[taken:]
                params["keys"] = ",".join(chunk)
                self._sent[rid] = _Sent(svc, cmd, chunk, self.clock())
                await stream._send({"requests": [req]})
                log.info("%s %s sent: %d symbols, requestid %d", svc, cmd, len(chunk), rid)
                part += 1

    def answered(self, response: dict[str, Any], received: float) -> None:
        """Take one answer from Schwab (an entry of a frame's `response`).

        It is matched to its request by its requestid, logged and recorded
        (stream_subscriptions) exactly as Schwab sent it, at the time the stream read its frame
        (`received`), when a hold it begins begins too. The first answer to a request decides
        what the service holds; a later answer to the same request is recorded as its own. An
        answer that states a symbol limit (stated_limit) other than the one held replaces it,
        and the service is asked again within it (ask).
        """
        rid = int(response["requestid"])
        sent = self._sent.get(rid)
        if sent is None:
            log.warning(
                "schwab answered requestid %d, which this connection did not send: %s",
                rid,
                json.dumps(response),
            )
            return
        sent.answer_count += 1
        code, msg = answer_code(response)
        log.log(
            logging.INFO if code == 0 else logging.WARNING,
            "%s %s answer %d (%d symbols, requestid %d): %s",
            sent.service,
            sent.command,
            sent.answer_count,
            len(sent.keys),
            rid,
            json.dumps(response),
        )
        self.bus.publish(
            f"sub.{sent.service}",
            subscription_msg(
                service=sent.service,
                command=sent.command,
                keys=sent.keys,
                code=code,
                msg=msg,
                ts_recv=received,
            ),
        )
        svc = sent.service
        stated = stated_limit(svc, code, msg, received)
        if stated is not None:
            before = self.limit[svc]
            asked_past = len(self.asked[svc]) > stated.symbol_limit
            self.limit[svc] = stated  # today's statement, the same number or another
            if before is None or stated.symbol_limit != before.symbol_limit or asked_past:
                # Schwab states the service's limit, and not which of the request's symbols it
                # kept: the service is asked again from nothing, the first that many of its order
                self.asked[svc] = frozenset()
                self.ask()
        if sent.answer_count > 1:
            return
        # a SUBS overwrites all the service held, an ADD adds, an UNSUBS removes (Schwab Streamer
        # API, Command Name); what Schwab refuses it does not confirm, so a refused SUBS holds none
        held, new = self.held[svc], frozenset(sent.keys if code == 0 else ())
        kept = {"SUBS": new, "ADD": held | new, "UNSUBS": held - new}[sent.command]
        self.since[svc] = {sym: self.since[svc].get(sym, received) for sym in kept}
        self.held[svc] = kept
        limit = self.limit[svc]
        if limit is not None and len(kept) > limit.symbol_limit:
            self.limit[svc] = None  # Schwab holds more than it stated: that limit holds no more

    def held_since(self, service: str, symbol: str) -> float | None:
        """Return when `symbol`'s hold on `service` began (its answer's time); None: not held."""
        return self.since[service].get(symbol)

    async def connect(self, client: Client) -> TimedStream:
        """Sign in to Schwab's stream and return it, the connection's requests starting empty.

        A login that fails closes the socket it opened and raises.
        """
        stream = TimedStream(client, self.clock)
        # every message Schwab sends, whatever its size: the websockets library caps a received
        # message at 1 MiB by default, and nothing of ours does. Its keepalive ping goes on every
        # 20 s with no wait on the pong (ping_timeout None, websockets: topics/keepalive): whether
        # Schwab's stream is alive is watch's, by the frames Schwab sends, and the pong's wait would
        # end a live connection whose reader runs behind its socket
        try:
            await stream.login(websocket_connect_args={"max_size": None, "ping_timeout": None})
        except BaseException:  # a login that failed leaves no socket open, opened or not
            await stream.close(logged_out=False)
            raise
        self.stream = stream
        self._requests, self._sent = [], {}
        self.schwab_down, self._down_since = SCHWAB_CONNECTING, None
        log.info("schwab: connected")
        return stream

    async def disconnect(self) -> None:
        """Log the session out and close its socket; the next connection starts with nothing.

        What Schwab sent while the logout waited for its answer is taken as every frame is
        (take), with the time each was read, before what the session held is let go.
        """
        s, self.stream = self.stream, None
        if s is not None:
            logged_out = False
            try:
                await asyncio.wait_for(s.log_out(), timeout=5)
                logged_out = True
            except Exception as e:  # the session is dropped either way
                log.info(
                    "schwab: logout of the old session failed (%s: %s)",
                    type(e).__name__,
                    e,
                    exc_info=True,
                )
            for msg, received in s.read_in_logout:
                try:
                    self.take(msg, received)
                except Exception as e:  # the next frame is taken; the session is ending
                    log.warning(
                        "schwab: a frame read during the logout was not taken (%s: %s)",
                        type(e).__name__,
                        str(e)[:250],
                        exc_info=True,
                    )
            await s.close(logged_out=logged_out)  # logged out or not, the socket is closed
        # the next connection has asked for nothing and holds nothing; each limit Schwab stated
        # stands
        self.asked = {k: frozenset() for k in SERVICES}
        self.held = {k: frozenset() for k in SERVICES}
        self.since = {k: {} for k in SERVICES}

    async def read(self, stream: TimedStream) -> None:
        """Take every frame Schwab sends (take), as it comes, until the socket is gone.

        Each with the one time the stream read it (TimedStream: a frame's receipt is timed once,
        there). This task alone reads while the session runs, so every answer reaches it; it
        awaits each frame with no timer of its own (a stop cancels it, and websockets' recv is
        safe to cancel: no frame is lost). A frame schwab-py cannot parse (UnparsableMessage) is
        logged and the next one read; any other error ends the connection, which run logs and
        reconnects.
        """
        while True:
            try:
                msg = await stream.receive()
            except UnparsableMessage as e:  # a frame Schwab sent that cannot be read
                log.warning(
                    "schwab: skipped a frame (%s: %s)",
                    type(e).__name__,
                    str(e)[:250],
                    exc_info=True,
                )
                continue
            self.take(msg, stream.last_frame_ts)

    def take(self, msg: dict[str, Any], received: float) -> None:
        """Take one frame Schwab sent, read at `received`.

        Each answer goes to its request (answered), the data to the services' publishers
        (_dispatch). Data that cannot be handed on is logged with its frame's error, and the
        next frame is taken.
        """
        responses: list[dict[str, Any]] = msg["response"] if "response" in msg else []
        for response in responses:
            self.answered(response, received)
        try:
            _dispatch(self.publishers, msg, received)
        except Exception as e:  # that frame is logged; the next one is read
            log.warning(
                "schwab: skipped a frame (%s: %s)",
                type(e).__name__,
                str(e)[:250],
                exc_info=True,
            )

    async def send(self, stream: TimedStream) -> None:
        """Send what is asked (ask), as soon as it is asked, until the connection ends."""
        while True:
            await self.wake.wait()
            self.wake.clear()
            await self.send_requests(stream)

    async def watch(self, stream: TimedStream, stop: asyncio.Event) -> None:
        """Check the connection every READ_SEC until `stop`; raise once it is broken.

        Broken: no frame from Schwab for DEAD_SEC, or a request Schwab has not answered once the
        frames read reach REQUEST_TIMEOUT_SEC past it by Schwab's time (its send time is read on
        this computer's clock, which agreed with Schwab's: of 18,358 answers logged 2026-11-03 to
        11-09, Schwab's time on each was 0.005 s before to 3.5 s after its request's send, 0.02 s
        after at the median).
        """
        while not await time_et.set_within(stop, READ_SEC):
            now, schwab_now = self.clock(), stream.schwab_ts
            if now - stream.last_frame_ts > DEAD_SEC:
                raise ConnectionError(f"no frame from Schwab for {fixed_text(DEAD_SEC, 0)} s")
            late = [
                s
                for s in self._sent.values()
                if s.answer_count == 0
                and schwab_now is not None
                and schwab_now - s.sent_ts > REQUEST_TIMEOUT_SEC
            ]
            if late:
                raise ConnectionError(
                    f"no answer to {late[0].service} {late[0].command} in "
                    f"{fixed_text(REQUEST_TIMEOUT_SEC, 0)} s"
                )

    async def run_connection(self, client: Client, stop: asyncio.Event) -> None:
        """Run one connection's life until it dies or stop is set.

        Ask for everything once; then one task reads (read), one sends what is asked (send) and
        one checks the connection (watch). The first to end ends the others: the stop, or the
        connection's error, raised.
        """
        stream = await self.connect(client)
        try:
            self.ask()
            parts = {
                asyncio.ensure_future(self.read(stream)),
                asyncio.ensure_future(self.send(stream)),
                asyncio.ensure_future(self.watch(stream, stop)),
            }
            try:
                done, _ = await asyncio.wait(parts, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for part in parts:
                    part.cancel()
                await asyncio.gather(*parts, return_exceptions=True)
            for part in done:
                part.result()  # the connection's error, raised for run to name
        finally:
            await self.disconnect()

    async def run(self, schwab_client: Callable[[], Client], stop: asyncio.Event) -> None:
        """Connect, and reconnect with backoff whenever the connection ends, until stop."""
        failures = 0
        while not stop.is_set():
            started = self.clock()
            try:
                await self.run_connection(schwab_client(), stop)
            except Exception as e:  # every failure is a reconnect; its reason to the log and health
                why = f"{type(e).__name__}: {str(e)[:350]}"
                log.warning("schwab: connection ended (%s)", why, exc_info=True)
                if self._down_since is None:
                    self._down_since = self.clock()
                self.schwab_down = f"NOT CONNECTED since {ct_label(self._down_since)}: {why}"
            if stop.is_set():
                break
            failures = 1 if self.clock() - started > STEADY_CONNECTION_SEC else failures + 1
            full = RECONNECT_BACKOFF_SEC[min(failures, len(RECONNECT_BACKOFF_SEC)) - 1]
            wait = random.uniform(full / 2, full)
            log.info("schwab: reconnecting in %.2f s", wait)
            await time_et.set_within(stop, wait)
