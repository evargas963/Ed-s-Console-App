"""AGENTS.md rule 1, no patches: the code shapes a machine can refuse on a pull request.

A check of shapes only; it cannot see a design-level patch. A file whose code is the same once
comments and docstrings are set aside (code_identical: the Python syntax tree; page code's syntax
tree from Babel, tools/js_code_tree.js), or whose change is exactly the standard tools' own
(ruff's safe fixes with the PR's committed pyproject.toml, then ruff format: tool_fixed), is not a
change of product code. An .html page or a batch file (.bat, .cmd) is always one, and so
is removing code nothing calls, a deleted file included.

The whole repository is judged (operator 2026-11-04: everything is repo wide): the shapes of every
.py, .js, .mjs and .html file are counted on the base and the head and printed, and in every such
file whose code the PR changes (tests and tools as much as product code), a shape is refused when
a line the PR adds touches it, or when it sits on a line the PR leaves as it was that did not hold
it at its own place in the old file (an old except whose log line the PR removes), so a shape
pushed down the file is not new and one fixed elsewhere does not pay for one brought in.

The shapes:
   - an except that catches everything (bare, `Exception`, `BaseException`, or a tuple holding
     one), or one whose only statement swallows the error: `pass`, `continue`, a return or an
     assignment of None or a literal, or a call with no re-raise. An except that logs the error
     and carries on is not a patch (the operator's ruling), nor one that raises it on: one whose
     body, at any depth outside a def or class, has a log call as a statement of its own
     (`.debug`, `.info`, `.warning`, `.error`, `.exception`, `.critical`, `.log`) or a raise that
     is bare or carries a cause (`from e`, not `from None`) is never refused, even when that line
     runs on one branch only;
   - `contextlib.suppress`;
   - a missing value replaced by a literal: `x or <literal>`, a None-check ternary or
     `if x is None:` that returns or assigns a literal, `.get(k, <literal>)` (positional or
     `default=`), `.setdefault(k, <number, string or bool>)`, `getattr(o, name, default)`;
   - missing data repaired: `.fillna`, `.dropna`, `.interpolate`, `.bfill`, `.ffill`,
     `nan_to_num`;
   - in page code (`.js`, `.mjs`, the scripts of `.html`): `|| <literal>`, `?? <literal>`,
     `||=` / `??=` a literal, an empty `catch`, `.catch(() => <literal>)`.
   An except, if or with is judged when its own first line is added, not when a line is added
   inside an old one. None stays allowed: it is a missing value served as missing, and so is a
   `try` of one statement whose except names only `FileNotFoundError` and returns None (a file
   read's form of `d.get(k)`; a dict's `except KeyError` has `.get` and stays refused). One running
   total is allowed, exactly `d[k] = d.get(k, 0) + x` (the same `d` and `k` on both sides, the
   default the number 0, `x` not a literal 0): the sum of nothing is 0, a real value, not a
   missing one filled in. A base plus a change has the same shape (`price[t] = price.get(t, 0)
   + move`, whose 0 is an unknown base); no check of shapes can tell it from a sum
   (the operator's spec v2 of 2026-11-03, an open amendment for this construct only; any other
   default, key, mapping or use of that `.get` is still refused). One port setting is allowed,
   exactly `os.environ.get("<name>", "<digits>")` where the name is one of PORT_SETTINGS: the
   program's own port, with its written default, which a test points elsewhere (the operator,
   2026-11-05: "okay, got it. that is fine"; "it needs to be extremely narrow"); any other name,
   mapping or default is still refused.

Run from the base on every pull request (.github/workflows/locks.yml), so a change cannot edit it:
    python tools/check_end_to_end.py --base origin/main
Exit 0: none found. Exit 1: each violation on its own line. Exit 2: the check itself failed
(git unavailable, the base unknown, a file of the PR unreadable).
"""

from __future__ import annotations

import argparse
import ast
import difflib
import functools
import io
import logging
import re
import subprocess
import sys
import tempfile
import tokenize
import typing
from pathlib import Path

#: the files whose patch shapes are counted and judged
SHAPED_SUFFIXES = (".py", ".js", ".mjs", ".html")
PRODUCT_SUFFIXES = (*SHAPED_SUFFIXES, ".bat", ".cmd")
NOT_PRODUCT = ("tests/", "tools/", ".github/", "docs/", "playwright.config.mjs")
CATCH_ALL = ("Exception", "BaseException")
#: the errors whose only meaning is that the file read is not there (_absence_reads); a dict's
#: absent key has its own form, `d.get(k)`, so `KeyError` is not one
ABSENT = ("FileNotFoundError",)
LOG_METHODS = {"debug", "info", "warning", "warn", "error", "exception", "critical", "log"}
#: any literal, as `_literal` reads Python's: a number, a string, an empty array or object, null,
#: true or false
JS_LITERAL = (
    r"(-?\d+(\.\d+)?(?![\w.])|'(?:[^'\\\n]|\\.)*'|\"(?:[^\"\\\n]|\\.)*\""
    r"|\[\]|\{\}|null(?!\w)|true(?!\w)|false(?!\w))"
)
JS_PATCH = re.compile(
    rf"\|\|\s*{JS_LITERAL}"
    rf"|\?\?\s*{JS_LITERAL}"
    rf"|(\|\||\?\?)=\s*{JS_LITERAL}"
    r"|catch\s*(\([^)]*\))?\s*\{\s*\}"
    r"|\.catch\(\s*(\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>\s*"
    r"(null|undefined(?!\w)|0(?!\w)|''|\"\"|\[\]|\{\})\s*\)"
)
SCRIPT_BLOCK = re.compile(r"<script\b[^>]*>(.*?)</script\s*>", re.S | re.I)
#: a hunk's header, the PR's side's first line taken: the lines that follow say what it holds
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
DATA_REPAIR = {"fillna", "dropna", "interpolate", "bfill", "ffill"}
log = logging.getLogger("check_end_to_end")


class ToolError(Exception):
    pass


def _git(root: Path, *args: str, errors: str = "strict") -> str:
    try:
        return subprocess.run(
            ["git", *args], cwd=root, capture_output=True, check=True
        ).stdout.decode("utf-8", errors)
    except (subprocess.CalledProcessError, FileNotFoundError, UnicodeDecodeError) as e:
        raise ToolError(f"git {' '.join(args)} failed, or its output could not be read: {e}") from e


def pr_files(root: Path, base: str, kinds: str) -> list[str]:
    """Return the paths the PR changes in the ways `kinds` names (git's --diff-filter letters).

    Each path is as written (NUL-separated, never quoted), a rename read as its deletion and its
    addition.
    """
    out = _git(
        root,
        "diff",
        "--name-only",
        "-z",
        "--no-renames",
        f"--diff-filter={kinds}",
        f"{base}...HEAD",
    )
    return [f for f in out.split("\0") if f]


def _diff_path(header: str) -> str:
    """Return the path of a diff's `+++ ` header.

    Git C-quotes a name holding a quote, backslash or non-ASCII character, and ends one holding a
    space with a tab.
    """
    name = header.removesuffix("\t")
    if name.startswith('"'):
        try:
            name = ast.literal_eval("b" + name).decode("utf-8")
        except (SyntaxError, ValueError, UnicodeDecodeError) as e:
            raise ToolError(f"git diff header {header!r} could not be read: {e}") from e
    return name.removeprefix("b/")


def pr_added_lines(root: Path, base: str) -> dict[str, set[int]]:
    """Return {path: the line numbers, in the PR's version, of the lines the PR adds}.

    It is read from one diff with no context lines: each hunk's `+` lines are the lines it adds,
    numbered on from the PR's first line its header names; a moved file adds every line it holds.
    """
    out: dict[str, set[int]] = {}
    path: str | None = None
    added = 0  # the PR's line number of the hunk's next added line
    header = (
        False  # between a file's `diff --git` and its first hunk: an added line is not a header
    )
    # core.quotePath=true: a quoted name is all escapes, whatever the repository's own setting
    for line in _git(
        root,
        "-c",
        "core.quotePath=true",
        "diff",
        "-U0",
        "--text",  # the head's own attributes and drivers do not decide what the diff shows
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "--src-prefix=a/",
        "--dst-prefix=b/",
        "--diff-filter=AMRT",
        f"{base}...HEAD",
        errors="replace",  # --text prints a binary file's bytes; pr_source reads what is judged
    ).split("\n"):
        if line.startswith("diff --git "):
            path, header = None, True
        elif header and line.startswith("+++ ") and line != "+++ /dev/null":
            path = _diff_path(line[len("+++ ") :])
            out[path] = set()
        elif line.startswith("@@ "):
            header = False
            m = HUNK.match(line)
            if m is None:
                raise ToolError(f"git diff hunk header {line!r} could not be read")
            added = int(m.group(1))
        elif not header and path is not None and line.startswith("+"):
            out[path].add(added)
            added += 1
    return out


def pr_source(root: Path, path: str) -> str:
    """Return the PR's committed version of `path`, never the working tree."""
    return _git(root, "show", f"HEAD:{path}")


def is_product(path: str) -> bool:
    return path.endswith(PRODUCT_SUFFIXES) and not path.startswith(NOT_PRODUCT)


JS_CODE_TREE = Path(__file__).resolve().parent / "js_code_tree.js"
#: the files whose code a syntax tree reads exactly; an .html page is not one (a browser's
#: reading of its whitespace, entities and comments depends on CSS and parser details), so every
#: change to one is a change of product code
CODE_TREE_SUFFIXES = (".py", ".js", ".mjs")


def _python_code(source: str) -> str:
    """Return the module's code with its comments and docstrings set aside (its syntax tree).

    ToolError when it does not parse or declares an encoding other than UTF-8 (imported, its
    strings would read otherwise than this tree).
    """
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(source.encode("utf-8")).readline)
        tree = ast.parse(source)
    except (SyntaxError, UnicodeError) as e:
        raise ToolError(f"it does not parse: {e}") from e
    if encoding not in ("utf-8", "utf-8-sig"):
        raise ToolError(f"it declares the encoding {encoding}, not UTF-8")
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            first = node.body[0] if node.body else None
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                node.body = node.body[1:] or [ast.Pass()]
    return ast.dump(tree)


def _js_code(text: str, module: bool = False) -> str:
    """Return page code's syntax tree, comments and positions set aside.

    The tree is Babel's, through js_code_tree.js; ToolError when it does not parse or Node cannot
    run it.
    """
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / ("code.mjs" if module else "code.js")
        src.write_bytes(text.encode("utf-8"))  # as written: no line ending translated
        try:
            run = subprocess.run(
                ["node", str(JS_CODE_TREE), str(src)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=120,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            raise ToolError(f"node could not run {JS_CODE_TREE.name}: {e}") from e
    if run.returncode != 0 or not run.stdout:
        raise ToolError(f"it does not parse (exit {run.returncode}): {run.stderr.strip()[-300:]}")
    return run.stdout


def code_tree(path: str, text: str) -> str:
    """Return `path`'s code, comments and docstrings set aside.

    It is Python's syntax tree, or page code's syntax tree; ToolError when it cannot be read or
    `path` is not one of CODE_TREE_SUFFIXES.
    """
    if path.endswith(".py"):
        return _python_code(text)
    if path.endswith((".js", ".mjs")):
        return _js_code(text, module=path.endswith(".mjs"))
    raise ToolError(f"{path} is not one of {CODE_TREE_SUFFIXES}, whose code a tree reads")


#: the lines of ruff's resolved settings (`ruff check --show-settings`, extended files included)
#: that decide whether a fix ruff calls safe is safe here: unsafe fixes off, no fix forced safe, no
#: import required of every file, and the Python the fixes are made for the base's (a fix is safe
#: only for its target version)
FIX_SAFETY = (
    "unsafe_fixes",
    "linter.safety_table.forced_safe",
    "linter.unresolved_target_version",
    "linter.per_file_target_version",
    "formatter.unresolved_target_version",
    "formatter.per_file_target_version",
    "linter.isort.required_imports",
)


def fix_safety(root: Path, config: Path) -> dict[str, str]:
    """FIX_SAFETY's values as ruff resolves them from `config`; ToolError when ruff cannot."""
    try:
        run = subprocess.run(
            [
                sys.executable,
                "-P",
                "-m",
                "ruff",
                "check",
                "--show-settings",
                "--config",
                str(config),
            ]
            + ["pyproject.toml"],
            capture_output=True,
            cwd=root,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ToolError(f"ruff could not run on {config}: {e}") from e
    lines = (line.partition(" = ") for line in run.stdout.decode("utf-8", "replace").splitlines())
    found = {k: v for k, _, v in lines if k in FIX_SAFETY}
    if run.returncode != 0 or len(found) != len(FIX_SAFETY):
        said = run.stderr.decode("utf-8", "replace").strip()[-300:]
        raise ToolError(f"ruff could not resolve {config} (exit {run.returncode}): {said}")
    return found


def takes_unsafe(safety: dict[str, str]) -> bool:
    """Whether ruff's resolved settings turn unsafe fixes on or force a fix safe."""
    return safety["unsafe_fixes"] == "enabled" or safety["linter.safety_table.forced_safe"] != "[]"


#: the files ruff takes its settings from, in any folder (ruff's own configuration discovery)
RUFF_CONFIGS = ("pyproject.toml", "ruff.toml", ".ruff.toml")


@functools.cache  # one answer per run: the PR's settings against the base's
def tools_fix_is_safe(root: Path, base: str) -> bool:
    """Return whether ruff, run on the PR's committed pyproject.toml, takes only safe fixes.

    Safe means safe for the base's Python: unsafe fixes not on, none forced safe, no import
    required of every file, no per-file target version, the same target versions.
    """
    try:
        _git(root, "diff", "--quiet", "HEAD", "--", "pyproject.toml")  # the tree is the commit's
        old = _git(root, "show", f"{_git(root, 'merge-base', base, 'HEAD').strip()}:pyproject.toml")
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "pyproject.toml").write_text(old, encoding="utf-8")
            was = fix_safety(root, Path(tmp) / "pyproject.toml")
        now = fix_safety(root, root / "pyproject.toml")
    except ToolError as e:
        log.warning("check_end_to_end: the tools' own fix is not taken as safe: %s", e)
        return False
    return (
        not takes_unsafe(now)
        and now["linter.isort.required_imports"] == "[]"  # a fix that adds code, not tidies it
        and all(now[k] == "{}" for k in FIX_SAFETY if "per_file" in k)  # a map prints on many lines
        and all(now[k] == was[k] for k in FIX_SAFETY if "unresolved_target" in k)
    )


def tool_fixed(root: Path, path: str, text: str) -> str:
    """Return `text` as the repository's standard tools leave it.

    The tools are ruff's safe fixes with the repository's pyproject.toml, then `ruff format`, as
    the commit hook runs them; ToolError when either cannot run on it (its callers first check
    that the configuration takes only safe fixes: tools_fix_is_safe).
    """
    out = text.encode("utf-8")  # as bytes: no line ending translated on the way in or out
    for args in (
        ["check", "--fix", "--no-unsafe-fixes", "--exit-zero", "--quiet"],
        ["format", "--quiet"],
    ):
        try:
            run = subprocess.run(
                [sys.executable, "-P", "-m", "ruff", *args, "--config", "pyproject.toml"]
                + ["--stdin-filename", path, "-"],
                input=out,
                capture_output=True,
                cwd=root,
                timeout=120,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            raise ToolError(f"ruff {args[0]} could not run on {path}: {e}") from e
        if run.returncode != 0:
            said = run.stderr.decode("utf-8", "replace").strip()[-300:]
            raise ToolError(f"ruff {args[0]} did not take {path} (exit {run.returncode}): {said}")
        out = run.stdout
    return out.decode("utf-8")


def code_identical(root: Path, base: str, path: str) -> bool:
    """Return whether the PR leaves `path`'s code as it is on `base`, or as the tools change it.

    The code is compared once comments and docstrings are set aside; a change only as the
    repository's standard tools make it counts as the same (tool_fixed, with the PR's committed
    pyproject.toml when tools_fix_is_safe, reproduces the PR's file from the base's): such a
    change has nothing for a test to fail on, so it needs none. A file new to the PR (a renamed
    one is deleted and new), not one of CODE_TREE_SUFFIXES, or one either version of which cannot
    be read is not that; one that cannot be read is said, with why.
    """
    if not path.endswith(CODE_TREE_SUFFIXES):
        return False
    try:
        commit, held = base_tree(root, base)
        if path not in held:
            return False
        old = _git(root, "show", f"{commit}:{path}")
        new = pr_source(root, path)
        return code_tree(path, old) == code_tree(path, new) or (
            path.endswith(".py")
            and tools_fix_is_safe(root, base)
            and tool_fixed(root, path, old) == new
        )
    except ToolError as e:
        log.warning("check_end_to_end: %s is judged a change of its code: %s", path, e)
        return False


@functools.cache  # one merge-base and one listing per run
def base_tree(root: Path, base: str) -> tuple[str, frozenset[str]]:
    """Return the merge-base of `base` and HEAD, and every path it holds."""
    commit = _git(root, "merge-base", base, "HEAD").strip()
    paths = _git(root, "ls-tree", "-r", "-z", "--name-only", commit).split("\0")
    return commit, frozenset(p for p in paths if p)


def behavior_change(root: Path, base: str, path: str) -> bool:
    """Return whether `path` is a product file whose code the PR changes.

    That is is_product, and not code_identical.
    """
    return is_product(path) and not code_identical(root, base, path)


def deleted_product(root: Path, base: str) -> list[str]:
    """Return the product files the PR deletes, a file moved away included.

    Removing code is a change of it, whatever called it.
    """
    return [f for f in pr_files(root, base, "D") if is_product(f)]


def _spans_added(node: ast.expr, added: set[int]) -> bool:
    start = node.lineno
    return any(n in added for n in range(start, (node.end_lineno or start) + 1))


def _is_none(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def _literal(node: ast.AST) -> bool:
    """Return whether `node` is a non-None literal standing in for a missing value."""
    if isinstance(node, ast.Constant):
        return node.value is not None
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return all(isinstance(e, ast.Constant) and e.value is not None for e in node.elts)
    if isinstance(node, ast.Dict):
        return all(isinstance(k, ast.Constant) and k.value is not None for k in node.keys)
    return False


def _absence_reads(tree: ast.AST) -> set[int]:
    """Return the excepts that serve an absent file as missing.

    Each is in a `try` of one statement, names only ABSENT errors and returns None: the file's
    form of `d.get(k)`, which a file read has none of.
    """
    return {
        id(h)
        for t in ast.walk(tree)
        if isinstance(t, ast.Try) and len(t.body) == 1
        for h in t.handlers
        if h.type is not None
        and all(
            isinstance(n, ast.Name) and n.id in ABSENT
            for n in (h.type.elts if isinstance(h.type, ast.Tuple) else [h.type])
        )
        and len(h.body) == 1
        and isinstance(h.body[0], ast.Return)
        and (h.body[0].value is None or _is_none(h.body[0].value))
    }


def _catches_everything(handler: ast.ExceptHandler) -> bool:
    t = handler.type
    names = t.elts if isinstance(t, ast.Tuple) else [t]
    return t is None or any(isinstance(n, ast.Name) and n.id in CATCH_ALL for n in names)


def _none_check(test: ast.AST) -> bool:
    return (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and isinstance(test.ops[0], (ast.Is, ast.IsNot, ast.Eq, ast.NotEq))
        and any(_is_none(c) for c in (test.left, *test.comparators))
    )


def _reports(handler: ast.ExceptHandler) -> bool:
    """Return whether the except reports its error, which makes it not a patch.

    It reports when, at any depth of its own body, it has a log call as a statement of its own, or
    a raise that is bare or carries a cause (`from e`, not `from None`). A def or class inside it
    does not run when the error does, so it is not read.
    """
    stack: list[ast.AST] = list(handler.body)
    while stack:
        n = stack.pop()
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(n, ast.Raise) and (
            n.exc is None or (n.cause is not None and not _is_none(n.cause))
        ):
            return True
        if (
            isinstance(n, ast.Expr)
            and isinstance(n.value, ast.Call)
            and isinstance(n.value.func, ast.Attribute)
            and n.value.func.attr in LOG_METHODS
        ):
            return True
        stack.extend(ast.iter_child_nodes(n))
    return False


def _swallows(stmt: ast.stmt) -> bool:
    """Return whether the one statement of an except body turns the error into silence."""
    value = getattr(stmt, "value", None)
    return (
        isinstance(stmt, (ast.Pass, ast.Continue, ast.Expr))
        or (isinstance(stmt, ast.Return) and (value is None or _is_none(value) or _literal(value)))
        or (
            isinstance(stmt, (ast.Assign, ast.AnnAssign))
            and value is not None
            and (_is_none(value) or _literal(value))
        )
    )


def _literal_fallback(stmt: ast.stmt) -> bool:
    """Return whether the one statement of an `if x is None:` returns or assigns a literal."""
    value = getattr(stmt, "value", None)
    return (
        isinstance(stmt, (ast.Return, ast.Assign, ast.AnnAssign))
        and value is not None
        and _literal(value)
    )


def _call_patch(node: ast.Call) -> str | None:
    f = node.func
    attr = f.attr if isinstance(f, ast.Attribute) else None
    name = f.id if isinstance(f, ast.Name) else None
    if attr == "get" and (
        len(node.args) == 2
        and _literal(node.args[1])
        or any(k.arg == "default" and _literal(k.value) for k in node.keywords)
    ):
        return "a missing value replaced by a literal (`.get(key, <literal>)`)"
    if (
        attr == "setdefault"
        and len(node.args) == 2
        and isinstance(node.args[1], ast.Constant)
        and node.args[1].value is not None
    ):
        return "a missing value replaced by a literal (`.setdefault(key, <literal>)`)"
    if attr in DATA_REPAIR:
        return f"missing data repaired (`.{attr}(...)`) instead of served as missing"
    if "nan_to_num" in (attr, name):
        return "NaN turned into a number (`nan_to_num`) instead of served as missing"
    if name == "getattr" and len(node.args) == 3:
        return "a missing value replaced by a default (`getattr(o, name, default)`)"
    return None


def _zero_literal(node: ast.expr) -> bool:
    """Return whether `node` is a literal zero or empty value, signed or not.

    For example `0`, `0.0`, `-0`, `''` or `None`.
    """
    while isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        node = node.operand
    return isinstance(node, ast.Constant) and not node.value


def _running_totals(tree: ast.AST) -> set[int]:
    """Return the `.get` calls of running totals, `d[k] = d.get(k, 0) + x`.

    A running total has the same mapping and key on both sides, the default the number 0 (an int
    or float, never a bool), and `x` not a literal zero or empty value (`d.get(k, 0) + 0` writes a
    filled-in 0).
    """
    out = set()
    for n in ast.walk(tree):
        if not (
            isinstance(n, ast.Assign)
            and len(n.targets) == 1
            and isinstance(n.targets[0], ast.Subscript)
            and isinstance(n.value, ast.BinOp)
            and isinstance(n.value.op, ast.Add)
            and isinstance(n.value.left, ast.Call)
        ):
            continue
        target, call = n.targets[0], n.value.left
        if (
            isinstance(call.func, ast.Attribute)
            and call.func.attr == "get"
            and len(call.args) == 2
            and not call.keywords
            and isinstance(call.args[1], ast.Constant)
            and type(call.args[1].value) in (int, float)
            and call.args[1].value == 0
            and ast.dump(call.func.value) == ast.dump(target.value)
            and ast.dump(call.args[0]) == ast.dump(target.slice)
            and not _zero_literal(n.value.right)
        ):
            out.add(id(call))
    return out


#: the program's port settings, each read with its written default (the operator, 2026-11-05)
PORT_SETTINGS = frozenset({"ED_CONSOLE_PORT"})


def _port_settings(tree: ast.AST) -> set[int]:
    """Return the `.get` calls that read a port setting.

    A port setting is exactly `os.environ.get("<name>", "<digits>")` with the name one of
    PORT_SETTINGS.
    """
    return {
        id(n)
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "get"
        and isinstance(n.func.value, ast.Attribute)
        and n.func.value.attr == "environ"
        and isinstance(n.func.value.value, ast.Name)
        and n.func.value.value.id == "os"
        and len(n.args) == 2
        and not n.keywords
        and isinstance(n.args[0], ast.Constant)
        and n.args[0].value in PORT_SETTINGS
        and isinstance(n.args[1], ast.Constant)
        and isinstance(n.args[1].value, str)
        and n.args[1].value.isdigit()
    }


def python_patches(source: str, added: set[int]) -> list[tuple[int, str]]:
    """Return the patch shapes the PR adds to a Python file."""
    try:
        tree = ast.parse(source)
    except SyntaxError as e:  # the parser's own error, which names its line
        return [(typing.cast(int, e.lineno), f"does not parse: {e.msg}")]
    totals = _running_totals(tree) | _port_settings(tree)
    absences = _absence_reads(tree)
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.ExceptHandler, ast.If, ast.With)):
            if node.lineno in added:  # an old block with a line added inside it is not judged
                found += [(node.lineno, what) for what in _block_patches(node, absences)]
        elif (
            isinstance(node, (ast.BoolOp, ast.IfExp, ast.Call))
            and _spans_added(node, added)
            and (what := _expr_patch(node, totals)) is not None
        ):
            found.append((node.lineno, what))
    return sorted(set(found))


def _block_patches(node: ast.ExceptHandler | ast.If | ast.With, absences: set[int]) -> list[str]:
    """Return the patch shapes of an except, if or with block."""
    if isinstance(node, ast.ExceptHandler):
        if _reports(node):
            return []
        whats = []
        if _catches_everything(node):
            whats.append("an except that catches everything")
        if len(node.body) == 1 and _swallows(node.body[0]) and id(node) not in absences:
            whats.append("an except that swallows the error")
        return whats
    if isinstance(node, ast.If):
        if _none_check(node.test) and len(node.body) == 1 and _literal_fallback(node.body[0]):
            return ["a missing value replaced by a literal (`if x is None:` then a literal)"]
        return []
    calls = [i.context_expr.func for i in node.items if isinstance(i.context_expr, ast.Call)]
    if any(
        (isinstance(f, ast.Name) and f.id == "suppress")
        or (isinstance(f, ast.Attribute) and f.attr == "suppress")
        for f in calls
    ):
        return ["an error swallowed (`contextlib.suppress`)"]
    return []


def _expr_patch(node: ast.BoolOp | ast.IfExp | ast.Call, totals: set[int]) -> str | None:
    """Return the patch shape of an `or`, a ternary or a call, or None.

    A call in `totals` (a running total or a port setting) is allowed.
    """
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.Or) and _literal(node.values[-1]):
            return "a missing value replaced by a literal (`or <literal>`)"
        return None
    if isinstance(node, ast.IfExp):
        if _none_check(node.test) and (_literal(node.body) or _literal(node.orelse)):
            return "a missing value replaced by a literal (a None-check ternary)"
        return None
    return None if id(node) in totals else _call_patch(node)


def js_patches(path: str, source: str, added: set[int]) -> list[tuple[int, str]]:
    """Return the patch shapes the PR adds to page code (an .html file: its scripts only)."""
    blocks = (
        [(m.start(1), m.group(1)) for m in SCRIPT_BLOCK.finditer(source)]
        if path.endswith(".html")
        else [(0, source)]
    )
    found = []
    for offset, text in blocks:
        first = source.count("\n", 0, offset) + 1
        for m in JS_PATCH.finditer(text):
            start = first + text.count("\n", 0, m.start())
            end = first + text.count("\n", 0, m.end())
            if any(n in added for n in range(start, end + 1)):
                found.append(
                    (
                        start,
                        "a missing value replaced by a literal, an empty catch, "
                        "or a swallowing .catch",
                    )
                )
    return sorted(set(found))


def shapes(path: str, source: str, lines: set[int] | None = None) -> list[tuple[int, str]]:
    """Return the patch shapes in `source` that touch `lines` (every line when None)."""
    if lines is None:
        lines = set(range(1, source.count("\n") + 2))
    if path.endswith(".py"):
        return python_patches(source, lines)
    return js_patches(path, source, lines)


def unchanged(old: str, new: str) -> dict[int, int]:
    """{line in `new`: its line in `old`} for each line the change leaves as it was."""
    match = difflib.SequenceMatcher(None, old.split("\n"), new.split("\n"), autojunk=False)
    return {b + k + 1: a + k + 1 for a, b, size in match.get_matching_blocks() for k in range(size)}


def files_at(root: Path, rev: str) -> dict[str, tuple[str, str]]:
    """{path: (blob id, text)} of every file SHAPED_SUFFIXES names at `rev`, in one git read."""
    listed = [
        (entry.split("\t", 1)[1], entry.split()[2])
        for entry in _git(root, "ls-tree", "-r", "-z", rev).split("\0")
        if entry and entry.split()[1] == "blob"
    ]
    listed = [(path, blob) for path, blob in listed if path.endswith(SHAPED_SUFFIXES)]
    try:
        out = subprocess.run(
            ["git", "cat-file", "--batch"],
            cwd=root,
            input="".join(f"{blob}\n" for _, blob in listed).encode(),
            capture_output=True,
            check=True,
        ).stdout
    except (subprocess.CalledProcessError, FileNotFoundError) as e:
        raise ToolError(str(e)) from e
    found, at = {}, 0
    for path, blob in listed:
        end = out.index(b"\n", at)
        size = int(out[at:end].rsplit(b" ", 1)[1])
        # a file that is not UTF-8 is code this check cannot read: main fails the check, exit 2
        found[path] = (blob, out[end + 1 : end + 1 + size].decode("utf-8"))
        at = end + 1 + size + 1
    return found


def violations(root: Path, base: str) -> list[str]:
    """Return each patch shape the PR brings into any file of the repository.

    That is one a line it adds touches, or one on a line it leaves as it was that did not hold
    that shape before (an old except whose log line it removes), each unchanged line matched to
    its own place in the old file.
    """
    fork = _git(root, "merge-base", base, "HEAD").strip()
    was, now = files_at(root, fork), files_at(root, "HEAD")
    parsed: dict[str, list[tuple[int, str]]] = {}  # by blob: a file the PR leaves is read once

    def shapes_of(path: str, held: dict[str, tuple[str, str]]) -> list[tuple[int, str]]:
        """Return the shapes of `path` as `held` holds it; a file it does not hold has none."""
        if path not in held:
            return []
        blob, text = held[path]
        if blob not in parsed:
            parsed[blob] = shapes(path, text)
        return parsed[blob]

    count = sum(len(shapes_of(f, was)) for f in was), sum(len(shapes_of(f, now)) for f in now)
    print(f"patch shapes, repo wide: {count[0]} -> {count[1]}")
    out: set[tuple[str, int, str]] = set()
    added = pr_added_lines(root, base)
    for f in pr_files(root, base, "AMT"):
        if f not in now or code_identical(root, base, f):
            continue
        source = now[f][1]
        out.update((f, line, what) for line, what in shapes(f, source, added.get(f, set())))
        held = set(shapes_of(f, was))
        kept = unchanged(was[f][1], source) if f in was else {}  # a new file: every line added
        out.update(
            (f, line, what)
            for line, what in shapes_of(f, now)
            if line in kept and (kept[line], what) not in held
        )
    found = [f"{f}:{line}: {what}" for f, line, what in sorted(out)]
    for config in _git(root, "ls-tree", "-r", "-z", "--name-only", "HEAD").split("\0"):
        if config.rsplit("/", 1)[-1] not in RUFF_CONFIGS:
            continue
        try:
            unsafe = takes_unsafe(fix_safety(root, root / config))
            why = "ruff's settings take an unsafe fix"
        except ToolError as e:
            unsafe, why = (
                True,
                f"ruff cannot read its settings, so they may take an unsafe fix: {e}",
            )
        if unsafe:
            found.append(f"{config}: {why}; no unsafe fix is taken, in any file")
    return found


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True)
    a = ap.parse_args(argv)
    try:
        found = violations(Path.cwd(), a.base)
    except (ToolError, OSError, UnicodeDecodeError, ValueError) as e:  # ValueError: a blob missing
        print(f"the check failed: {e}", file=sys.stderr)
        return 2
    # a file name may hold any character; the interpreter's stdout is a TextIOWrapper
    typing.cast(io.TextIOWrapper, sys.stdout).reconfigure(encoding="utf-8")
    for v in found:
        print(v)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
