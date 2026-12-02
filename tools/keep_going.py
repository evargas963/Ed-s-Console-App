"""The Stop hook (AGENTS.md, Working): every order answered, production on main, no idle stop.

A turn ends only when its final message begins `WAITING ON OPERATOR:` (decide).

Every message is read and every order answered: an order of the operator's is done, not chosen,
and the agent says at once whether a message is an order and what it breaks. Each message he sends
is recorded as message n in the session's ledger in ORDERS (`record_message`, run by
tools/wiring_rules.py on every message), and a stop is refused while a message is unread or an
order unanswered.
The agent reads message n with a line `MESSAGE n READ: ORDER - <what>; BREAKS: <what it breaks or
conflicts with, or nothing>` or `MESSAGE n READ: NOT AN ORDER - <why>`, put to him to correct; an
order is answered with `ORDER n DONE: <evidence>` or `ORDER n PUSHBACK: <reason>`. A reading and
an answer are kept, so each is given once. The ledger is the session's, outside the repository.

Production runs, and runs what main holds outside market hours: a stop is refused while nothing
answers on the console's port, or while the production checkout (this file's own, where the hooks
run) is not at its `origin/main` and the program's /api/health says it is outside market hours (the
day's product merges deploy after the close), unless the final message begins
`WAITING ON OPERATOR:` (he may stop it himself). `origin/main` is as last fetched. Wired by
`.claude/settings.json` (Stop).

    python tools/keep_going.py < payload.json
Prints Claude Code's `{"decision": "block", "reason": ...}` to refuse the stop; prints nothing to
let it end. The final message is the payload's `last_assistant_message` when Claude Code sends
one, else the transcript's last assistant entry (a line that is not a JSON object is skipped, so
one damaged line never decides every later stop). A payload, transcript or ledger it cannot read
exits 2 with the reason, which also refuses the stop: "cannot judge" never reads as "may stop"
(tests/test_hook_chain_v1.py).
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
WAITING = "WAITING ON OPERATOR:"
log = logging.getLogger("keep_going")


#: how much of the transcript's end is read first (a long session's transcript runs past 100 MB)
TAIL_BYTES = 4 * 1024 * 1024


def _last_assistant(text: str) -> dict | None:
    """Return the agent's own last assistant entry; a damaged line is said and decides nothing."""
    last = None
    for n, line in enumerate(text.splitlines(), 1):
        try:
            entry = json.loads(line)
        except ValueError as e:
            log.warning(
                "keep_going: transcript line %d is not JSON, so it decides nothing: %s", n, e
            )
            continue
        if (
            isinstance(entry, dict)
            and entry.get("type") == "assistant"
            and not entry.get("isSidechain")  # a subagent's message is not the agent's
        ):
            last = entry
    return last


def last_message(transcript: Path) -> str:
    """Return the text of the transcript's last assistant entry (JSON lines).

    "" when that entry carries no text (a turn ending on a tool call), so an older message never
    stands in for it. The end of the file is read first; the whole file only when the end holds no
    assistant entry.
    """
    with transcript.open("rb") as f:
        size = f.seek(0, 2)
        f.seek(max(0, size - TAIL_BYTES))
        if size > TAIL_BYTES:
            f.readline()  # the tail begins inside a line: its first whole line follows
        tail = f.read().decode("utf-8", errors="replace")
    last = _last_assistant(tail)
    if last is None and size > TAIL_BYTES:
        last = _last_assistant(transcript.read_text(encoding="utf-8", errors="replace"))
    message = last.get("message") if last is not None else None
    parts = message.get("content") if isinstance(message, dict) else None
    return "\n".join(
        p["text"]
        for p in (parts if isinstance(parts, list) else [])
        if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str)
    )


#: one ledger per session: a line per message the operator sent, per reading and per answer
ORDERS = Path(tempfile.gettempdir()) / "ed_orders"
#: the agent's reading of message n: an order with what it breaks, or not an order with why
READ = re.compile(
    r"^MESSAGE (\d+) READ: (?:(ORDER) - [^\n]*?\S[^\n]*?; BREAKS:[ \t]*\S|NOT AN ORDER - [ \t]*\S)",
    re.M,
)
#: the agent's answer to order n, with its evidence or reason
ANSWER = re.compile(r"^ORDER (\d+) (?:DONE|PUSHBACK):[ \t]*\S", re.M)


#: a session id as Claude Code sends it, safe as a file name
SESSION = re.compile(r"[\w-]+")


def session(payload: dict) -> str:
    """Return the payload's session id as sent.

    One that is missing or not a plain name raises, so the hook fails closed instead of filing the
    session under a name of its own.
    """
    sid = payload["session_id"]
    if not isinstance(sid, str) or not SESSION.fullmatch(sid):
        raise ValueError(sid)
    return sid


def _ledger(payload: dict, orders: Path) -> Path:
    return orders / f"{session(payload)}.jsonl"


def _entries(ledger: Path) -> list[dict]:
    if not ledger.exists():
        return []
    return [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line]


#: a notice the app puts in front of the operator's words, or after them, in the one prompt
NOTICE = re.compile(r"<system-reminder\b[^>]*>.*?</system-reminder>", re.S)
#: how the app wraps a paste of the operator's: his words, though the prompt begins with a tag
PASTE = "<pasted_content"


def record_message(payload: dict, orders: Path = ORDERS) -> int | None:
    """Record the operator's message as the session's next message and return its number.

    His words are recorded with the app's notices (`<system-reminder>`) taken out. None for a
    prompt that is only notices or an event the app sends as a message (`<task-notification>`,
    `<ci-monitor-event>`), which no one sent.
    """
    said = payload.get("prompt")
    if not isinstance(said, str):
        return None
    said = NOTICE.sub("", said).strip()
    if not said or (said.startswith("<") and not said.startswith(PASTE)):
        return None
    ledger = _ledger(payload, orders)
    n = sum("message" in e for e in _entries(ledger)) + 1
    orders.mkdir(exist_ok=True)
    with ledger.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"n": n, "message": said}) + "\n")
    return n


def open_messages(payload: dict, last: str, orders: Path = ORDERS) -> list[tuple[int, str, str]]:
    """Return the session's messages not yet read ("read") and orders not yet answered ("answer").

    They are taken after keeping the readings and answers `last` gives.
    """
    ledger = _ledger(payload, orders)
    entries = _entries(ledger)
    given = {e["n"]: e["message"] for e in entries if "message" in e}
    read = {e["read"]: e["order"] for e in entries if "read" in e}
    answered = {e["answered"] for e in entries if "answered" in e}
    new_read = {
        int(n): order == "ORDER" for n, order in READ.findall(last) if int(n) in given.keys() - read
    }
    read |= new_read
    new_answers = {int(n) for n in ANSWER.findall(last)} & {n for n, o in read.items() if o}
    new_answers -= answered
    if new_read or new_answers:
        with ledger.open("a", encoding="utf-8") as f:
            f.writelines(
                json.dumps({"read": n, "order": o}) + "\n" for n, o in sorted(new_read.items())
            )
            f.writelines(json.dumps({"answered": n}) + "\n" for n in sorted(new_answers))
    return [
        (n, text, "read" if n not in read else "answer")
        for n, text in sorted(given.items())
        if n not in read or (read[n] and n not in answered | new_answers)
    ]


#: the console's port, as launch.py reads it
CONSOLE_PORT = int(os.environ.get("ED_CONSOLE_PORT", "8000"))
#: what names a fix for something broken on the operator's screen on a command line, the one
#: exception to what market hours hold (in_market_hours): its restart and its push go at once
LIVE_FAULT = re.compile(r"#\s*live fault:\s*\S", re.I)


def program_health(port: int = CONSOLE_PORT) -> dict | str | None:
    """Return the running program's /api/health answer, the one read of it the hooks make.

    The answer's JSON object; its status line when the answer is not one (an error page, a
    program starting), logged; None when nothing answers on 127.0.0.1 `port`, logged with why.
    """
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2.0) as conn:
            conn.sendall(b"GET /api/health HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n")
            answer = b""
            while chunk := conn.recv(65536):
                answer += chunk
    except OSError as e:
        log.info("the program's /api/health did not answer: %s", e)
        return None
    status = answer.partition(b"\r\n")[0].decode("latin-1")
    try:
        health = json.loads(answer.partition(b"\r\n\r\n")[2])
    except ValueError as e:
        log.warning("the program's /api/health answer is not JSON (%s): %s", status, e)
        return status
    if not isinstance(health, dict):
        log.warning("the program's /api/health answer is not an object (%s)", status)
        return status
    return health


def restart_held(health: dict) -> str | None:
    """Return why the program's /api/health answer `health` holds production's restarts, or None.

    Held while it says market hours (`market_hours` true) or cannot say (null). A program from
    before the key serves none: it says nothing of the hours and restarts as every program did
    before the rule (docs/decisions.md 2026-12-01), so the deploy that brings the key is not held.
    """
    if "market_hours" not in health or health["market_hours"] is False:
        return None
    return f"its /api/health says market_hours {health['market_hours']}"


def in_market_hours(port: int = CONSOLE_PORT) -> str | None:
    """Return why the running program holds what market hours hold (restart_held), or None.

    The guards' one reading of it: a restart, a push and a pyright run wait while it holds. None
    when nothing answers (a program that is down holds nothing); an answer that is not a JSON
    object (an error page, a program starting) cannot say, so it holds.
    """
    health = program_health(port)
    if health is None:
        return None
    if not isinstance(health, dict):
        return f"its /api/health answered {health}"
    return restart_held(health)


def production_wrong(repo: Path = REPO, port: int = CONSOLE_PORT) -> str | None:
    """Return why production is not running main, or None when it is.

    The reasons are nothing answering on 127.0.0.1 `port`, or, unless its restarts are held, the
    checkout at `repo` beside its `origin/main`. While they are held (restart_held: market hours,
    or the program cannot say), production is not restarted for a change and the day's merges
    deploy after the close, so a checkout behind main is no reason.
    """
    health = program_health(port)
    if health is None:
        return (
            f"nothing listens on 127.0.0.1:{port}: Ed Console is not running. Find why "
            "(its log, the machine's boot time), then start it (the deploy skill)."
        )
    if not isinstance(health, dict) or restart_held(health) is not None:
        return None
    head, main = (
        subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--short", ref],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        for ref in ("HEAD", "origin/main")
    )
    if head != main:
        return f"production's checkout is at {head}, main at {main}: deploy it (the deploy skill)."
    return None


def decide(
    last: str,
    open_orders: Sequence[tuple[int, str, str]] = (),
    production: str | None = None,
) -> str | None:
    """Return why the stop is refused, or None when it may end.

    An unread message or an unanswered order refuses the stop, WAITING ON OPERATOR or not. Every
    other stop is refused unless the final message begins WAITING ON OPERATOR: work stops only for
    what the operator must decide, a question for him or what only he can make clear. A report, a
    wait on CI or a finished order is not a stop.
    """
    if open_orders:
        return (
            "The operator's messages are not all read and answered. Read each one and put your "
            "reading to him to correct: `MESSAGE n READ: ORDER - <what it orders>; BREAKS: "
            "<what it breaks or which earlier order it conflicts with, or nothing>`, or "
            "`MESSAGE n READ: NOT AN ORDER - <why>`. Once he tells you to do something, you do "
            "it; you do not choose: answer each order with `ORDER n DONE: <evidence>`, or "
            "`ORDER n PUSHBACK: <reason>` only when it is not allowed or not possible.\n"
            + "\n".join(
                f"{'MESSAGE' if need == 'read' else 'ORDER'} {n}: {text[:400]}"
                for n, text, need in open_orders
            )
        )
    if last.lstrip().startswith(WAITING):
        return None
    if production is not None:
        return "Production does not run main: " + production
    return (
        "Keep working: the operator's order is to work through the census without stopping. Take "
        "the next workable row (the tracker's next list, then the census); a wait on CI is filled "
        "with it. Stop only for what he must decide: begin the final message `WAITING ON "
        "OPERATOR:` and say what."
    )


def main() -> int:
    """Answer the Stop hook's payload on stdin: a refusal to stop, with its reason, or nothing."""
    try:
        payload = json.load(sys.stdin)
        said = payload.get("last_assistant_message")
        last = said if isinstance(said, str) else last_message(Path(payload["transcript_path"]))
        why = decide(last, open_messages(payload, last), production_wrong())
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        subprocess.CalledProcessError,
    ) as e:
        sys.stderr.write(
            f"keep_going cannot judge the stop ({e!r}); keep working and fix the hook\n"
        )
        return 2
    if why is not None:
        print(json.dumps({"decision": "block", "reason": why}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
