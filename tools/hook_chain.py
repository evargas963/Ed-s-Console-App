"""The ONE hook executor: runs the rostered guards in-process on one payload; worst exit wins.

Wired by `.claude/settings.json` / `.cursor/hooks.json` as
    python tools/hook_chain.py tools/<guard>.py [tools/<guard>.py ...]
for PreToolUse (operator_law_guard + process_lock_guard + operator_yes_guard). One process
instead of one interpreter per guard (measured: ~300 ms vs 2.8-6 s).

What it does, entirely: read the payload; refuse one that is not a JSON object ("cannot judge"
and "judged clean" must not share an exit code); import each guard and call its `main()` on
the identical stdin; a guard that crashes is a BLOCK (unmeasurable is never compliant); on any
block, print which checkout and commit judged the event, so a stale checkout's rule never reads
as a mystery.

It keeps no state between events and never chooses another tree to judge: a session
transcript cannot tell an executed mutation from one the hook refused, so state carried from
it would let one BLOCKED command affect every later event. The guards judge the ACTION in the
payload; the checkout that runs the session is the checkout whose guards run (AGENTS.md,
Authority: work in a worktree).

INVARIANT: BLOCKED OR UNEXECUTED ACTION => ZERO MUTATION => ZERO EFFECT ON ANY LATER EVENT.
There is no place for an effect to live.
"""

from __future__ import annotations

import importlib
import io
import json
import logging
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
log = logging.getLogger(__name__)
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

#: THE roster of tools that carry a shell `command`; both shell guards import it. The terminal
#: tool types its line into the operator's own shell, outside any sandbox.
BASH_TOOLS = frozenset({"Bash", "PowerShell", "Shell", "Monitor", "mcp__terminal__run_in_terminal"})
#: THE roster of those whose command PowerShell runs: the terminal's shell on this machine is it
POWERSHELL_TOOLS = frozenset({"PowerShell", "mcp__terminal__run_in_terminal"})


def runs_no_command(payload: dict) -> bool:
    """Whether a shell-roster tool call runs no command: a Monitor watching a socket (`ws`).

    Every other shell tool always sends its command, and one that does not is refused.
    """
    tool_input = payload.get("tool_input")
    return (
        payload.get("tool_name") == "Monitor"
        and isinstance(tool_input, dict)
        and "command" not in tool_input
    )


def shell_command(tool_input: dict) -> str:
    """Return the command a shell-roster tool call runs: the one read of a hook's `command`.

    Every such call but a watched socket (runs_no_command) sends it; one that does not raises
    here, and the chain refuses the event.
    """
    return tool_input["command"]


#: THE roster of file-target tools that MODIFY a tree: Claude's Edit/Write/MultiEdit/
#: NotebookEdit and Cursor's StrReplace/Delete. Imported by every guard that decides the class;
#: no guard keeps a private copy.
MUTATING_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit", "StrReplace", "Delete"})

#: what the chain says of a payload it cannot read, with why: it judges nothing and refuses
UNJUDGED = (
    "HOOK CHAIN: the hook payload is not a readable JSON object ({}); the event cannot be judged "
    "and is refused. Unreadable is not clean.\n"
)


def _git(*args: str) -> str:
    try:
        r = subprocess.run(
            ["git", *args], cwd=str(REPO), capture_output=True, text=True, timeout=15, check=False
        )
        return r.stdout.strip()  # capture_output with text: always a string
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("HOOK CHAIN: git %s did not run: %s", " ".join(args), e)
        return ""


def judge_banner() -> str:
    """Which checkout and commit judged the event — printed on every block.

    The branch is git's own name for it (`HEAD` when detached); a part git cannot tell is left
    empty, never a word of ours (`_git` logs a git that did not run).
    """
    branch = _git("rev-parse", "--abbrev-ref", "HEAD")
    head = _git("rev-parse", "--short", "HEAD")
    return f"JUDGED BY: {REPO} @ {branch} {head}"


def run_chain(raw_payload: str, members: tuple[str, ...]) -> int:
    """Run every member on the same payload; the worst exit code wins (2 = block).

    A member's main() returns its exit code; one that returns anything else, exits or raises is
    a broken guard, and blocks.
    """
    try:
        parsed = json.loads(raw_payload)
    except (json.JSONDecodeError, ValueError, TypeError) as e:
        sys.stderr.write(UNJUDGED.format(e))
        return 2
    if not isinstance(parsed, dict):
        sys.stderr.write(UNJUDGED.format(f"a JSON {type(parsed).__name__}"))
        return 2
    worst = 0
    for name in members:
        try:
            mod = importlib.import_module(name)
            sys.stdin = io.StringIO(raw_payload)
            rc = mod.main()
        except (Exception, SystemExit):  # a broken guard must scream, not wave through
            log.exception("HOOK CHAIN: %s crashed", name)
            rc = 2
        if not isinstance(rc, int):
            log.error("HOOK CHAIN: %s.main() returned %r, not an exit code", name, rc)
            rc = 2
        worst = max(worst, rc)
    if worst:
        sys.stderr.write(judge_banner() + "\n")
    return 2 if worst else 0


def argv_members(argv: list[str]) -> tuple[str, ...]:
    """Roster from the command line: 'tools/operator_law_guard.py' -> 'tools.operator_law_guard'."""
    out = []
    for a in argv:
        a = a.replace("\\", "/").removeprefix("tools/").removesuffix(".py")
        if a:
            out.append(f"tools.{a}")
    return tuple(out)


def main() -> int:
    members = argv_members(sys.argv[1:])
    if not members:
        sys.stderr.write("HOOK CHAIN: no guard named; the event cannot be judged and is refused.\n")
        return 2
    return run_chain(sys.stdin.read(), members)


if __name__ == "__main__":
    sys.exit(main())
