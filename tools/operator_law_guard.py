"""OPERATOR LAW GUARD — host-wide bans on the action a shell command does, never a word it mentions.

PreToolUse for the shell-command tools (`hook_chain.BASH_TOOLS`); exit 2 blocks. Each is judged on
the statements the command runs, as tools/shell_parse.read reads them; text in quotes and a heredoc
nothing runs are data.

  * THE DATA TREE. `.gitignore` excludes data/, so the database there has no history and no undo.
    A command that deletes, moves, overwrites or unprotects a path under it is refused, judged on
    what the command runs; a restore into it stays legal.
  * BLIND STAGING. `git add -A` / `-u` / `.` / `*` sweeps another agent's in-flight files into a
    commit; stage explicit paths.
  * LOCK DISABLE. `--no-verify`, `-n`, `core.hooksPath`, `SKIP=<hook>` and `pre-commit uninstall`
    bypass the pre-commit checks; refusing the bypass in session blocks nothing legitimate.
  * THE LOCKS' SETTINGS. `gh` is allowed by a list: pull requests, runs and reads. `gh api` takes
    read options only, and every word must be written out; ENF-13 lists what this does not reach.
  * A PULL REQUEST'S DESCRIPTION. `gh pr create` is refused when its description misses a section
    `locks` refuses it without (body_faults: its group, its bedrock with a `path:line`, its
    failure modes, its proof, its counts as N -> M).
  * A FOLDER CLEARED. `git worktree remove`, a recursive delete (`rm -r`, `Remove-Item -Recurse`,
    `rd /s`, `shutil.rmtree` in `python -c`) and `python -m venv` over a folder are refused while
    a link in the folder leads outside it, or the folder is itself one (git follows a junction and
    empties what it points to), and while a process runs from the folder or through a link to it
    (Windows refuses to delete a running program, so the clear stops halfway). Each is named. A
    clear started inside a script file is not seen.
  * PYTHON FROM STDIN. On Windows an empty heredoc or </dev/null looks like a console to
    `python -`, and Python 3.13's REPL retries forever on the invalid handle. A python that reads
    its program from stdin (`-`, or no script, -c or -m) is refused wherever it runs; a script file
    or `python -c` does the same job.
  * SED EDITS. AGENTS.md: never edit source through a script. A sed that writes a file, in place
    (`-i`, `-i.bak`, `-ni`, `--in-place`) or by redirecting its output to a file (/dev/null, NUL
    and $null are not files), is refused with what to use instead: the Edit and Write tools. A sed
    that only prints is allowed. A sed script's own `w` command is not detected.
  * A CHANGE OF FOLDER. The hooks are found relative to the session's folder, so a `cd` that moves
    it breaks every guard for the rest of the session. `cd`, `chdir`, `pushd`, `popd` and
    PowerShell's `Set-Location`, `Push-Location`, `Pop-Location` and `sl` are refused in every
    shell; a command names its folder instead (`git -C`, an absolute path, or `cwd=` in python).
  * UNSEEN COMMANDS (the guards fail closed). What the reader cannot see into is refused, with a
    message to write it plainly: a program built at run time (a `$` or substitution in a bash
    program word, PowerShell `& $x` / `. $x` / `& (...)`, a script block made from text), text piped
    into a shell, cmd or node, a PowerShell -EncodedCommand, and Invoke-Expression.
  * A TEST SUITE IN A MARKET SESSION. A parallel or whole test run starves the program on this
    machine. While the running program says a session is not closed (`market_session` on its
    /api/health: Schwab's /markets answer), pytest with workers (-n, --numprocesses, --dist) or
    with no test file named, Playwright's runner and npm's test runs (and the scripts they run)
    are refused; one test file at a time passes. With no program answering, or Closed, they pass.
    A run started inside a script file is not seen.
  * CPU-HEAVY WORK IN MARKET HOURS. While the running program holds market hours
    (keep_going.in_market_hours: `market_hours` true, or it cannot say), `git push` (its hooks run
    pyright over every file) and pyright itself (`pyright`, `python -m pyright`, through `uv run`
    or `npx` too, and tools/check_locks.py) are refused, but for a push or run that names a live
    fault (`# live fault: <what is broken>`). A run started inside a script file is not seen.
"""

from __future__ import annotations

import ast
import json
import os
import re
import sys
from collections.abc import Callable
from pathlib import Path

import psutil

from tools.hook_chain import (  # the ONE shell-tool rosters
    BASH_TOOLS,
    POWERSHELL_TOOLS,
    runs_no_command,
)
from tools.keep_going import (  # the program's /api/health, as the hooks read it
    LIVE_FAULT,
    in_market_hours,
    program_health,
)
from tools.shell_parse import (  # the ONE shell reader
    PYTHON,
    Statement,
    _join_dir,
    _msys_to_windows,
    git_parts,
    git_subcommand,
    program_name,
    pwsh_option,
    python_calls,
    python_code,
    read,
    reads_stdin,
    unseen,
)

REPO = Path(__file__).resolve().parent.parent

#: The gitignored tree with no history. A path SEGMENT: `AppData/`, `mydata/`, `_data/`
#: do not match; `data/x`, `./data/x`, `C:/repo/data/x` do.
_PROTECTED_TREE = re.compile(r"(?:^|[\\/\"'=(,\s])data[\\/]", re.I)
#: The tree itself as a shell argument: `data`, `./data`, `C:/repo/data`.
_TREE_ROOT = re.compile(r"(?:^|[\\/])data[\\/]?$", re.I)
#: Shell commands that delete, move or rename their arguments.
_SHELL_REMOVERS = frozenset(
    {
        "rm",
        "del",
        "erase",
        "rmdir",
        "rd",
        "remove-item",
        "ri",
        "unlink",
        "mv",
        "move",
        "move-item",
        "mi",
        "ren",
        "rename",
        "rename-item",
        "truncate",
    }
)
#: icacls flags that remove or override a file's protection (adding a deny is protection).
_ACL_LOOSENERS = ("/remove", "/reset", "/grant", "/setowner", "/inheritance")
#: the longest mode open() writes a file in: its letter, `+` and `b` ("w+b")
_WRITE_MODE_LONGEST = 3
#: Python calls that delete, move, rename or overwrite a path.
_PY_REMOVERS = frozenset(
    {
        "remove",
        "unlink",
        "rmtree",
        "rmdir",
        "removedirs",
        "rename",
        "replace",
        "move",
        "truncate",
        "write_text",
        "write_bytes",
    }
)


def _protected(arg: str) -> bool:
    return bool(_PROTECTED_TREE.search(" " + arg.strip("\"'")))


def _python_violation(code: str) -> bool:
    """Return whether the code holds a call that deletes, moves or overwrites a protected path.

    The path is one inside a protected tree. Code that does not parse cannot run, so it removes
    nothing.
    """
    for n in python_calls(code):
        f = n.func
        name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else None
        strings = [
            c.value for c in ast.walk(n) if isinstance(c, ast.Constant) and isinstance(c.value, str)
        ]
        if name in _PY_REMOVERS and any(_protected(s) for s in strings):
            return True
        if (
            name == "open"
            and strings
            and _protected(strings[0])
            and any(s[:1] in ("w", "a") and len(s) <= _WRITE_MODE_LONGEST for s in strings[1:])
        ):
            return True
    return False


def _destroys_protected(st: Statement) -> bool:
    """Return whether the statement deletes, moves, overwrites or unprotects a file under data/.

    A python's `-c` code and the stdin text it reads are parsed as Python. A copy INTO a protected
    tree is a restore and stays legal.
    """
    name, args = st.program, list(st.words[1:])
    paths = [a for a in args if not a.startswith("-")]
    if name in _SHELL_REMOVERS and any(_protected(a) or _TREE_ROOT.search(a) for a in paths):
        return True
    if (
        name == "find"
        and ("-delete" in args or "-exec" in args or "-execdir" in args)
        and any(
            _protected(a) or _TREE_ROOT.search(a)
            for a in args[: next((i for i, a in enumerate(args) if a.startswith("-")), len(args))]
        )
    ):
        return True
    if (
        name == "icacls"
        and any(_protected(a) for a in args)
        and any(a.lower().startswith(_ACL_LOOSENERS) for a in args)
    ):
        return True
    if any(_protected(t) for t in st.writes):
        return True
    if PYTHON.fullmatch(name):
        return any(_python_violation(c) for c in python_code(st))
    return False


#: Blind staging: `-A`, `--all`, `-u`, `--update`, `*`, `.`, `./` and `:/` (the root, as git's
#: pathspec magic writes it) are the same action in other flags, wherever they stand.
_BLIND = frozenset({"-A", "--all", "-u", "--update", "*", ".", "./", ".\\", ":/", ":/*"})
#: commit's short options that take a value: in a combined word, the rest of it is that value
_COMMIT_VALUE_FLAGS = "mFCcSt"
#: the hooks folder, where the pre-commit checks live
_HOOKS = re.compile(r"\.git[\\/]+hooks(?:[\\/]|$)", re.I)
#: the shortest prefix git takes for --no-verify: `--no-ver` is also --no-verbose's
_NO_VERIFY_SHORTEST = "--no-veri"


def _short_flag(word: str, flag: str, takes_value: str = "") -> bool:
    """Whether a short-option word (`-n`, `-nm`, `-an`) holds `flag`.

    The flag must stand before any option whose value is the rest of the word (`-mnope` is a
    message).
    """
    if not word.startswith("-") or word.startswith("--"):
        return False
    for ch in word[1:]:
        if ch == flag:
            return True
        if ch in takes_value:
            return False
    return False


def _blind_stage(st: Statement) -> bool:
    """Whether the statement stages every change at once, in any of git's spellings."""
    sub, args = git_subcommand(st.words)
    if sub == "add":
        return any(a in _BLIND or _short_flag(a, "A") or _short_flag(a, "u") for a in args)
    if sub == "commit":
        return "--all" in args or any(_short_flag(a, "a", _COMMIT_VALUE_FLAGS) for a in args)
    return False


def _disables_a_lock(st: Statement) -> bool:
    """Return whether the statement takes a lock-disable route.

    The routes are git's own (`--no-verify` and the prefixes git takes for it, `-n` on commit,
    alone or combined, `core.hooksPath`), the hooks folder removed or overwritten, and
    pre-commit's own (`SKIP=<hook-id>`, `$env:SKIP=`, `pre-commit uninstall`, by any path or as
    `python -m pre_commit`).
    """
    git_globals, sub, args = git_parts(st.words)
    skip = next(
        (e.split("=", 1)[1] for e in st.env if re.match(r"(?:\$env:)?skip=", e, re.I)), None
    )
    if skip == "" and st.words:  # `$env:SKIP = 'x'`
        skip = st.words[0]
    words = list(st.words[1:])
    return (
        any(w.startswith(_NO_VERIFY_SHORTEST) and "--no-verify".startswith(w) for w in st.words)
        or any(
            "hookspath" in w.lower()
            for w in (*git_globals, *(args if sub == "config" else ()), *st.env)
        )
        or (sub == "commit" and any(_short_flag(a, "n", _COMMIT_VALUE_FLAGS) for a in args))
        or bool(skip and re.match(r"[\w,\-]", skip))
        or (st.program == "pre-commit" and words[:1] == ["uninstall"])
        or (bool(PYTHON.fullmatch(st.program)) and "pre_commit" in words and "uninstall" in words)
        or (st.program in _SHELL_REMOVERS and any(_HOOKS.search(a) for a in words))
        or any(_HOOKS.search(t) for t in st.writes)
    )


def _takes_an_unsafe_fix(st: Statement) -> bool:
    """Whether a ruff run asks for an unsafe fix.

    The flag, or an inline `--config` setting that turns unsafe fixes on or marks one safe
    (`unsafe-fixes`, `extend-safe-fixes`).
    """
    if not any(Path(w).name.lower().removesuffix(".exe") == "ruff" for w in st.words):
        return False
    return any(
        w == "--unsafe-fixes"
        or w.startswith("--unsafe-fixes=")
        or (w != "--no-unsafe-fixes" and ("unsafe-fixes" in w or "safe-fixes" in w))
        for w in st.words
    )


#: all of `gh` the agent may run, group by group; `gh api` only reads (_GH_API_READS)
_GH_ALLOWED = {
    "issue": {"list", "view"},
    "pr": {
        "checks",
        "close",
        "comment",
        "create",
        "diff",
        "edit",
        "list",
        "merge",
        "ready",
        "update-branch",
        "view",
    },
    "repo": {"view"},
    "run": {"download", "list", "rerun", "view"},
    "workflow": {"list", "view"},
}
_GH_API_READS = frozenset(
    {
        "--cache",
        "--include",
        "--jq",
        "--paginate",
        "--silent",
        "--slurp",
        "--template",
        "-i",
        "-q",
        "-t",
    }
)


#: a word written out: in single quotes, in double quotes with nothing to expand, or plain
_GH_LITERAL = re.compile(r"""'[^']*'|"[^"$`%^]*"|[^'"$`{}()@%^*?\[~]+""")


def _gh_refused(st: Statement) -> bool:
    """Return whether a `gh` is outside what the agent may run.

    The list says what is allowed, because a list of what is not allowed always misses a spelling.
    A word the shell would still expand, or input from a pipe, is refused: the guard must read
    every word to judge it. The locks stand on the sign-in, variables, environments, branch
    protection and pending approvals, and none of them is on the list.
    """
    if st.program != "gh":
        return False
    fed = (
        st.upstream is not None
        or st.heredoc is not None
        or any(op.startswith("<") for op, _target in st.redirects)
    )
    if fed or not all(_GH_LITERAL.fullmatch(word) for word in st.raw[1:]):
        return True
    if len(st.words) < 2:
        return False
    group, *args = st.words[1:]
    if any(a.startswith("--admin") for a in args):
        return True
    if group == "auth":
        return args != ["status"]
    if group == "api":
        flags = [a.split("=", 1)[0] for a in args if a.startswith("-")]
        return not _GH_API_READS.issuperset(flags)
    if group in ("--help", "--version", "help"):
        return bool(args)
    return not args or group not in _GH_ALLOWED or args[0] not in _GH_ALLOWED[group]


#: the sections every pull request's description fills: each heading, what its text must hold, and
#: what is said when it does not. A Bedrock names its cause as a file and line, `path:line`.
SECTIONS = (
    (
        "## Group",
        r"\S",
        "a pull request is opened for a group, never one small fix: '## Group' names what it "
        "finishes whole (a census category, an order of his), or his override quoted in his words",
    ),
    (
        "## Bedrock",
        r"[\w./\\-]+\.[A-Za-z]\w*:\d+",
        "'## Bedrock' states the cause to the file and line (path:line), why the fix is at that "
        "source and not above it, and each other way measured or ruled out, with its numbers",
    ),
    (
        "## Best practice",
        r"(?s)^(?=.*(?:https?://|SOURCES\.md))(?=.*\d)",
        "'## Best practice' names the practice the change follows, its source (a link or its "
        "docs/SOURCES.md id), and the measurement it rests on, with its numbers; never what is "
        "easiest to build (operator, message 606)",
    ),
    (
        "## Failure modes",
        r"\S",
        "'## Failure modes' lists each way it can fail in real use and the test that forces it",
    ),
    ("## Proof", r"\S", "'## Proof' shows each proof with its tier"),
    (
        "## Test changes",
        r"\S",
        "'## Test changes' names each test file and fixture whose expectation the change moves, "
        "each with the source that says the new one is right, or says none: a check is never "
        "satisfied by changing what it measures (AGENTS.md rule 22)",
    ),
    (
        "## Census before and after",
        r"[0-9][0-9,]* -> [0-9]",
        "'## Census before and after' gives each count that moved as N -> M",
    ),
)
#: an HTML comment, which may run over several lines (the template's guidance is one)
_COMMENT = re.compile(r"<!--.*?-->", re.S)


def body_faults(body: str) -> list[str]:
    """Return what each SECTIONS entry says that `body` misses, its comments taken out whole.

    A section runs from its heading to the next `## `. The one judgment of a description: this
    guard's `gh pr create`, and every pull request in `locks` (`.github/workflows/locks.yml`).
    """
    lines = _COMMENT.sub("", body.replace("\r", "")).split("\n")
    faults = []
    for heading, holds, says in SECTIONS:
        after = lines[lines.index(heading) + 1 :] if heading in lines else []
        end = next((i for i, ln in enumerate(after) if ln.startswith("## ")), len(after))
        if not re.search(holds, "\n".join(after[:end])):
            faults.append(says)
    return faults


def _pr_body(args: list[str]) -> str | None:
    """Return the description a `gh pr create` gives (its --body or --body-file); None when none."""
    for flag, value in zip(args, args[1:], strict=False):
        if flag in ("--body", "-b"):
            return value
        if flag in ("--body-file", "-F"):
            path = Path(_msys_to_windows(value))  # Git Bash's /c/ is the drive C:/
            return path.read_text(encoding="utf-8") if path.is_file() else None
    return None


def _pr_faults(st: Statement) -> list[str]:
    """Return what a `gh pr create`'s description misses (body_faults), each section with none."""
    if st.program != "gh" or tuple(st.words[1:3]) != ("pr", "create"):
        return []
    body = _pr_body(list(st.words[3:]))
    if body is None:
        return [says for _heading, _holds, says in SECTIONS]
    return body_faults(body)


#: an option that makes sed edit its files in place: -i, -i.bak, -ni, -Ei, --in-place[=SUF]
_SED_IN_PLACE = re.compile(r"^(?:-[A-Za-z]*i|--in-place(?:=|$))")
#: redirects of the statement's output (not 2> / &>, which carry no sed output)
_OUTPUT = frozenset({">", ">>", ">|", "1>", "1>>", "1>|"})
_NOT_A_FILE = frozenset({"/dev/null", "nul", "$null"})
#: every command that changes the shell's folder, in bash, cmd and PowerShell
_FOLDER_CHANGERS = frozenset(
    {
        "cd",
        "chdir",
        "pushd",
        "popd",
        "set-location",
        "push-location",
        "pop-location",
        "sl",
        "cd..",  # PowerShell's own functions: up a folder, and to the drive's root
        "cd\\",
    }
)


def _sed_writes(st: Statement) -> list[str]:
    """Return how a sed statement writes a file.

    Empty for any other statement or a sed that only prints.
    """
    if st.program != "sed":
        return []
    flag = next((a for a in st.words[1:] if _SED_IN_PLACE.match(a)), None)
    return ([f"in place, {flag}"] if flag else []) + [
        f"output redirected to {t}"
        for op, t in st.redirects
        if op in _OUTPUT and t.lower() not in _NOT_A_FILE
    ]


#: each statement-level ban and what it says, in the order they are reported
_BANS: tuple[tuple[Callable[[Statement], bool], str], ...] = (
    (
        _blind_stage,
        "ACTION BLOCKED: blind staging (git add -A/--all/.) sweeps another agent's "
        "in-flight files into a commit. Stage EXPLICIT paths — a commit asserts "
        "authorship of everything in it.",
    ),
    (
        _destroys_protected,
        "ACTION BLOCKED: this deletes, moves or truncates something under data/. That "
        "tree is gitignored -- there is NO history and NO undo. Test destructive "
        "behaviour against a COPY in a temp directory, never the real artefact. "
        "Restores INTO it stay legal; removal from it is operator-only.",
    ),
    (
        _disables_a_lock,
        "ACTION BLOCKED: this disables a mechanical lock. Only the operator may.",
    ),
    (
        _takes_an_unsafe_fix,
        "ACTION BLOCKED: ruff's unsafe fixes change what code does; none is taken, in any "
        'file (AGENTS.md "Fix what you find").',
    ),
    (
        _gh_refused,
        "ACTION BLOCKED: this `gh` is outside what the agent may run. Write every word out, "
        "or ask the operator.",
    ),
    (
        lambda st: bool(PYTHON.fullmatch(st.program)) and reads_stdin(st),
        "ACTION BLOCKED: this python reads its program from stdin (`python -`, a heredoc, "
        "a pipe or </dev/null). On Windows an empty heredoc or </dev/null looks like a "
        "console and Python 3.13's REPL retries forever. Put the code in a script file and "
        "run it, or use `python -c`.",
    ),
)


#: the session word for a market with no session now, as /api/health serves it (time_et.CLOSED,
#: whose import would slow every hook; tests/test_operator_law_guard_action_bans_v1.py holds them
#: equal)
CLOSED = "Closed"
#: pytest's options that start workers (pytest-xdist)
_PYTEST_WORKERS = ("-n", "--numprocesses", "--dist")
#: the scripts npm's test runs start: the browser suite and the whole pytest suite
_SUITE_SCRIPTS = ("run-playwright-e2e.mjs", "run-pytest-full.mjs")
#: npm's names for its test run (`npm help test`)
_NPM_TEST = ("test", "t", "tst")


def _started(st: Statement) -> tuple[str, list[str]]:
    """Return the program the statement starts and its arguments, through `uv run`, `uvx` or `npx`.

    Their own options set aside; no program (an empty name) when they name none.
    """
    name, args = st.program, list(st.words[1:])
    if (name == "uv" and args[:1] == ["run"]) or name in ("uvx", "npx"):
        args = args[1:] if name == "uv" else args
        first = next((i for i, a in enumerate(args) if not a.startswith("-")), len(args))
        if first == len(args):
            return "", []
        name, args = program_name(args[first]).partition("@")[0], args[first + 1 :]
    return name, args


def _runs_a_suite(st: Statement) -> bool:
    """Return whether the statement runs tests in parallel or whole.

    pytest with workers or with no test file named, Playwright's runner, and npm's test runs or
    the scripts they start; through `uv run`, `uvx` or `npx` too (_started).
    """
    name, args = _started(st)
    if name == "playwright":
        return args[:1] == ["test"]
    if name == "npm":
        npm_test = bool(args) and args[0] in _NPM_TEST
        return npm_test or args[:2] in (["run", "test:e2e"], ["run", "test:all"])
    if name == "node":
        playwright = any(Path(a).name == "cli.js" and "playwright" in a for a in args)
        return any(Path(a).name in _SUITE_SCRIPTS for a in args) or (playwright and "test" in args)
    if PYTHON.fullmatch(name) and "-m" in args and args[args.index("-m") + 1 :][:1] == ["pytest"]:
        args = args[args.index("-m") + 2 :]
    elif name != "pytest":
        return False
    workers = any(a.split("=")[0] in _PYTEST_WORKERS or re.fullmatch(r"-n\d+", a) for a in args)
    return workers or not any(".py" in a for a in args)


def _runs_heavy(st: Statement) -> bool:
    """Return whether the statement pushes or runs pyright, each a load the program cannot carry.

    A push runs the pre-push hooks, whose check_locks runs pyright over every tracked file at the
    base and at the head; pyright through any program (`pyright`, `python -m pyright`, `uv run` or
    `npx` too), and tools/check_locks.py as a script or a module.
    """
    if st.program == "git":
        return git_subcommand(st.words)[0] == "push"
    name, args = _started(st)
    if name == "pyright":
        return True
    module = args[args.index("-m") + 1 :][:1] if "-m" in args else []
    return bool(PYTHON.fullmatch(name)) and (
        module in (["pyright"], ["tools.check_locks"])
        or any(Path(a).name == "check_locks.py" for a in args)
    )


#: PowerShell's names for Remove-Item, whose -Recurse deletes a folder with all in it
_PS_REMOVERS = frozenset({"remove-item", "ri", "rm", "del", "erase", "rd", "rmdir"})
#: cmd's rd and rmdir switch for a folder with all in it (`//s` in Git Bash), and any switch
_CMD_TREE = re.compile(r"/{1,2}s", re.I)
_CMD_SWITCH = re.compile(r"/{1,2}[A-Za-z]")


def _cleared(st: Statement) -> list[str]:
    """Return each folder the statement clears, as a path from the statement's folder.

    Cleared is deleted with all in it (`git worktree remove`, `rm -r`, `Remove-Item -Recurse`,
    `rd /s`, `shutil.rmtree` in a python's code) or built over as a venv (`python -m venv`: its
    `--clear` empties the folder, and without it the interpreter is replaced). A relative path is
    read from the statement's folder, git's `-C` included.
    """
    name, args = st.program, list(st.words[1:])
    where = st.cwd or os.getcwd()
    folders: list[str] = []
    if name == "git":
        options, sub, rest = git_parts(st.words)
        for i, option in enumerate(options[:-1]):
            if option == "-C":
                where = _join_dir(where, options[i + 1])
        if sub == "worktree" and rest[:1] == ["remove"]:
            folders = [a for a in rest[1:] if not a.startswith("-")]
    elif name in ("rd", "rmdir") and any(_CMD_TREE.fullmatch(a) for a in args):
        folders = [a for a in args if not _CMD_SWITCH.fullmatch(a)]
    elif st.powershell and name in _PS_REMOVERS:
        if pwsh_option(args, "-recurse") is not None:
            folders = [a for a in args if not a.startswith("-")]
    elif name == "rm":
        if any(a == "--recursive" or _short_flag(a, "r") or _short_flag(a, "R") for a in args):
            folders = [a for a in args if not a.startswith("-")]
    elif PYTHON.fullmatch(name):
        module = args[args.index("-m") + 1 :] if "-m" in args else []
        if module[:1] == ["venv"]:
            folders = [a for a in module[1:] if not a.startswith("-")]
        for call in (c for code in python_code(st) for c in python_calls(code)):
            f, first = call.func, call.args[:1]
            called = (
                f.attr
                if isinstance(f, ast.Attribute)
                else f.id
                if isinstance(f, ast.Name)
                else None
            )
            if called == "rmtree" and first and isinstance(first[0], ast.Constant):
                folders.append(str(first[0].value))
    return [_join_dir(where, f) for f in folders]


def _within(path: str, folder: str) -> bool:
    """Whether `path` is `folder` or lies in it, both already resolved (os.path.realpath)."""
    path, folder = os.path.normcase(path), os.path.normcase(folder).rstrip("\\/")
    return path == folder or path.startswith(folder + os.sep)


def _outward_links(folder: str) -> list[str]:
    """Return each link at or in `folder` that leads outside it, found without following any.

    A link is a symbolic link or a junction. A folder that is itself a link is one: what clears it
    can clear what it leads to. A file holds no link (`rm -r notes.txt` removes the file alone).
    """
    top = os.path.abspath(folder)
    if os.path.islink(top) or os.path.isjunction(top):
        return [top]
    inside, found, todo = os.path.realpath(top), [], [top] if os.path.isdir(top) else []
    while todo:
        with os.scandir(todo.pop()) as entries:
            for e in entries:
                if e.is_symlink() or e.is_junction():
                    if not _within(os.path.realpath(e.path), inside):
                        found.append(e.path)
                elif e.is_dir(follow_symlinks=False):
                    todo.append(e.path)
    return sorted(found)


def _running_from(folder: str) -> list[str]:
    """Return each process whose program lies in `folder` or behind a link to it: its id and line.

    This guard's own process and those that started it are left out: the hooks run from the
    production checkout's `.venv`, and they end before the command runs.
    """
    inside = os.path.realpath(folder)
    own = {os.getpid(), *(p.pid for p in psutil.Process().parents())}
    return [
        f"{p.info['pid']} {' '.join(p.info['cmdline'] or [p.info['exe']])}"
        for p in psutil.process_iter(["pid", "exe", "cmdline"], ad_value=None)
        if p.info["pid"] not in own
        and p.info["exe"]
        and _within(os.path.realpath(p.info["exe"]), inside)
    ]


def _clear_faults(statements: list[Statement]) -> list[str]:
    """Return why each folder a statement clears may not be cleared yet.

    A link in it that leads outside (`git worktree remove` follows a junction and empties what it
    points to), or a process that runs from it (Windows refuses to delete a running program, and
    the clear stops halfway).
    """
    out = []
    for folder in (f for st in statements for f in _cleared(st)):
        if not os.path.lexists(folder):
            continue
        links = _outward_links(folder)
        if links:
            out.append(
                f"ACTION BLOCKED: this clears {folder}, and these links in it lead outside it: "
                f"{'; '.join(links)}. A removal can follow a link and empty what it points to "
                "(git worktree remove does, through a junction). Unlink each first, "
                '`cmd /c rmdir "<link>"` (`cmd //c` in Git Bash; it takes the link alone), '
                "then clear the folder."
            )
        running = _running_from(folder) if os.path.isdir(folder) else []
        if running:
            out.append(
                f"ACTION BLOCKED: this clears {folder}, and these processes run from it, or "
                f"through a link to it: {'; '.join(running)}. Windows refuses to delete a running "
                "program, so the clear stops halfway and leaves the rest deleted. Stop them first "
                "(production with `python launch.py stop`), then clear it."
            )
    return out


def _market_session() -> str | None:
    """Return what the running program says the market's session is, on its /api/health.

    None when nothing answers, or the answer carries no session. An answer that is not a JSON
    object (an error page, a program starting) gives its status line: the program has not said the
    session is Closed.
    """
    health = program_health()
    return health.get("market_session") if isinstance(health, dict) else health


def bash_violations(cmd: str, powershell: bool = False) -> list[str]:
    """Return every host-wide ban that fires on `cmd` (a PowerShell command when `powershell`).

    Applicability is per rule, never an early return (a foreign-repository target
    exempts nothing host-wide); no rule reads a repository. A command that is not text raises,
    and hook_chain refuses the event.
    """
    statements = read(cmd, powershell=powershell)
    out = [message for refused, message in _BANS if any(refused(st) for st in statements)]
    described = [f for st in statements for f in _pr_faults(st)]
    if described:
        out.append(
            "ACTION BLOCKED: this pull request's description misses what `locks` refuses it "
            f"without: {'; '.join(described)}."
        )
    out += _clear_faults(statements)
    session = _market_session() if any(_runs_a_suite(st) for st in statements) else None
    if session not in (None, CLOSED):
        out.append(
            "ACTION BLOCKED: the program's /api/health does not say the market is Closed (it says "
            f"{session}), and a parallel or whole test run starves the program on this machine. "
            "Run one test file at a time with no workers (pytest <file>); CI runs the full suites "
            "and the browser specs."
        )
    heavy = any(_runs_heavy(st) for st in statements) and not LIVE_FAULT.search(cmd)
    held = in_market_hours() if heavy else None
    if held is not None:
        out.append(
            f"ACTION BLOCKED: market hours ({held}), and a push (its hooks run pyright over every "
            "file) or a pyright run beside the program puts its stream behind Schwab: on "
            "2026-12-01 the reader fell 20.5 s behind and Schwab's connection closed. Commit now "
            "and push after the close. A fix for something broken on the operator's screen is "
            "pushed at once: post a notice and end the command with "
            "`# live fault: <what is broken>`"
        )
    sed = [w for st in statements for w in _sed_writes(st)]
    if sed:
        out.append(
            f"ACTION BLOCKED: this command edits a file with sed ({'; '.join(sed)}). "
            "AGENTS.md: never "
            "edit source through a script. Make the change with the Edit tool (or Write for a new "
            "file), one edit at a time. A sed that only prints (sed -n '5p' f, sed 's/a/b/' f) is "
            "allowed."
        )
    if any(st.program in _FOLDER_CHANGERS for st in statements):
        out.append(
            "ACTION BLOCKED: this changes the shell's folder (cd, pushd, Set-Location or "
            "Push-Location). The hooks are found from the session's folder, so moving it breaks "
            "every guard. Name the folder in the command instead: `git -C <path>`, an absolute "
            "path, or `cwd=` in a python subprocess."
        )
    hidden = list(filter(None, (unseen(st) for st in statements)))
    if hidden:
        out.append(
            f"ACTION BLOCKED: the guards cannot see what this runs ({'; '.join(hidden)}). "
            "Write the "
            "command plainly: the program and its arguments as literal words — no $variable or "
            "substitution as the program, no text piped into a shell or interpreter, no "
            "-EncodedCommand, no Invoke-Expression."
        )
    return out


def main() -> int:
    """Judge the PreToolUse payload on stdin; return 2, the reasons on stderr, to refuse it."""
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        sys.stderr.write("BLOCKED: invalid hook payload — unmeasurable is not compliant.\n")
        return 2
    if not isinstance(payload, dict):
        sys.stderr.write("BLOCKED: the hook payload is not an object.\n")
        return 2
    if payload.get("tool_name") not in BASH_TOOLS or runs_no_command(payload):
        return 0  # file edits and a watched socket carry no shell action to judge
    cmd = payload["tool_input"]["command"]  # always sent for a shell tool; missing: refused
    bad = bash_violations(cmd, powershell=payload.get("tool_name") in POWERSHELL_TOOLS)
    if bad:
        sys.stderr.write(
            "BLOCKED — OPERATOR LAW: ban the ACTION, not the word.\n\n"
            + "\n".join(f"    {b}" for b in bad)
            + "\n"
        )
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
