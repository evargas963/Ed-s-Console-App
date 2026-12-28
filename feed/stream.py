"""Feed's side of Schwab's stream: schwab-py's StreamClient and the field names its services send.

The capture daemon holds the one connection (Schwab allows one per account); this module is the
schwab-py it is made of: each service's field names, a frame's fields named in place, the time
Schwab put on a frame, and the client that records when each frame was read.
"""

from __future__ import annotations

import asyncio
import enum
from collections.abc import Callable
from typing import Any, cast, override

from schwab.client.base import BaseClient
from schwab.streaming import StreamClient

from numeric_contract import schwab_time_ms

#: schwab-py's field names of each service's items, as its add_*_handler names them (NEWS_HEADLINE
#: has none: its items keep Schwab's field numbers, read by feed.connection.news_headline)
FIELD_NAMES = {
    "LEVELONE_EQUITIES": StreamClient.LevelOneEquityFields,
    "CHART_EQUITY": StreamClient.ChartEquityFields,
    "LEVELONE_OPTIONS": StreamClient.LevelOneOptionFields,
    "NYSE_BOOK": StreamClient.BookFields,
    "NASDAQ_BOOK": StreamClient.BookFields,
    "OPTIONS_BOOK": StreamClient.BookFields,
    "LEVELONE_FUTURES": StreamClient.LevelOneFuturesFields,
    "CHART_FUTURES": StreamClient.ChartFuturesFields,
}
#: a book's sides: each price level's field names, and each venue's on it
BOOK_SIDES = (
    ("BIDS", StreamClient.BidFields, StreamClient.PerExchangeBidFields),
    ("ASKS", StreamClient.AskFields, StreamClient.PerExchangeAskFields),
)


def label(service: str, d: dict[str, Any]) -> dict[str, Any]:
    """Name a data entry's fields in place with its service's field enums, a book's levels too.

    `service` is the entry's own, as feed.connection read it. The names schwab-py's label_message
    gives, without the copy of the whole entry it makes first: the entry is the reader's own,
    just decoded, and nothing else holds it. Only objects are named: anything else Schwab put in
    a list is left as sent, for its reader (the service's publisher logs an item it cannot take;
    read_book passes over a level that is no object), so one of them never costs the frame's
    other items.
    """
    if service in FIELD_NAMES:
        names = FIELD_NAMES[service].key_mapping()
        for item in _objects(d.get("content")):
            _name(item, names)
            for side, level_fields, venue_fields in BOOK_SIDES:
                for level in _objects(item.get(side)):
                    _name(level, level_fields.key_mapping())
                    for venue in _objects(level.get(side)):
                        _name(venue, venue_fields.key_mapping())
    return d


def _name(sent: dict[str, Any], names: dict[str, str]) -> None:
    """Name an object's fields in place, in the order schwab-py's relabel_message leaves them.

    The service's mapping (schwab-py's key_mapping) is looked up once an entry, never twice a
    field: on the 7,420 option items of 2026-10-05 14:00 CT, 1.87 microseconds an item against
    relabel_message's 6.00, the names, values and order the same (measured 2026-12-28).
    """
    for number in list(sent):
        if number in names:
            sent[names[number]] = sent.pop(number)


def _objects(sent: Any) -> list[dict[str, Any]]:
    """Return the objects Schwab sent where a list of them is due, in order.

    As read_book reads a book's levels: an object sent alone is one, and a list's lists are read
    one deep; anything else is left as sent.
    """
    rows = cast("list[Any]", sent) if isinstance(sent, list) else [sent]
    found: list[Any] = []
    for x in rows:
        if isinstance(x, dict):
            found.append(x)
        elif isinstance(x, list):
            inner = cast("list[Any]", x)
            found.extend(cast("dict[str, Any]", y) for y in inner if isinstance(y, dict))
    return found


def streaming_fields() -> dict[str, list[str]]:
    """Return schwab-py's field names for every streaming service."""
    return {
        n.removesuffix("Fields"): [f.name for f in getattr(StreamClient, n)]
        for n in dir(StreamClient)
        if n.endswith("Fields")
        and isinstance(getattr(StreamClient, n), type)
        and issubclass(getattr(StreamClient, n), enum.Enum)
    }


def sent_at(entry: dict[str, Any]) -> Any:
    """Return the `timestamp` Schwab put on a frame's answer or data entry, as sent; None: none.

    Streamer API §1.3: milliseconds since the epoch.
    """
    return entry.get("timestamp")


def answer_code(answer: dict[str, Any]) -> tuple[Any, Any]:
    """Return the `code` and `msg` Schwab put on its answer to a request, as sent.

    Streamer guide §4 Response Codes: `content.code` 0 is SUCCESS, any other names a refusal;
    `content.msg` says what was done or refused.
    """
    content = answer["content"]
    return content["code"], content["msg"]


def schwab_time(msg: dict[str, Any]) -> float | None:
    """Return the time Schwab put on a frame, in seconds since the epoch.

    The newest of its answers' and data's `timestamp` (sent_at) and its heartbeat (Streamer API
    §1.3: milliseconds since the epoch, a heartbeat's sent as digits in text). None when it
    carries none that is a number (rule 2).
    """
    sent = [sent_at(e) for k in ("response", "data") if k in msg for e in msg[k]]
    stamps = [v for v in map(schwab_time_ms, sent) if v is not None]
    beats = (
        [str(n["heartbeat"]) for n in msg["notify"] if "heartbeat" in n] if "notify" in msg else []
    )
    stamps.extend(t for b in beats if b.isdigit() and (t := schwab_time_ms(int(b))) is not None)
    return max(stamps) / 1000 if stamps else None


class _SignInOffTheLoop:
    """The client schwab-py's stream signs in with: `client`, but for its user preferences.

    schwab-py's login asks the client for them (GET /userPreference) and awaits the answer when
    it is a coroutine, as an async client's is. Asked here on a worker thread, the event loop
    (Schwab's stream, the bus, the Recorder's intake, the pages' beat) goes on meanwhile, however
    long the request, a token refresh or the token file's lock takes. The rest is the client's.
    """

    def __init__(self, client: BaseClient) -> None:
        self._client = client

    async def get_user_preferences(self) -> Any:
        return await asyncio.to_thread(self._client.get_user_preferences)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)


class TimedStream(StreamClient):
    """schwab-py's StreamClient, recording the time of every frame Schwab sends.

    Data, responses and Schwab's heartbeats alike are timed: when the reader took it
    (last_frame_ts, the liveness test) and the newest time Schwab put on one (schwab_ts, how far
    Schwab's stream has been read). It signs in through _SignInOffTheLoop.
    """

    def __init__(self, client: BaseClient, clock: Callable[[], float]) -> None:
        """Time `client`'s stream on `clock`; no frame is read yet."""
        super().__init__(cast(BaseClient, _SignInOffTheLoop(client)))
        self.clock = clock
        self.last_frame_ts = clock()
        self.schwab_ts: float | None = None
        #: every frame read while the logout waited for its answer, each with the time it was
        #: read, the logout's own answer taken out (log_out)
        self.read_in_logout: list[tuple[dict[str, Any], float]] = []

    async def log_out(self) -> None:
        """Log out (Streamer API ADMIN LOGOUT), reading every frame until Schwab answers it.

        Each frame read meanwhile is kept with its time (read_in_logout), for the connection to
        take as it takes every frame: Schwab goes on sending data and answers until the logout's
        own answer. schwab-py's logout parks that data where nothing reads it, and raises at
        another request's answer. Schwab's refusal of the logout (an answer code other than 0) is
        raised once its frame is kept.
        """
        request, request_id = self._make_request(service="ADMIN", command="LOGOUT", parameters={})
        await self._send({"requests": [request]})
        while True:
            msg = await self.receive()
            answers: list[dict[str, Any]] = msg["response"] if "response" in msg else []
            ours = [a for a in answers if int(a["requestid"]) == request_id]
            others = [a for a in answers if int(a["requestid"]) != request_id]
            self.read_in_logout.append(({**msg, "response": others}, self.last_frame_ts))
            if ours:
                if answer_code(ours[0])[0] != 0:
                    raise ConnectionError(f"Schwab refused the logout: {ours[0]['content']}")
                return

    async def close(self, *, logged_out: bool) -> None:
        """Close the websocket, which the logout, and a login that fails, leave open.

        A login that failed before it opened one has none to close. Logged out, Schwab closes its
        end ("Streamer will close the connection", Streamer API
        §1), so the closing handshake ends at once. Not logged out (the logout failed or timed
        out: the connection is presumed dead), the connection is dropped without the handshake,
        whose wait (websockets' close_timeout) would hold up the reconnect.
        """
        if self._socket is None:
            return
        if logged_out:
            await self._socket.close()
        else:
            self._socket.transport.abort()

    async def receive(self) -> dict[str, Any]:
        """Return the next frame Schwab sends, timed as every frame is (_receive)."""
        return await self._receive()

    @override
    async def _receive(self) -> dict[str, Any]:
        msg = await super()._receive()
        self.last_frame_ts = self.clock()
        t = schwab_time(msg)
        if t is not None and (self.schwab_ts is None or t > self.schwab_ts):
            self.schwab_ts = t
        return msg
