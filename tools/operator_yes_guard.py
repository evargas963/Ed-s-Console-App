"""OPERATOR YES GUARD: production actions and the operator's yes (CLAUDE.md rule 5).

PreToolUse for shell commands. Each command gets one answer, the strictest of its statements':

  * A start or a clean stop of the capture daemon or the console (`launch.py`, or a launcher's
    `.cmd`) passes outside market hours: the agent posts a notice, stops cleanly with
    `python launch.py stop`, and confirms both are back after a start. In market hours, as the
    running program's /api/health says them (`market_hours`), it is refused: the day's product
    merges deploy after the close in one restart. A fix for something broken on the operator's
    screen is the one exception, deployed at once with a notice and named on the command line
    (`# live fault: <what is broken>`). A program that does not answer is started at any hour,
    and one from before the key, which says nothing of the hours, as every program was.
  * Killing the daemon, the console or launch.py from outside is refused: on Windows every such
    stop (Stop-Process with or without -Force, taskkill /F, kill, .Kill(), WMI/CIM) ends the
    process without its shutdown, so what the daemon holds in memory is lost. The clean stop is
    `python launch.py stop`. A stop by process id or image name is judged by what each target
    process runs (its command line) and where (the production checkout): a stop of nothing in
    production passes; a target whose command line cannot be read is put to the operator. A stop
    whose targets are chosen only when it runs (a variable, a pipe) is refused when the command
    names the daemon or the console, and put to the operator while either runs.
  * A stop or restart of the machine is put to the operator; a merge is not (AGENTS.md, Working).

Limits: shell commands are judged on the statements they run, as tools/shell_parse.read reads them
(behind a keyword, a wrapper or a subshell, inside a shell's command string), never on names
they only mention (a read, a diff or a search naming a launcher passes); code inside `python -c`
or a heredoc a python reads is not judged here.
"""

from __future__ import annotations

import json
import re
import sys
from fnmatch import fnmatch
from pathlib import Path, PureWindowsPath

import psutil

import runtime_layout
from tools.hook_chain import BASH_TOOLS, POWERSHELL_TOOLS, runs_no_command
from tools.keep_going import program_health, restart_held
from tools.shell_parse import PYTHON, Statement, program_name, read

REPO = Path(__file__).resolve().parent.parent
PASS, ASK, DENY = "pass", "ask", "deny"
#: the production processes and what starts them
PROCESS_NAMES = ("streaming.capture", "uvicorn", "server:app")
LAUNCHERS = ("start_capture_daemon", "start_ed_console")
#: a command line that carries one of these is production's (launch.py among them)
PRODUCTION_MARKS = (*PROCESS_NAMES, *LAUNCHERS, "launch.py")
#: programs that end a process from outside
STOPPERS = ("stop-process", "spps", "taskkill", "kill", "tskill", "pskill")
#: programs that stop or restart the machine
MACHINE_STOPPERS = ("stop-computer", "restart-computer", "shutdown")
#: process objects removed through WMI/CIM
WMI_STOPS = ("remove-ciminstance", "remove-wmiobject")
#: programs that open or run a file or command line they are handed: `explorer.exe x.cmd`
OPENERS = ("explorer", "cmd", "start", "start-process", "saps", "invoke-item", "ii", "wmic")
#: what names a fix for something broken on the operator's screen, on the command line
LIVE_FAULT = re.compile(r"#\s*live fault:\s*\S", re.I)
#: process ids and image names a stop names (Stop-Process -Id, taskkill /PID, ProcessId=N;
#: -Name, /IM, Get-Process <name>, Name='x.exe')
_PIDS = re.compile(r"(?:-id|/pid|processid\s*=)\s*['\"]?(\d[\d,\s]*)", re.I)
_NAMES = re.compile(
    r"(?:-name|-processname|/im|get-process)\s+['\"]?([\w.*]+)|\bname\s*(?:=|like)\s*['\"]([\w.*%]+)"
    r"|/fi\s+['\"]?imagename\s+eq\s+([\w.*]+)",  # taskkill's filter names the image as /IM does
    re.I,
)


def _printed(st: Statement) -> bool:
    """Return whether a PowerShell statement's program word is a quoted phrase or a here-string.

    Such a word is a string PowerShell prints, not a program (bash runs a quoted program path).
    """
    raw0 = st.raw[0]
    return st.powershell and (
        raw0[:2] in ("@'", '@"')
        or (
            raw0[:1] in "\"'"
            and " " in raw0
            and not st.words[0].lower().endswith((".bat", ".cmd", ".exe"))
        )
    )


def _kills(st: Statement) -> bool:
    """Return whether the statement `st` ends a process from outside.

    The ways are a stopper, a .Kill() call, wmic's delete or terminate, CIM/WMI's Terminate, a
    removed process object.
    """
    name = st.program
    args = [a.lower() for a in st.words[1:]]
    if name in STOPPERS or any(
        ".kill(" in r.lower() and not r.startswith(("'", '"', "@'", '@"')) for r in st.raw
    ):  # a quoted string or here-string is text
        return True
    if name == "wmic":
        return "process" in args and any(a in ("delete", "terminate") for a in args)
    if name in ("invoke-cimmethod", "invoke-wmimethod"):
        return "terminate" in args
    return name in WMI_STOPS and (st.upstream is not None or "win32_process" in " ".join(args))


#: the listings whose output, piped straight into a kill, are its targets
LISTINGS = ("get-process", "gps", "ps", "get-ciminstance", "gcim", "get-wmiobject", "gwmi")


#: what the guard reads of a process
_READ = ["pid", "name", "cmdline", "cwd"]


def _processes() -> list[dict]:
    """Return every running process's _READ fields, as psutil lists them.

    A process that ends while listed is left out, and a field Windows does not let this user read
    is None (psutil.process_iter, ad_value).
    """
    return [p.info for p in psutil.process_iter(_READ, ad_value=None)]


def _targets(st: Statement, upstream: list[str] | None) -> tuple[list[dict], bool]:
    """Return the running processes a kill statement `st` reaches, and whether it reaches more.

    The processes are those it reaches by the ids and image names it names (a stopper's bare ids
    and names among them), or that the listing piped straight into it names (`upstream`, its words
    as written: Get-Process, Get-CimInstance ...). The flag is whether it also reaches processes
    chosen only when it runs: a target held in a variable ($ids, $_.ProcessId), a pipe from
    anything but a listing (a filter), or none named at all.
    """
    text = st.text
    later = any(t.startswith("$") for t in st.words[1:] if upstream is None) or (
        upstream is not None and program_name(upstream[0]) not in LISTINGS
    )
    if upstream is not None and not later:
        text += " " + " ".join(upstream)
    pids = {int(p) for m in _PIDS.finditer(text) for p in re.split(r"[,\s]+", m.group(1)) if p}
    names = {
        next(g for g in groups if g).lower().removesuffix(".exe").replace("%", "*")
        for groups in _NAMES.findall(text)
    }
    if st.program in STOPPERS:
        for arg in (t for t in st.words[1:] if not t.startswith(("-", "/", "$", "(", "@("))):
            for part in arg.split(","):
                pids.update([int(part)] if part.isdigit() else [])
                names.update(
                    [part.lower().removesuffix(".exe")] if part and not part.isdigit() else []
                )
    found = [
        p
        for p in _processes()
        # a name Windows does not show (None) matches no image name; its id still reaches it
        if p["pid"] in pids or (p["name"] is not None and _named(p["name"], names))
    ]
    return found, later or not (pids or names)


def _named(name: str, names: set[str]) -> bool:
    """Return whether the image `name` is one of `names` (patterns; `python` takes python3.13)."""
    image = name.lower().removesuffix(".exe")
    return any(fnmatch(image, n) or (n.startswith("python") and image.startswith(n)) for n in names)


def _production_running() -> bool:
    """Whether the daemon, the console or launch.py runs on this machine now."""
    return any(
        _production(p) is not False
        for p in _processes()
        if p["name"] is not None and p["name"].lower().startswith("python")
    )


def _production(proc: dict) -> bool | None:
    """Return whether the process `proc` (its _READ fields) is the daemon, the console or launch.py.

    It is when its command line carries one of their marks and it runs in the production checkout
    (runtime_layout.runtime_root(), which every worktree resolves to; a worktree's test console is
    not production). None when either cannot be read.
    """
    if proc["cmdline"] is None or proc["cwd"] is None:
        return None
    line = " ".join(proc["cmdline"]).lower()
    return (
        any(m in line for m in PRODUCTION_MARKS)
        and Path(proc["cwd"]).resolve() == runtime_layout.runtime_root().resolve()
    )


def _starts_production(word: str) -> bool:
    """Whether a word names what starts production: a launcher (its `.cmd` or `.bat`), launch.py."""
    name = program_name(word)
    return PureWindowsPath(name).stem in LAUNCHERS or name == "launch.py"


def _starts_or_stops(st: Statement) -> bool:
    """Whether the statement runs production's start or clean stop.

    `launch.py` run by a python (its stop, its start), the daemon's or the console's module run by
    one, a launcher run, or either handed to a program that opens or runs it
    (`explorer.exe start_ed_console.cmd`). A read, a diff or a search that only names one does not
    run it.
    """
    name, args = st.program, st.words[1:]
    if PYTHON.fullmatch(name):
        if "-m" in args:
            module = args[args.index("-m") + 1 :][:1]
            return any(mark in m for m in module for mark in PROCESS_NAMES)
        script = next((a for a in args if not a.startswith("-")), "")
        return program_name(script) == "launch.py"
    if name in OPENERS:
        return any(_starts_production(a) for a in args)
    return PureWindowsPath(name).stem in LAUNCHERS


def _in_market_hours() -> str | None:
    """Return why the running program holds its restarts (keep_going.restart_held), or None.

    None too when nothing answers: a program that is down is started at any hour.
    """
    health = program_health()
    if health is None:
        return None
    if not isinstance(health, dict):
        return f"its /api/health answered {health}"
    return restart_held(health)


def decide(payload: dict) -> tuple[str, list[str]]:
    """Return the answer to the action in `payload` (PASS, ASK or DENY), with its reasons."""
    if payload.get("tool_name") not in BASH_TOOLS or runs_no_command(payload):
        return PASS, []
    cmd = payload["tool_input"]["command"]  # always sent for a shell tool; missing: refused
    asks, denies = [], []
    statements = [
        st
        for st in read(cmd, powershell=payload.get("tool_name") in POWERSHELL_TOOLS)
        if st.words and not _printed(st)
    ]
    # `$x = <listing>` with nothing piped after it: a kill naming $x reaches what the listing names
    listed = {
        st.env[-1][:-1].lower(): list(st.raw)
        for st in statements
        if st.env
        and st.env[-1].startswith("$")
        and st.env[-1].endswith("=")
        and not any(s.upstream is st for s in statements)
    }
    if any(_starts_or_stops(st) for st in statements) and not LIVE_FAULT.search(cmd):
        hours = _in_market_hours()
        if hours is not None:
            denies.append(
                f"starts or stops production in market hours ({hours}): production is not "
                "restarted then, and the day's product merges deploy after the close in one "
                "restart (docs/decisions.md). For a fix to something broken on the operator's "
                "screen, post a notice and end the command with `# live fault: <what is broken>`"
            )
    for st in statements:  # every check on every statement; the strictest answer wins
        if st.program in MACHINE_STOPPERS:
            asks.append(
                "stops or restarts the machine, and the daemon and console with it "
                "(CLAUDE.md rule 5: production)"
            )
        if _kills(st):
            upstream = (
                list(st.upstream.raw)
                if st.upstream is not None and st.upstream.raw
                else next(
                    (
                        listed[v]
                        for t in st.words[1:]
                        for v in [t.lower().split(".")[0]]
                        if v in listed
                    ),
                    None,
                )
            )
            found, later = _targets(st, upstream)
            seen = [_production(p) for p in found]
            if any(seen) or (later and any(m in cmd.lower() for m in PRODUCTION_MARKS)):
                denies.append(
                    "kills the daemon, the console or launch.py: "
                    "on Windows that skips its shutdown "
                    "and loses what the daemon holds; stop them with `python launch.py stop`"
                )
            else:
                if None in seen:
                    asks.append(
                        "stops a process whose command line cannot be read "
                        "(CLAUDE.md rule 5: production)"
                    )
                if later and _production_running():
                    asks.append(
                        "stops processes chosen only when it runs "
                        "while the daemon or the console runs "
                        "(CLAUDE.md rule 5: production)"
                    )
    return (DENY, denies) if denies else (ASK, asks) if asks else (PASS, [])


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        sys.stderr.write("BLOCKED: invalid hook payload.\n")
        return 2
    if not isinstance(payload, dict):
        sys.stderr.write("BLOCKED: the hook payload is not an object.\n")
        return 2
    answer, why = decide(payload)
    if answer == DENY:
        sys.stderr.write("BLOCKED (operator_yes_guard): " + "; ".join(why) + "\n")
        return 2
    if answer == ASK:
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "ask",
                        "permissionDecisionReason": "Needs the operator's yes: " + "; ".join(why),
                    }
                }
            )
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
