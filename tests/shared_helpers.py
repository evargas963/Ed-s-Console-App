"""Helpers more than one test file uses, each defined once."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import csv
import functools
import json
import logging
import math
import socket
import subprocess
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import override

import psutil
from starlette.routing import BaseRoute, Mount, Route, WebSocketRoute

import time_et
from option_contract import OptionContract
from time_et import ET

_FX = Path(__file__).resolve().parent / "fixtures"
_ROOT = _FX.parent.parent
log = logging.getLogger(__name__)


async def until[T](
    ok: Callable[[], T], seconds: float = 30.0, state: Callable[[], object] = lambda: None
) -> T:
    """Return `ok()`'s first true value, looked at every 0.02 s; fail after `seconds`.

    The wait on state that announces no event (a thread's count, a row in a file): a poll with a
    time-out, never a bare sleep (Fowler, "Eradicating Non-Determinism in Tests"). The failure
    says `state()`. Where the code announces the moment (a task's end, a queue, an event), a test
    awaits that instead.
    """
    end = time_et.elapsed() + seconds
    while not (seen := ok()):
        assert time_et.elapsed() < end, f"not reached in {seconds} s: {state()}"
        await asyncio.sleep(0.02)
    return seen


@contextlib.contextmanager
def serving_health(session: str | None, status: int = 200, **fields: object) -> Iterator[int]:
    """Yield a port whose /api/health serves `session` and `fields`, or one nothing answers.

    A field not given is not served, as a program from before it serves none. None for `session`
    gives a port bound and never listening, so a connection is refused. With another `status`
    than 200 it answers a plain-text error page instead, as a server that is up and failing does.
    INDUCED: the program is a stand-in of the test's own.
    """
    if session is None:
        with socket.socket() as bound:
            bound.bind(("127.0.0.1", 0))
            yield bound.getsockname()[1]
        return
    answer = {"market_session": session, **fields}
    body = json.dumps(answer).encode() if status == 200 else b"Internal Server Error"

    class Health(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

    stand_in = ThreadingHTTPServer(("127.0.0.1", 0), Health)
    threading.Thread(target=stand_in.serve_forever, daemon=True).start()
    try:
        yield stand_in.server_address[1]
    finally:
        stand_in.shutdown()
        stand_in.server_close()


def end_processes(found: list[psutil.Process]) -> None:
    """Kill each process found; one that has ended since it was found is passed over, said.

    A process can end between being found and being killed (a window that closes on its own):
    psutil's own recipe for ending a tree of processes passes it over rather than raise.
    """
    for p in found:
        try:
            p.kill()
        except psutil.NoSuchProcess as e:
            log.info("it had ended before the kill: %s", e)


def end_tree(proc: subprocess.Popen) -> None:
    """End a process a test started and every process under it, and wait for each to end.

    The tree is read first and each of it killed, never the first process alone: a process under
    it can outlive that kill (a venv's python.exe runs the interpreter as a child of its own, and a
    child that leaves its parent's job outlives both). One that has already ended is passed over,
    said (psutil's own recipe for a process tree). Every test that starts a process ends it here,
    in a fixture's teardown or a `finally`, so a failure ends it too. The tree is read only while
    the process runs: Popen holds it until it is reaped, so its pid is still its own, where an
    ended one's may already be another program's.
    """
    tree: list[psutil.Process] = []
    if proc.poll() is None:
        try:
            tree = psutil.Process(proc.pid).children(recursive=True)
        except psutil.NoSuchProcess as e:
            log.info("it had ended before its tree was read: %s", e)
    proc.kill()
    end_processes(tree)
    proc.wait(timeout=30)
    psutil.wait_procs(tree, timeout=30)


class TimerCountingLoop(asyncio.SelectorEventLoop):
    """asyncio's own event loop, counting each timer scheduled on it (call_at); nothing else."""

    timers = 0

    def call_at(self, when, callback, *args, context=None):
        self.timers += 1
        return super().call_at(when, callback, *args, context=context)


def et_ts(s: str) -> float:
    """Return the epoch seconds of the ET wall time `s` (ISO format)."""
    return datetime.fromisoformat(s).replace(tzinfo=ET).timestamp()


def expiration_of(contracts: Iterable[Mapping[str, object] | OptionContract], day: str) -> str:
    """Return the one expirationDate Schwab sent `contracts` of the ET `day` (YYYY-MM-DD).

    A test names an expiry by its day; the panels take Schwab's expirationDate as sent (operator,
    message 102), read here from the captured chain itself: each contract as Schwab sent it (a
    dict) or as read (an OptionContract). Two instants on one day raise.
    """
    (sent,) = {
        x
        for c in contracts
        if isinstance(
            x := c.expirationDate if isinstance(c, OptionContract) else c.get("expirationDate"),
            str,
        )
        and time_et.expiration_day(x).isoformat() == day
    }
    return sent


def norm_cdf(x: float) -> float:
    """Return the standard normal distribution function at `x`."""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def write(repo: Path, name: str, text: str) -> None:
    """Write `text` to the file `name` under `repo`, making its folders."""
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(text, encoding="utf-8")


def fixture_json(name: str) -> dict:
    """Return the captured file tests/fixtures/`name`, parsed."""
    return json.loads((_FX / name).read_text(encoding="utf-8"))


def git(cwd: Path, *args: str) -> str:
    """Run git with `args` in `cwd`; return what it printed."""
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout.strip()


def node_json(script: str, cwd: Path, env: dict[str, str]):
    """Run the ES module `script` in node in `cwd` with `env`; return the last line it printed.

    The line is read as JSON. The run must succeed.
    """
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def sent(messages: list[dict], key: str) -> list[dict]:
    """`key`'s messages among the stream's `messages`, in receive order."""
    return [m for m in messages if m["content"]["key"] == key]


def rail_levels(body: dict) -> list[dict]:
    """Every level a Confluence answer serves: each row's tags, then the levels past the rows."""
    tags = [tag for row in body["rows"] for tag in row["tags"]]
    return [*tags, *body["levels_above"], *body["levels_below"]]


def served_paths(routes: Iterable[BaseRoute]) -> set[str]:
    """Return the path of each of `routes`: every kind of route the app serves has one."""
    paths: set[str] = set()
    for route in routes:
        assert isinstance(route, Route | WebSocketRoute | Mount), route
        paths.add(route.path)
    return paths


def decimals(x: float, places: int, scale: int = 0) -> str:
    """Return `x` times 10**`scale` to `places` decimals as the screen shows it, worked here.

    Apart from the producer: the decimal digits the number was sent with (its shortest repr:
    Schwab's 0.595 is 0.595, never the binary 0.59499...), a half rounded away from zero, as a
    bank rounds (operator, message 28: "the most precise data from Schwab but then on the screen
    only two decimal points").
    """
    exact = Decimal(repr(float(x))).scaleb(scale)
    return format(exact.quantize(Decimal(10) ** -places, ROUND_HALF_UP), "f")


def counted(x: float) -> str:
    """Return a count as the screen shows it, whole with separators, rounded as `decimals`."""
    return f"{int(decimals(x, 0)):,}"


def signed(x: float, places: int) -> str:
    """Return a signed change as AGENTS.md rule 13 writes it, worked here apart from the producer.

    Rounded as `decimals`. Its true direction is kept when it rounds to zero (-0.004 is "-0.00");
    exactly 0 has no direction, so it carries no sign ("0.00").
    """
    shown = decimals(abs(x), places)
    return shown if x == 0 else ("-" if x < 0 else "+") + shown


def dictionary_rows(name: str) -> list[dict[str, str]]:
    """Return the rows of docs/`name`, a half of the data dictionary, each by its column names."""
    with (_ROOT / "docs" / name).open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def origins(source: str) -> list[str]:
    """Return each origin a dictionary row's source names: a value with several joins them by `|`.

    A served value that is one of several Schwab fields as sent (a contract's delta: the stream's,
    a /quotes answer's or the chain's, whichever Schwab timed newest) names every one of them, as
    column lineage lists every input of an output (`docs/SOURCES.md` openlineage-column-lineage).
    """
    return source.split("|")


def off_schwabs_list(sources: Iterable[str]) -> list[str]:
    """Return each `schwab:` origin among `sources` that is no canonical field of Schwab's list."""
    listed = {f"schwab:{r['canonical_field']}" for r in dictionary_rows("schwab_fields.csv")}
    named = {o for s in sources for o in origins(s) if o.startswith("schwab:")}
    return sorted(named - listed)


@functools.cache
def _module_body(path: Path) -> list[ast.stmt]:
    """Return the top-level statements of the source file `path`, parsed once a test process."""
    return ast.parse(path.read_text(encoding="utf-8")).body


def defined(name: str) -> bool:
    """Whether `module.function` or `module.Class.method` names a function the repository holds."""
    parts = name.split(".")
    for cut in range(len(parts) - 1, 0, -1):
        path = _ROOT.joinpath(*parts[:cut]).with_suffix(".py")
        if path.is_file():
            body = _module_body(path)
            for part in parts[cut:]:
                found = [
                    n
                    for n in body
                    if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
                    and n.name == part
                ]
                if not found:
                    return False
                body = found[0].body
            return True
    return False
