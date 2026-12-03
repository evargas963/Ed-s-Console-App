"""tools/hook_chain.py — the ONE hook executor, and the adversarial proofs of its invariant.

Every proof drives the REAL executor and the REAL wired guards over a subprocess boundary
with the payload on stdin, exactly as the hosts run it. Nothing is mocked.

THE INVARIANT: BLOCKED OR UNEXECUTED ACTION => ZERO MUTATION => ZERO EFFECT ON ANY LATER
EVENT. The executor keeps no state and chooses no other tree: the checkout running the session
judges every event from that event's payload alone (a session transcript cannot tell an
executed mutation from one the hook refused).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import types
from collections.abc import Callable
from pathlib import Path

import pytest

import time_et
from tests.shared_helpers import serving_health
from tools import process_lock_guard as plg
from tools.hook_chain import BASH_TOOLS, argv_members, run_chain

pytestmark = pytest.mark.rail

ROOT = Path(__file__).resolve().parent.parent

_ENV = {**os.environ, "PYTHONIOENCODING": "utf-8"}
PRE_ROSTER = ("tools/operator_law_guard.py", "tools/process_lock_guard.py")
#: what both hosts wire: the roster above plus the operator's-yes guard
#: (tests/test_operator_yes_guard_v1.py)
WIRED_ROSTER = PRE_ROSTER + ("tools/operator_yes_guard.py",)


def _chain(
    payload, roster: tuple[str, ...] = PRE_ROSTER, root: Path = ROOT, env: dict[str, str] = _ENV
) -> subprocess.CompletedProcess[str]:
    # Claude Code sends the session's folder with every event: a payload naming none is sent from
    # `root`, the checkout whose hooks run
    raw = payload if isinstance(payload, str) else json.dumps({"cwd": str(root), **payload})
    return subprocess.run(
        [sys.executable, str(root / "tools" / "hook_chain.py"), *roster],
        cwd=str(root),
        input=raw,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=180,
    )


def bash(command: str, cwd: Path | None = None, tool: str = "Bash") -> dict:
    """Return the PreToolUse payload of a shell command, run from `cwd` when one is named."""
    out = {"tool_name": tool, "tool_input": {"command": command}}
    if cwd is not None:
        out["cwd"] = str(cwd)
    return out


def edit(path: Path, cwd: Path | None = None) -> dict:
    """Return the PreToolUse payload of an Edit of `path`, from `cwd` when one is named."""
    out = {"tool_name": "Edit", "tool_input": {"file_path": str(path)}}
    if cwd is not None:
        out["cwd"] = str(cwd)
    return out


#: Every module the wired PreToolUse roster imports, so a scratch checkout runs the REAL guards.
_GUARD_MODULES = (
    "hook_chain.py",
    "keep_going.py",
    "operator_law_guard.py",
    "process_lock_guard.py",
    "operating_process_lock.py",
    "pretooluse_guard.py",
    "shell_parse.py",
    "__init__.py",
)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
    )


def _checkout_with_the_wired_guards(root: Path) -> Path:
    """Build a scratch checkout carrying THIS tree's guard modules.

    So the chain is driven from a checkout whose git topology the test CONSTRUCTS instead of
    inheriting the machine's.
    """
    (root / "tools").mkdir(parents=True)
    for rel in _GUARD_MODULES:
        shutil.copy(ROOT / "tools" / rel, root / "tools" / rel)
    return root


def _primary_and_linked(tmp_path: Path) -> tuple[Path, Path]:
    """Build the two topologies the guards distinguish, by git itself.

    A PRIMARY checkout (`.git` is a directory — a CI clone, the production desk) and a LINKED
    worktree created from it (`.git` is a file naming the primary's gitdir — a developer's
    worktree).
    """
    primary = _checkout_with_the_wired_guards(tmp_path / "primary")
    _git(primary, "init", "-q", "-b", "main")
    _git(primary, "add", "tools")
    _git(primary, "commit", "-qm", "guards")
    linked = tmp_path / "linked"
    _git(primary, "worktree", "add", "-q", str(linked), "-b", "dev")
    assert (primary / ".git").is_dir() and (linked / ".git").is_file()
    return primary, linked


def _wired_commands() -> dict[str, list[str]]:
    """{event: [command, ...]} from BOTH live host wirings — the population the seam registers."""
    out: dict[str, list[str]] = {}
    claude = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
    for event, entries in claude["hooks"].items():
        for e in entries:
            out.setdefault(event, []).extend(h["command"] for h in e["hooks"])
    cursor = json.loads((ROOT / ".cursor" / "hooks.json").read_text(encoding="utf-8"))
    for event, entries in cursor["hooks"].items():
        out.setdefault(event, []).extend(e["command"] for e in entries)
    return out


# ============================================================ executor contract


def test_argv_roster_maps_hook_spellings_to_modules():
    """Each spelling of a guard on the hook's command line names its module."""
    assert argv_members(
        ["tools/process_lock_guard.py", "tools\\operator_law_guard.py", "x.py"]
    ) == ("tools.process_lock_guard", "tools.operator_law_guard", "tools.x")
    assert argv_members([]) == ()


def test_no_guard_named_is_refused_not_passed():
    """A chain with no guard judges nothing, so it refuses."""
    r = _chain(bash("git status", cwd=ROOT), roster=())
    assert r.returncode == 2 and "no guard named" in r.stderr, r.stderr


def test_both_hosts_wire_the_one_executor_with_the_same_rosters():
    """The guards run before a tool on both hosts, through the one executor, with one roster.

    The Stop hook and the operator's rules on every message (tests/test_wiring_rules_v1.py) are
    the other things wired.
    """
    wired = _wired_commands()
    guards = wired["PreToolUse"] + wired["preToolUse"]
    commands = [c for cmds in wired.values() for c in cmds]
    assert guards and all("tools/hook_chain.py" in c for c in guards), guards
    for retired in ("stop_chain.py", "pretooluse_chain.py", "honesty_guard", "proof_only_guard"):
        assert not any(retired in c for c in commands), retired
        assert not (ROOT / "tools" / retired.split(".")[0]).with_suffix(
            ".py"
        ).exists() or retired.endswith("guard"), retired

    def roster(c: str) -> set[str]:
        return {t for t in c.split() if t.startswith("tools/") and "chain" not in t}

    assert set(wired) == {"PreToolUse", "preToolUse", "Stop", "UserPromptSubmit"}, wired
    assert all(roster(c) == set(WIRED_ROSTER) for c in guards), wired
    # the Stop hook holds a turn while an order is unanswered or production is down
    assert wired["Stop"] == [".venv/Scripts/python.exe tools/keep_going.py"], wired


#: the tool that types a command line into the operator's own PowerShell, outside any sandbox
TERMINAL = "mcp__terminal__run_in_terminal"


def test_a_command_typed_into_the_terminal_meets_every_guard_a_shell_command_does():
    """Every tool that runs a command line is wired with the shell guards (repo-review H1).

    The terminal tool's line runs in the operator's PowerShell, so each guard reads it as
    PowerShell: what a guard refuses in the shell tools, it refuses there.
    """
    settings = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
    shell = next(m["matcher"] for m in settings["hooks"]["PreToolUse"] if "Bash" in m["matcher"])
    assert TERMINAL in BASH_TOOLS
    assert all(re.fullmatch(shell, t) for t in BASH_TOOLS - {"Shell"}), (shell, BASH_TOOLS)
    for command in ("git reset --hard", "git add -A", "Set-Location C:/x"):
        tool_input = {"command": command, "cwd": str(ROOT)}
        r = _chain(
            {"tool_name": TERMINAL, "tool_input": tool_input, "cwd": str(ROOT)}, WIRED_ROSTER
        )
        assert r.returncode == 2, (command, r.stderr)
    tool_input = {"command": "git status", "cwd": str(ROOT)}
    ok = _chain({"tool_name": TERMINAL, "tool_input": tool_input, "cwd": str(ROOT)}, WIRED_ROSTER)
    assert ok.returncode == 0, ok.stderr


def test_every_wired_executable_refuses_an_unreadable_payload():
    """'Cannot judge' and 'judged clean' must not share an exit code.

    Measured for every executable the wiring names, not a hand list.
    """
    members = {
        t
        for cmds in _wired_commands().values()
        for c in cmds
        for t in c.split()
        if t.startswith("tools/")
    }
    assert members >= {
        "tools/hook_chain.py",
        "tools/operator_law_guard.py",
        "tools/process_lock_guard.py",
    }
    for rel in sorted(members):
        r = subprocess.run(
            [sys.executable, "-m", rel.removesuffix(".py").replace("/", ".")],
            cwd=str(ROOT),
            input="{not json",
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_ENV,
            timeout=120,
        )
        # Claude Code blocks on exit 2 alone: any other failure lets the tool run (repo-review H7)
        assert r.returncode == 2, (
            f"{rel} exits {r.returncode} on an unreadable payload: only 2 blocks"
        )
        assert "ModuleNotFoundError" not in r.stderr, f"{rel} never read the payload: {r.stderr}"


def test_the_deploy_and_housekeeping_skills_own_commands_pass_every_guard(tmp_path):
    """The `deploy` and `housekeeping` skills' commands pass, from a session in this checkout.

    A guard that refused one would stop the deploy or the cleanup the skills prescribe. The
    junction unlink is a `cmd /c` line, whose backslashes are a path's, never escapes, and it runs
    on a real link into the production checkout, as a worktree's `.venv` is: INDUCED, refused on
    main, where the rail followed the link. The worktree's removal is refused until that link is
    gone, the skill's order.
    """
    sibling = tmp_path / "skillprobe"
    venv = sibling / ".venv"
    sibling.mkdir()
    production = plg._primary_worktree_root(ROOT) or ROOT
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(venv), str(production / "tools")])
    else:
        venv.symlink_to(production / "tools", target_is_directory=True)
    try:
        for tool, command in (
            ("Bash", f'git -C "{ROOT}" pull -q --ff-only'),
            ("Bash", f'git -C "{ROOT}" fetch -q origin'),
            ("PowerShell", r".venv\Scripts\python.exe launch.py stop"),
            ("PowerShell", f'explorer.exe "{ROOT / "start_ed_console.cmd"}"'),
            ("Bash", f'git -C "{ROOT}" worktree add -b claude/skill-probe "{sibling}" origin/main'),
            ("PowerShell", f"cmd /c rmdir {venv}"),
        ):
            r = _chain(bash(command, cwd=ROOT, tool=tool), WIRED_ROSTER)
            assert r.returncode == 0, (command, r.stderr)
        remove = bash(f'git -C "{ROOT}" worktree remove "{sibling}"', cwd=ROOT)
        refused = _chain(remove, WIRED_ROSTER)
        assert refused.returncode == 2 and str(venv) in refused.stderr, refused.stderr
    finally:  # the link alone, never what it points to: the skill's unlink, before the removal
        if os.name == "nt":
            os.rmdir(venv)
        else:
            venv.unlink()
    r = _chain(remove, WIRED_ROSTER)
    assert r.returncode == 0, r.stderr
    primary, linked = _primary_and_linked(tmp_path)
    merged = _chain(bash(f'git -C "{linked}" branch -D claude/merged', cwd=linked), root=primary)
    assert merged.returncode == 0, merged.stderr


def test_a_monitor_watching_a_socket_runs_no_command_and_passes_every_guard():
    """INDUCED: repo-review H5: a Monitor `ws` payload carries no `command`, and the guards raised.

    A guard that raises is a block, so safe work was refused. A socket watched runs nothing.
    """
    tool_input = {"ws": {"url": "wss://example.invalid/stream"}, "description": "d"}
    r = _chain({"tool_name": "Monitor", "tool_input": tool_input, "cwd": str(ROOT)}, WIRED_ROSTER)
    assert r.returncode == 0, r.stderr
    shell = _chain({"tool_name": "Bash", "tool_input": {}, "cwd": str(ROOT)}, WIRED_ROSTER)
    assert shell.returncode == 2, "a shell tool with no command is still refused"


class _Member(types.ModuleType):
    """A member of the chain as import finds it: a module whose main() is its guard."""

    main: Callable[[], object]


def test_a_member_that_returns_no_exit_code_or_exits_blocks():
    """A member's main() returns its exit code: one that returns none, or exits, is broken.

    INDUCED: two members of the test's own, where import finds them (sys.modules).
    """
    silent, exiting = _Member("zz_returns_none"), _Member("zz_exits_0")
    silent.main = lambda: None
    exiting.main = lambda: sys.exit(0)
    members = {m.__name__: m for m in (silent, exiting)}
    sys.modules.update(members)
    try:
        for name in members:
            assert run_chain(json.dumps({"tool_name": "Bash"}), (name,)) == 2, name
    finally:
        for name in members:
            del sys.modules[name]


def test_a_crashing_or_missing_member_blocks_and_the_chain_keeps_running():
    """A guard that is missing or crashes blocks, and the other guards still judge."""
    assert run_chain(json.dumps({"tool_name": "Bash"}), ("tools.zz_no_such_guard_zz",)) == 2
    r = _chain(
        bash("git reset --hard", cwd=ROOT),
        roster=("tools/process_lock_guard.py", "tools/zz_absent.py"),
    )
    assert (
        r.returncode == 2 and "RESET_GUARD" in r.stderr and "tools.zz_absent crashed" in r.stderr
    ), r.stderr


def test_a_member_block_reaches_the_host_with_the_members_stderr_and_the_judge_banner():
    """A guard's refusal reaches Claude Code with its own words and the checkout that judged."""
    standalone = subprocess.run(
        [sys.executable, "-m", "tools.process_lock_guard"],
        cwd=str(ROOT),
        input=json.dumps(bash("git reset --hard", cwd=ROOT)),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_ENV,
        timeout=120,
    )
    chain = _chain(bash("git reset --hard"))
    assert standalone.returncode == chain.returncode == 2
    assert "RESET_GUARD" in standalone.stderr and "RESET_GUARD" in chain.stderr
    assert "JUDGED BY:" in chain.stderr and str(ROOT.resolve()) in chain.stderr.replace(
        "\\\\", "\\"
    ), chain.stderr


# ============================================================ the invariant's adversarial proofs


def test_1_a_blocked_mutation_has_zero_effect_on_the_next_event(tmp_path):
    """Attempt a blocked destructive command, then an ordinary edit and an ordinary read.

    Both are judged on their own payload; nothing the block did is visible to them.
    """
    blocked = _chain(bash("git reset --hard HEAD~1", cwd=ROOT))
    assert blocked.returncode == 2 and "RESET_GUARD" in blocked.stderr
    after_edit = _chain(edit(tmp_path / "scratch.py"))
    after_read = _chain(bash(f'cat "{ROOT / "AGENTS.md"}"', cwd=ROOT))
    assert after_edit.returncode == 0 and after_edit.stderr == "", after_edit.stderr
    assert after_read.returncode == 0 and after_read.stderr == "", after_read.stderr


def test_2_a_nonexistent_worktree_in_a_blocked_command_has_zero_future_effect(tmp_path):
    """The exact poisoning shape: a refused command naming a worktree that does not exist.

    The next events must not mention it, demand it, or refuse anything because of it.
    """
    ghost = tmp_path / "EdWebConsole-does-not-exist"
    blocked = _chain(bash(f'git -C "{ghost}" reset --hard && git branch -D main', cwd=ROOT))
    assert blocked.returncode == 2, blocked.stderr
    for later in (edit(tmp_path / "later.py"), bash("git status", cwd=ROOT)):
        r = _chain(later)
        assert r.returncode == 0, (later, r.stderr)
        assert (
            ghost.name not in r.stderr
            and "cannot determine" not in r.stderr
            and "REFUSED" not in r.stderr
        )


def test_3_read_only_actions_establish_nothing_and_pass():
    """Reads of the production checkout pass every guard."""
    for command in (
        f'cat "{ROOT / "server.py"}"',
        f'git -C "{ROOT}" status --porcelain',
        f'ls -la "{ROOT}"',
        "git log --oneline -3",
        'python -c "print(1)"',
    ):
        r = _chain(bash(command, cwd=ROOT))
        assert r.returncode == 0 and r.stderr == "", (command, r.stderr)


def test_4b_a_shell_payload_without_its_command_is_refused_never_read_as_empty():
    """Claude Code always sends a shell tool's `command`.

    Each guard reads it as sent, so one missing raises and the chain refuses (2); before, `or ""`
    judged it an empty command and let it through (fails open).
    """
    for tool in ("Bash", "PowerShell"):
        for tool_input in ({}, {"description": "no command"}):
            r = _chain(
                {"tool_name": tool, "tool_input": tool_input, "cwd": str(ROOT)}, WIRED_ROSTER
            )
            assert r.returncode == 2 and "crashed" in r.stderr, (tool, tool_input, r.stderr)


def test_4c_an_event_without_its_input_or_folder_is_refused_never_read_as_empty(tmp_path):
    """Claude Code sends a tool event's `tool_input` and the session's `cwd` with every event.

    process_lock_guard reads both as sent, so one missing raises and the chain refuses (2);
    before, `or {}` and `or ""` judged an edit with no target, or a session with no folder, and
    let it through.
    """
    whole = {"tool_name": "Edit", "tool_input": {"file_path": str(tmp_path / "x.py")}}
    for missing in ("tool_input", "cwd"):
        payload = {k: v for k, v in {**whole, "cwd": str(ROOT)}.items() if k != missing}
        r = _chain(json.dumps(payload))
        assert r.returncode == 2 and "crashed" in r.stderr, (missing, r.stderr)


def test_4d_a_suite_in_a_session_is_refused_by_the_chain_where_the_hooks_run(tmp_path):
    """The chain from a checkout holding only the guards' modules, as the hooks run them.

    A browser suite is refused while the program's /api/health serves RTH, or answers an error
    page (a program failing or starting has not said the market is Closed), and runs when it
    serves Closed. An ordinary command passes whatever the program answers, and the chain never
    reports a crash; the guard imports nothing the chain's checkout does not hold. INDUCED: the
    program is a stand-in on ED_CONSOLE_PORT.
    """
    root = _checkout_with_the_wired_guards(tmp_path / "guards")
    refusal = "does not say the market is Closed"
    for session, status, refused, says in (
        (time_et.RTH, 200, True, time_et.RTH),
        (time_et.CLOSED, 200, False, ""),
        (time_et.RTH, 500, True, "500"),
    ):
        with serving_health(session, status) as port:
            suite, ordinary = (
                _chain(
                    bash(command, cwd=root),
                    root=root,
                    env={**_ENV, "ED_CONSOLE_PORT": str(port)},
                )
                for command in ("npx playwright test", "git status")
            )
        said = suite.returncode == 2 and refusal in suite.stderr and says in suite.stderr
        assert said == refused, (session, status, suite.returncode, suite.stderr)
        assert suite.returncode == (2 if refused else 0), (session, status, suite.stderr)
        assert ordinary.returncode == 0, (session, status, ordinary.stderr)
        assert "crashed" not in suite.stderr + ordinary.stderr, (session, status)


def test_4_a_malformed_payload_fails_safely_and_poisons_nothing(tmp_path):
    """A payload the chain cannot read is refused, and the next good one passes."""
    for junk in ("{not json", "", "[1,2]", "null"):
        r = _chain(junk)
        assert r.returncode == 2 and "cannot be judged" in r.stderr, (junk, r.stderr)
    ok = _chain(edit(tmp_path / "fine.py"))
    assert ok.returncode == 0 and ok.stderr == "", ok.stderr


#: app code, tests, governance, docs and reports: every kind of file the rail judges alike
_EVERY_KIND_OF_FILE = (
    "server.py",
    "tools/operator_law_guard.py",
    "static/index.html",
    "tests/test_x.py",
    "governance/row.md",
    "docs/note.md",
    "reports/out.json",
)
#: the shell writes the production-checkout rail places, each with its tool
_SHELL_WRITES = (
    ("Bash", 'echo x > "{}"'),
    ("Bash", 'echo x >> "{}"'),
    ("Bash", 'cp notes.md "{}"'),
    ("Bash", 'echo x | tee "{}"'),
    ("PowerShell", 'Set-Content -Path "{}" -Value x'),
)


def test_5_every_file_is_free_in_a_worktree_and_refused_in_the_production_checkout(tmp_path):
    """The live-checkout rail reads git TOPOLOGY, never a path name.

    Every file is free in a linked worktree, refused in a primary checkout, refused from a linked
    worktree INTO the primary, tests, governance, docs and reports as much as app code (everything
    is repo wide, operator 2026-11-04); a file outside every checkout passes; and a checkout whose
    `.git` file is unreadable garbage is judged as a primary — it fails CLOSED.
    """
    primary, linked = _primary_and_linked(tmp_path)
    r = _chain(edit(tmp_path / "anything.py"))
    assert r.returncode == 0, r.stderr
    for rel in _EVERY_KIND_OF_FILE:
        free = _chain(edit(linked / rel), root=linked)
        assert free.returncode == 0, (rel, free.stderr)
        prod = _chain(edit(primary / rel), root=primary)
        assert prod.returncode == 2 and "PROD_CHECKOUT_EDIT" in prod.stderr, (rel, prod.stderr)
        cross = _chain(edit(primary / rel), root=linked)
        assert cross.returncode == 2 and "PROD_CHECKOUT_EDIT" in cross.stderr, (rel, cross.stderr)
    garbage = _checkout_with_the_wired_guards(tmp_path / "garbage")
    (garbage / ".git").write_text("this is not a gitdir pointer\n", encoding="utf-8")
    r = _chain(edit(garbage / "server.py"), root=garbage)
    assert r.returncode == 2 and "PROD_CHECKOUT_EDIT" in r.stderr, r.stderr
    assert _chain(edit(garbage / "tests" / "t.py"), root=garbage).returncode == 2


def test_5b_a_worktree_nested_inside_the_primary_edits_its_own_files_and_never_the_primarys(
    tmp_path,
):
    """Claude's worktrees live at `<primary>/.claude/worktrees/<name>`, under the primary's root.

    Their own files are theirs, the primary's app code stays refused from them.
    """
    primary, _ = _primary_and_linked(tmp_path)
    nested = primary / ".claude" / "worktrees" / "nested"
    _git(primary, "worktree", "add", "-q", str(nested), "-b", "nested")
    assert (nested / ".git").is_file()
    for rel in ("server.py", "tools/operator_law_guard.py", "static/index.html", "tests/test_x.py"):
        own = _chain(edit(nested / rel), root=nested)
        assert own.returncode == 0 and own.stderr == "", (rel, own.stderr)
    sibling = primary / ".claude" / "worktrees" / "sibling"
    _git(primary, "worktree", "add", "-q", str(sibling), "-b", "sibling")
    for target in (
        primary / "server.py",
        primary / "tools" / "operator_law_guard.py",
        primary / "static" / "index.html",
        sibling / "server.py",
    ):
        cross = _chain(edit(target), root=nested)
        assert cross.returncode == 2 and "PROD_CHECKOUT_EDIT" in cross.stderr, (
            target,
            cross.stderr,
        )
    own = _chain(bash("echo x > notes.md", cwd=nested), root=nested)
    assert own.returncode == 0 and own.stderr == "", own.stderr
    cross = _chain(bash(f'echo x > "{primary / "notes.md"}"', cwd=nested), root=nested)
    assert cross.returncode == 2 and "PROD_CHECKOUT_EDIT" in cross.stderr, cross.stderr


def test_5c_a_session_judged_by_the_primarys_hooks_edits_its_own_nested_worktree_only(tmp_path):
    """The app starts a session at the primary and works it in `<primary>/.claude/worktrees/<name>`.

    Its hooks are the primary's, and the payload's `cwd` names its worktree: that worktree's files
    are its own. Every file and shell write the rail refuses in the primary today stays refused
    from there (test_5's table), as do a sibling worktree's files, a folder under
    `.claude/worktrees` that git never registered, and every file when `cwd` is the primary or
    missing. Before the fix, every file under the primary was refused, the session's own worktree
    included.
    """
    primary, _ = _primary_and_linked(tmp_path)
    nested = primary / ".claude" / "worktrees" / "nested"
    sibling = primary / ".claude" / "worktrees" / "sibling"
    _git(primary, "worktree", "add", "-q", str(nested), "-b", "nested")
    _git(primary, "worktree", "add", "-q", str(sibling), "-b", "sibling")
    for rel in _EVERY_KIND_OF_FILE:
        own = _chain(edit(nested / rel, cwd=nested), root=primary)
        assert own.returncode == 0 and own.stderr == "", (rel, own.stderr)
        for payload in (
            edit(primary / rel, cwd=nested),
            edit(sibling / rel, cwd=nested),
            edit(nested / rel, cwd=primary),
            edit(nested / rel),
        ):
            r = _chain(payload, root=primary)
            assert r.returncode == 2 and "PROD_CHECKOUT_EDIT" in r.stderr, (payload, r.stderr)
    for tool, form in _SHELL_WRITES:
        own = _chain(bash(form.format(nested / "notes.md"), cwd=nested, tool=tool), root=primary)
        assert own.returncode == 0 and own.stderr == "", (form, own.stderr)
        cross = _chain(bash(form.format(primary / "notes.md"), cwd=nested, tool=tool), root=primary)
        assert cross.returncode == 2 and "PROD_CHECKOUT_EDIT" in cross.stderr, (form, cross.stderr)
    forged = primary / ".claude" / "worktrees" / "forged"
    forged.mkdir()
    (forged / ".git").write_text(
        f"gitdir: {primary / '.git' / 'worktrees' / 'nested'}\n", encoding="utf-8"
    )
    r = _chain(edit(forged / "server.py", cwd=forged), root=primary)
    assert r.returncode == 2 and "PROD_CHECKOUT_EDIT" in r.stderr, "git never registered it"


def test_6_a_dev_worktree_commits_freely_production_refuses_moves_and_masked_forms_block(
    tmp_path,
):
    """A dev worktree commits and branches; production refuses each move off main.

    From the production checkout or by `git -C` into it; a fast-forward to origin/main passes. A
    piped commit, `--no-verify` and `git add -A` are refused in the worktree too.
    """
    primary, linked = _primary_and_linked(tmp_path)
    for command in (
        'git commit -m "x"',
        'git add tools/x.py && git commit -m "y"',
        f'git -C "{linked}" commit -m "z"',
        "git checkout -b feature",
    ):
        r = _chain(bash(command, cwd=linked), root=linked)
        assert r.returncode == 0, (command, r.stderr)
    for command in (
        'git commit -m "x"',
        "git checkout -b feature",
        "git switch -c feature",
        "git merge feature",
        "git rebase origin/main",
    ):
        here = _chain(bash(command, cwd=primary), root=primary)
        assert here.returncode == 2 and "PROD_CHECKOUT_LOCK" in here.stderr, (command, here.stderr)
        there = _chain(bash(f'git -C "{primary}" {command[4:]}', cwd=linked), root=linked)
        assert there.returncode == 2 and "PROD_CHECKOUT_LOCK" in there.stderr, (
            command,
            there.stderr,
        )
    for command in (
        "git status",
        "git fetch",
        "git merge --ff-only origin/main",
        "git checkout main",
    ):
        r = _chain(bash(command, cwd=primary), root=primary)
        assert r.returncode == 0, (command, r.stderr)
    for command in (
        'git commit -m "x" | tail -3',
        "git commit --no-verify -m x",
        "git add -A && git commit -m x",
    ):
        r = _chain(bash(command, cwd=linked), root=linked)
        assert r.returncode == 2, (command, r.stderr)


def test_6b_a_linked_worktree_cannot_write_main_the_branch_production_runs(tmp_path):
    """Every checkout shares refs/heads/main.

    So the production checkout's lock cannot protect it by judging only commands run there. The
    commands are judged, never run.
    """
    primary, linked = _primary_and_linked(tmp_path)
    for command in (
        "git update-ref refs/heads/main HEAD",
        "git update-ref -d refs/heads/main",
        "git branch -f main HEAD",
        "git branch --force main HEAD",
        "git branch -D main",
        "git branch -d main",
        "git branch -m main old",
        "git branch -M dev main",
        "git branch -c dev main",
        "git fetch origin +dev:main",
        "git fetch . dev:refs/heads/main",
        "git push . HEAD:main",
        "git push . HEAD:heads/main",
        "git fetch . dev:heads/main",
        f'git -C "{primary}" update-ref refs/heads/main HEAD',
    ):
        r = _chain(bash(command, cwd=linked), root=linked)
        assert r.returncode == 2 and "MAIN_REF_LOCK" in r.stderr, (command, r.stderr)


def test_6c_a_linked_worktree_still_deletes_and_moves_its_own_branches(tmp_path):
    """A linked worktree deletes, moves, fetches and pushes its own branches; main is listed."""
    primary, linked = _primary_and_linked(tmp_path)
    for command in (
        "git branch -d feature",
        "git branch -D feature",
        "git branch -f feature HEAD",
        "git branch -m feature other",
        "git update-ref refs/heads/feature HEAD",
        "git fetch origin main:feature",
        "git fetch origin main",
        "git push origin dev",
        "git branch --list main",
    ):
        r = _chain(bash(command, cwd=linked), root=linked)
        assert r.returncode == 0, (command, r.stderr)


def test_7_the_session_checkout_judges_and_says_so_no_other_tree_is_ever_chosen(tmp_path):
    """There is no delegation path.

    A copy of the chain in another checkout judges its own session and names itself; this
    checkout's run never names another tree.
    """
    other = _checkout_with_the_wired_guards(tmp_path / "other-checkout")
    _git(other, "init", "-q", "-b", "main")
    here = _chain(bash("git reset --hard"))
    there = _chain(bash("git reset --hard"), root=other)
    assert (
        str(ROOT.resolve()) in here.stderr.replace("\\\\", "\\")
        and str(other.resolve()) not in here.stderr
    )
    assert (
        str(other.resolve()) in there.stderr.replace("\\\\", "\\")
        and str(ROOT.resolve()) not in there.stderr
    )
