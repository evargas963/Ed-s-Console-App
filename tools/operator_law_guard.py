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
"""

from __future__ import annotations

import ast
import fnmatch
import json
import re
import sys
from collections.abc import Callable
from pathlib import Path

from tools.hook_chain import BASH_TOOLS, runs_no_command  # the ONE shell-tool roster
from tools.shell_parse import (  # the ONE shell reader
    PYTHON,
    Statement,
    git_parts,
    git_subcommand,
    local_path,
    operands,
    python_calls,
    python_code,
    python_strings,
    read,
    reads_stdin,
    unseen,
)

REPO = Path(__file__).resolve().parent.parent

#: The gitignored tree with no history. A path SEGMENT: `AppData/`, `mydata/`, `_data/`
#: do not match; `data/x`, `./data/x`, `C:/repo/data/x`, `file:data/x` do.
_PROTECTED_TREE = re.compile(r"(?:^|[\\/\"'=(,:\s])data[\\/]", re.I)
#: The tree itself as a shell argument: `data`, `./data`, `C:/repo/data`.
_TREE_ROOT = re.compile(r"(?:^|[\\/])data[\\/]?$", re.I)
#: The one database's files (`data/ed.db`, its `-wal`, `-shm` and `-journal`), by name wherever a
#: command names them, so a command run inside data/ names them too
_DB_FILE = re.compile(r"(?:^|[\\/\"'=(,:\s])ed\.db(?:-wal|-shm|-journal)?(?=$|[\"'),?\s])", re.I)
#: a word the shell expands to names: it may reach a name it does not spell
_GLOB = re.compile(r"[*?\[]")
#: the names an expanded pattern must never reach: the tree and the database's files
_RECORD_NAMES = ("data", "ed.db", "ed.db-wal", "ed.db-shm", "ed.db-journal")
#: SQL that changes what is stored, which only the Recorder writes (AGENTS.md rule 6), in SQLite's
#: statement shapes, so a sentence that says "delete" is not read as one
_SQL_WRITE = re.compile(
    r"\bDROP\s+(?:TABLE|INDEX|VIEW|TRIGGER)\b|\bDELETE\s+FROM\b|\bVACUUM\b|\bREINDEX\b"
    r"|\bUPDATE\s+(?:OR\s+\w+\s+)?[\w.\"]+\s+SET\b|\b(?:INSERT|REPLACE)\s+(?:OR\s+\w+\s+)?INTO\b"
    r"|\bALTER\s+TABLE\b|\bCREATE\s+(?:TEMP\w*\s+|UNIQUE\s+)?(?:TABLE|INDEX|VIEW|TRIGGER)\b"
    r"|\bATTACH\b|\bPRAGMA\s+[\w.]+\s*=",
    re.I,
)
#: a .NET file call PowerShell runs that deletes, moves or writes a path
_DOTNET_WRITE = re.compile(
    r"::(?:Delete|Move|Replace|Copy|WriteAll\w*|AppendAll\w*|Create\w*|Open\w*|Truncate)\b", re.I
)
#: Shell commands that delete, move, rename, empty or overwrite their arguments.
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
        "rni",
        "truncate",
        "clear-content",
        "clc",
        "set-content",
        "add-content",
        "ac",
        "out-file",
        "new-item",
        "ni",
        "tee",
        "tee-object",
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
    """Whether `arg` names a path in the protected tree or one of the database's files."""
    text = " " + arg.strip("\"'")
    return bool(_PROTECTED_TREE.search(text) or _DB_FILE.search(text))


def _could_reach(arg: str) -> bool:
    """Whether a pattern the shell expands could name the protected tree or the database."""
    return any(
        _GLOB.search(part) and any(fnmatch.fnmatch(name, part) for name in _RECORD_NAMES)
        for part in re.split(r"[\\/]", arg.strip("\"'"))
    )


def _sql_writes(st: Statement) -> bool:
    """Whether a sqlite3 statement on the database could change it.

    Against a protected file sqlite3 reads only: SQL that writes is refused, and so is SQL it cannot
    see (from stdin, a redirect, a pipe or `.read`).
    """
    args = list(st.words[1:])
    if st.program != "sqlite3" or not any(_protected(a) for a in args):
        return False
    sql = [a for a in args if not a.startswith("-") and not _protected(a)]
    unseen_sql = (
        st.heredoc is not None
        or st.upstream is not None
        or any(op.startswith("<") for op, _target in st.redirects)
        or any(a.lstrip().lower().startswith(".read") for a in sql)
    )
    return unseen_sql or any(_SQL_WRITE.search(a) for a in sql)


def _python_violation(code: str) -> bool:
    """Return whether the code holds a call that deletes, moves or overwrites a protected path.

    The path is one inside a protected tree, or the database by name. SQL in the code that writes,
    beside a protected path, is refused too. Code that does not parse cannot run, so it removes
    nothing.
    """
    everything = python_strings(code)
    if any(_protected(s) for s in everything) and any(_SQL_WRITE.search(s) for s in everything):
        return True
    for n in python_calls(code):
        f = n.func
        name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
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
    paths = operands(args)
    if name in _SHELL_REMOVERS and any(
        _protected(a) or _TREE_ROOT.search(a) or _could_reach(a) for a in paths
    ):
        return True
    if (
        name == "find"
        and any(a in ("-delete", "-exec", "-execdir", "-ok", "-okdir") for a in args)
        and any(_protected(a) or _TREE_ROOT.search(a) or _could_reach(a) for a in args)
    ):
        return True
    if name == "dd" and any(a.lower().startswith("of=") and _protected(a[3:]) for a in args):
        return True
    sub, git_args = git_subcommand(st.words)
    if (
        sub == "clean"
        and any(a == "--force" or re.match(r"-[a-z]*f", a, re.I) for a in git_args)
        and any(_protected(a) or _TREE_ROOT.search(a) for a in git_args)
    ):
        return True
    if _sql_writes(st) or (_DOTNET_WRITE.search(st.text) and _protected(st.text)):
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
    return not args or args[0] not in _GH_ALLOWED.get(group, ())


#: the section a pull request's description names its group in: what it finishes whole (a census
#: category, an order), or the operator's override in his words (operator 2026-11-15: "just open
#: up pr's for groups and with the ability for me to override")
GROUP = "## Group"
#: an HTML comment, which may run over several lines (the template's guidance is one)
_COMMENT = re.compile(r"<!--.*?-->", re.S)


def group_named(body: str) -> bool:
    """Whether `body` has a GROUP section with something written in it, comments taken out whole.

    The one judgment of it: this guard's `gh pr create`, and every pull request in `locks`
    (`.github/workflows/locks.yml`).
    """
    lines = _COMMENT.sub("", body.replace("\r", "")).split("\n")
    if GROUP not in lines:
        return False
    after = lines[lines.index(GROUP) + 1 :]
    section = after[: next((i for i, ln in enumerate(after) if ln.startswith("## ")), len(after))]
    return any(ln.strip() for ln in section)


def _pr_body(args: list[str]) -> str | None:
    """Return the description a `gh pr create` gives (its --body or --body-file); None when none."""
    for flag, value in zip(args, args[1:], strict=False):
        if flag in ("--body", "-b"):
            return value
        if flag in ("--body-file", "-F"):
            path = Path(local_path(value))
            return path.read_text(encoding="utf-8") if path.is_file() else None
    return None


def _pr_without_group(st: Statement) -> bool:
    """Whether a `gh pr create` names no group its pull request finishes (GROUP)."""
    if st.program != "gh" or tuple(st.words[1:3]) != ("pr", "create"):
        return False
    body = _pr_body(list(st.words[3:]))
    return body is None or not group_named(body)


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
        "ACTION BLOCKED: this deletes, moves, overwrites or drops something under data/ "
        "(the database included, by name or by SQL that writes). That "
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
        _pr_without_group,
        "ACTION BLOCKED: a pull request is opened for a group, never one small fix (operator "
        f"2026-11-15). Its description needs a '{GROUP}' section naming what it finishes "
        "whole (a census category, an order of his), or his override quoted in his words.",
    ),
    (
        lambda st: bool(PYTHON.fullmatch(st.program)) and reads_stdin(st),
        "ACTION BLOCKED: this python reads its program from stdin (`python -`, a heredoc, "
        "a pipe or </dev/null). On Windows an empty heredoc or </dev/null looks like a "
        "console and Python 3.13's REPL retries forever. Put the code in a script file and "
        "run it, or use `python -c`.",
    ),
)


def bash_violations(cmd: str | None, powershell: bool = False) -> list[str]:
    """Return every host-wide ban that fires on `cmd` (a PowerShell command when `powershell`).

    Applicability is per rule, never an early return (a foreign-repository target
    exempts nothing host-wide); no rule reads a repository.
    """
    statements = read(cmd or "", powershell=powershell)
    out = [message for refused, message in _BANS if any(refused(st) for st in statements)]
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
    bad = bash_violations(cmd, powershell=payload.get("tool_name") == "PowerShell")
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
