"""Schwab's streamer, played by a local WebSocket server.

It serves tests that run the capture daemon's connection (capture.Daemon.run) through the real
schwab-py StreamClient: it logs in (Schwab's REST user preferences point schwab-py at it,
tests/schwab_rest_standin.py) and answers each request as Schwab does, in its response frame
(docs/schwab/schwab_streamer_api.pdf: service, command, requestid, timestamp, content {code,
msg}).

Real data: Schwab's answers to an ADD past LEVELONE_OPTIONS' 3,000 symbols, as the daemon logged
them on 2026-10-07 04:40:39 (logs/stream_capture.log): code 19 "You've reached the maximum number of
symbols allowed.  (LEVELONE_OPTIONS=3000, DISCARDED=2181)", then code 24 "ADD command failed";
its answers to a request it took part of, as the daemon recorded them on 2026-11-22
(tests/fixtures/real_schwab_symbol_limit_answers_2026_11_22.json): code 19 with the count past
the limit as DISCARDED, then code 0 "<COMMAND> command succeeded"
(tests/test_stream_limit_remembered_v1.py holds this stand-in to that record);
Schwab's answers to SUBS asking field numbers past what each service accepts (code 22 "SUBS command
failed", tests/fixtures/real_schwab_field_number_replies_2026_10_12.json); the largest message it
takes, measured on 2026-11-28 (MESSAGE_MAX: a message of 65,535 bytes answered, one of 65,536
closed with 1009 "Text message too large: 65,536 > 65,535"), which websockets' own limit closes
with the same code.
STAND-INS: the login (Schwab's was not logged); the limit (`limits`, per service) a test sets;
which symbols of a request past the limit Schwab keeps (its recorded refusals say how many, never
which, and its document says neither): the first that fit, or, induced, with `keeps_what_fits`
off none of that request; a SUBS whose highest field number is
past the service's range refused whole (Schwab's refusals were of ranges and of single numbers); a
data entry (`data`) sent once after an accepted SUBS; Schwab's heartbeat ({"notify":
[{"heartbeat": "<ms>"}]}, Streamer API §1.3) every HEARTBEAT_SEC (its cadence was not logged).
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path

from websockets.asyncio.server import serve

import time_et

#: Schwab's answers to SUBS asking field numbers past what it accepts, per service (2026-10-12)
FIELD_REPLIES = json.loads(
    (
        Path(__file__).parent / "fixtures" / "real_schwab_field_number_replies_2026_10_12.json"
    ).read_text(encoding="utf-8")
)


#: the top of the field range Schwab answered code 0 for, per service ("0-150" -> 150)
HIGHEST_FIELD = {
    svc: int(f.split("-")[1])
    for svc, replies in FIELD_REPLIES["replies"].items()
    for f, code, _m in replies
    if code == 0
}
#: INDUCED: the two futures services, of which no answer of Schwab's is captured yet: the top
#: field number its Streamer API lists for each (docs/schwab/schwab_streamer_api.pdf, 3.3, 5.2)
HIGHEST_FIELD |= {"LEVELONE_FUTURES": 40, "CHART_FUTURES": 6}


#: how often the streamer sends its heartbeat
HEARTBEAT_SEC = 1.0
#: the largest message, in bytes as received, Schwab's streamer takes; a larger one closes it, 1009
MESSAGE_MAX = 65_535


def refusal(service: str, limit: int, discarded: int) -> str:
    """Schwab's code-19 message, as logged on 2026-10-07 (two spaces before the parenthesis)."""
    return (
        "You've reached the maximum number of symbols allowed.  "
        f"({service}={limit}, DISCARDED={discarded})"
    )


class _Outbox:
    """One connection's frames, each delivered `lag` seconds after it was made, in order."""

    def __init__(self, ws, every: float, clock: Callable[[], float]) -> None:
        self.ws = ws
        self.every = every  # how often the heartbeat is sent
        self.clock = clock  # the time each heartbeat carries
        self.lag = 0.0  # the login is answered at once
        self.queue: asyncio.Queue = asyncio.Queue()

    def send(self, frame: dict | str | None) -> None:
        """Queue a frame (text: sent as it is).

        None closes the socket once every frame before it is sent.
        """
        self.queue.put_nowait((time_et.elapsed() + self.lag, frame))

    async def deliver(self) -> None:
        while (item := await self.queue.get())[1] is not None:
            if (wait := item[0] - time_et.elapsed()) > 0:
                await asyncio.sleep(wait)
            frame = item[1]
            await self.ws.send(frame if isinstance(frame, str) else json.dumps(frame))
        await self.ws.close()

    async def beat(self) -> None:
        while True:
            await asyncio.sleep(self.every)
            self.send({"notify": [{"heartbeat": str(int(self.clock() * 1000))}]})


class LocalStreamer:
    """The streamer on 127.0.0.1 (`url`).

    Each request it receives is kept (`requests`), with the size of the message that carried it
    (`sizes`) and the frames it answered (`answers`); a message over MESSAGE_MAX closes the
    socket. SUBS/ADD hold the keys asked for up to `limits[service]`;
    past it, the request is answered twice, as Schwab answers: code 19 (refusal), then code 0
    ("<COMMAND> command succeeded") when it kept part of the request, or code 24 ("<COMMAND>
    command failed") when it kept none. UNSUBS releases them, and a new connection holds
    nothing.

    Each frame carries the time it was made, read on `clock`; every frame after the login's answer
    reaches the daemon `lag` seconds after it, in order, as frames reach a reader that runs that
    far behind Schwab's stream. Its heartbeat is sent every `beat` seconds.
    """

    #: every streamer not yet closed; tests/conftest.py closes them after each test
    open_now: list[LocalStreamer] = []

    def __init__(
        self,
        limits: dict[str, int],
        data: dict[str, dict | str],
        lag: float = 0.0,
        beat: float = HEARTBEAT_SEC,
        keeps_what_fits: bool = True,
        clock: Callable[[], float] = time_et.now,
    ):
        """Start serving on a port of the system's pick, on a thread of its own."""
        self.limits = dict(limits)
        self.lag = lag
        self.beat = beat
        self.clock = clock
        self.keeps_what_fits = keeps_what_fits
        #: induced condition: a LOGOUT gets no answer and the socket stays open, as on a
        #: connection that has gone silent
        self.silent_on_logout = False
        #: induced condition: the LOGOUT answered with this code, not 0 (Schwab refusing it), its
        #: socket closed after, as after any LOGOUT; None: answered 0
        self.refuses_logout: int | None = None
        #: induced condition: per service, a data entry sent after a LOGOUT arrives and before its
        #: answer, as a stream still delivering sends it
        self.data_on_logout: dict[str, dict] = {}
        #: induced condition: this many connections, in turn, are closed once logged in, as a
        #: dropped connection is
        self.drops = 0
        #: per service, a data entry Schwab sent, streamed once a SUBS on that service is accepted
        self.data = dict(data)
        self.requests: list = []
        self.sizes: list[int] = []  # each request's message, in bytes as received
        self.answers: list = []
        self.open_sockets = 0  # the connections a client has open with it now
        self.held: dict[str, list[str]] = defaultdict(list)
        self.loop = asyncio.new_event_loop()
        ready = threading.Event()
        #: its stop and where it serves, each set once the server has its port (ready)
        self.stop: asyncio.Event
        self.url: str

        async def main():
            self.stop = asyncio.Event()
            async with serve(self._client, "127.0.0.1", 0, max_size=MESSAGE_MAX) as server:
                self.url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
                ready.set()
                await self.stop.wait()

        self.thread = threading.Thread(
            target=self.loop.run_until_complete, args=(main(),), daemon=True
        )
        self.thread.start()
        ready.wait(10)
        LocalStreamer.open_now.append(self)

    async def _client(self, ws) -> None:
        self.held.clear()
        out = _Outbox(ws, self.beat, self.clock)
        tasks = [asyncio.create_task(out.deliver()), asyncio.create_task(out.beat())]
        self.open_sockets += 1
        try:
            async for raw in ws:
                size = len(raw.encode("utf-8") if isinstance(raw, str) else raw)
                for req in json.loads(raw)["requests"]:
                    self.sizes.append(size)
                    if req["command"] == "LOGOUT" and self.silent_on_logout:
                        self.requests.append(req)
                        continue
                    if not self._take(req, out):  # "Streamer will close the connection" (§1)
                        await asyncio.wait([tasks[0]])
                        return
        finally:
            self.open_sockets -= 1
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def _take(self, req: dict, out: _Outbox) -> bool:
        """Answer one request; False once the socket closes after it: the LOGOUT, or a drop."""
        self.requests.append(req)
        if req["command"] == "LOGOUT":
            for entry in self.data_on_logout.values():
                out.send({"data": [entry]})
        frames = self.answer(req)
        for frame in frames:
            self.answers.append(frame)
            out.send(frame)
        if req["command"] == "LOGIN":
            out.lag = self.lag
            if self.drops:
                self.drops -= 1
                out.send(None)
                return False
        if req["command"] == "LOGOUT":
            out.send(None)
            return False
        if (
            req["command"] == "SUBS"
            and req["service"] in self.data
            and frames[-1]["response"][0]["content"]["code"] == 0
        ):
            entry = self.data[req["service"]]  # text is sent as it is, in place of a frame
            out.send(entry if isinstance(entry, str) else {"data": [entry]})
        return True

    def answer(self, req: dict) -> list[dict]:
        """Return the frames Schwab answers `req` with, holding or releasing its keys."""
        service, command = req["service"], req["command"]

        def response(code: int, msg: str) -> dict:
            return {
                "response": [
                    {
                        "service": service,
                        "command": command,
                        "requestid": req["requestid"],
                        "SchwabClientCorrelId": req["SchwabClientCorrelId"],
                        "timestamp": int(self.clock() * 1000),
                        "content": {"code": code, "msg": msg},
                    }
                ]
            }

        if service == "ADMIN" and command == "LOGOUT" and self.refuses_logout is not None:
            return [response(self.refuses_logout, f"{command} command failed")]
        if service == "ADMIN":
            return [response(0, f"{command} command succeeded")]
        keys = req["parameters"]["keys"].split(",")
        fields = req["parameters"].get("fields")
        if (
            command == "SUBS"
            and fields
            and max(map(int, fields.split(","))) > HIGHEST_FIELD[service]
        ):
            return [response(22, "SUBS command failed")]
        held = self.held[service]
        if command == "UNSUBS":
            self.held[service] = [k for k in held if k not in keys]
            return [response(0, "UNSUBS command succeeded")]
        if command == "SUBS":
            held = self.held[service] = []
        new = [k for k in keys if k not in held]
        limit = self.limits[service] if service in self.limits else len(held) + len(new)
        room = max(0, limit - len(held))
        kept = new[:room] if self.keeps_what_fits or len(new) <= room else []
        held.extend(kept)
        succeeded = response(0, f"{command} command succeeded")
        if len(kept) < len(new):
            second = succeeded if kept else response(24, f"{command} command failed")
            return [response(19, refusal(service, limit, len(new) - len(kept))), second]
        return [succeeded]

    def asked(self, service: str) -> list[tuple[str, list[str]]]:
        """(command, keys) of each request on `service`, in order."""
        return [
            (r["command"], r["parameters"]["keys"].split(","))
            for r in self.requests
            if r["service"] == service
        ]

    def sizes_asked(self, service: str) -> list[int]:
        """Return the size, in bytes as received, of each request's message on `service`."""
        return [
            n for n, r in zip(self.sizes, self.requests, strict=True) if r["service"] == service
        ]

    def close(self) -> None:
        """Stop serving and close the event loop it ran on; closing again does nothing more."""
        if self.loop.is_closed():
            return
        self.loop.call_soon_threadsafe(self.stop.set)
        self.thread.join(10)
        self.loop.close()
        LocalStreamer.open_now.remove(self)
