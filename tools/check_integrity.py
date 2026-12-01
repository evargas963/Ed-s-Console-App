"""AGENTS.md rule 15: what a change may not take from its tests.

Run from the base by `.github/workflows/locks.yml`; the head is read as data, none of its code runs.

Test integrity, every pull request:
   - an assertion of a test that survives is not lost. A test is its function name in Python and
     its title in a Playwright spec, across every changed test file, so a moved test is the same
     test and a rewritten one may restate its assertions. An assertion gone with its test, or
     with a function it calls, a value it reads by its key or a page element it finds by its id
     that this change deleted from the product (the function's definition, the key of the record
     built, the id in a page's markup), is not judged: what is deleted is no longer tested. Nor is
     a test renamed or
     disabled with its assertions kept: a test renamed and one deleted beside a new one read the
     same to a machine;
   - no test is another test again: the same code, arguments and decorators, in a file whose
     other top-level code (its imports, constants, fixtures and helpers; its docstring aside) is
     the same (every test file at the head);
   - no line added to code skips a test or leaves a deferred-work marker.

    python tools/check_integrity.py --base <rev>

Exit 0: clean. Exit 1: each violation on its own line. Exit 2: the check itself failed.
"""

from __future__ import annotations

import argparse
import ast
import io
import re
import subprocess
import sys
import typing
from pathlib import Path

CODE_SUFFIXES = (".py", ".js", ".mjs", ".html", ".yml")
PYTHON_TESTS = re.compile(r"^tests/.*\.py$")
JS_TESTS = re.compile(r"^tests/e2e/.*\.spec\.js$")
MARKERS = re.compile(
    r"pytest\.mark\.skip|skipif|\bskip\(|unittest\.skip|importorskip|xfail"
    r"|\b(?:test|describe|it)\.(?:skip|fixme|fail)\b|\bx(?:it|describe)\b|\bTODO\b|\bFIXME\b"
)
#: what an assertion names: a function it calls, a value it reads by its key or its attribute
NAMED = re.compile(r"""(\w+)\(|['"](\w+)['"]|\.(\w+)\b(?!\s*\()""")
#: a page element a spec's assertion finds by its id (`page.locator("#name")`)
PAGE_ID = re.compile(r"""['"`]#([\w-]+)""")
#: the id a page's markup gives an element
ID_ATTR = re.compile(r"""\bid=["']([\w-]+)["']""")
JS_TEST = re.compile(r"""\btest(?:\.\w+)?\(\s*(['"`])(.*?)(?<!\\)\1""", re.S)
JS_EXPECT = re.compile(r"\bexpect(?:\s*\.\w+)?\s*\([^;]*;")
TRAILING_COMMA = re.compile(r",([)\]}])")
#: the head's own attributes and drivers do not decide what the diff shows
DIFF = ("diff", "-U0", "--text", "--no-ext-diff", "--no-textconv")


class ToolError(Exception):
    def __init__(self, what: str, why: Exception) -> None:
        super().__init__(f"{what} failed: {why}")


def _git(root: Path, *args: str) -> str:
    try:
        done = subprocess.run(
            ["git", "-c", "core.quotePath=false", *args], cwd=root, check=True, capture_output=True
        )
    except (subprocess.CalledProcessError, FileNotFoundError) as e:
        raise ToolError(" ".join(args), e) from e
    # bytes: text mode would break a line at a bare CR, and --text prints a binary file's bytes
    return done.stdout.decode("utf-8", "replace")


def changed(root: Path, base: str) -> list[str]:
    out = _git(root, "diff", "--name-only", "-z", "--no-renames", f"{base}...HEAD")
    return [name for name in out.split("\0") if name]


def _at(root: Path, rev: str, path: str) -> str | None:
    """`path` at `rev`, or None where it does not exist."""
    held = _git(root, "ls-tree", "--name-only", rev, "--", path)
    return _git(root, "show", f"{rev}:{path}") if held else None


def _test_functions(source: str):
    """Each test function of a Python test file, as its syntax tree reads it."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(
            "test"
        ):
            yield node


def _held(node: ast.AST, loops: tuple[ast.For | ast.AsyncFor, ...]):
    """Yield each assertion under `node`, read with the loops it runs in, innermost first.

    One inside `for w in rows: assert w` reads `(w for w in rows)`, so what it iterates is what
    it names.
    """
    for inner in ast.iter_child_nodes(node):
        text = None
        if isinstance(inner, ast.Assert):
            text = ast.unparse(inner.test)
        elif (
            isinstance(inner, ast.Call)
            and isinstance(inner.func, ast.Attribute)
            and inner.func.attr.startswith("assert")
        ):
            text = ast.unparse(inner)
        if text is not None:
            for loop in reversed(loops):
                text = f"({text} for {ast.unparse(loop.target)} in {ast.unparse(loop.iter)})"
            yield text
        if isinstance(inner, (ast.For, ast.AsyncFor)):
            yield from _held(ast.Module(body=inner.body, type_ignores=[]), (*loops, inner))
            yield from _held(ast.Module(body=inner.orelse, type_ignores=[]), loops)
        else:
            yield from _held(inner, loops)


def python_assertions(source: str) -> dict[str, set[str]]:
    """{test name: its assertions, as the syntax tree reads them}."""
    return {node.name: set(_held(node, ())) for node in _test_functions(source)}


def _js_layout_aside(statement: str) -> str:
    """Return an expect statement as Prettier's choices leave its meaning.

    Spacing, the quote character and a trailing comma are layout, not what is asserted.
    """
    return TRAILING_COMMA.sub(r"\1", "".join(statement.split()).replace("'", '"'))


def js_assertions(source: str) -> dict[str, set[str]]:
    """{test title: its expect statements, layout aside}. Best effort: a test runs to the next."""
    tests = list(JS_TEST.finditer(source))
    found: dict[str, set[str]] = {}
    for i, test in enumerate(tests):
        end = tests[i + 1].start() if i + 1 < len(tests) else len(source)
        held = found.setdefault(test.group(2), set())
        held.update(
            _js_layout_aside(m.group()) for m in JS_EXPECT.finditer(source, test.end(), end)
        )
    return found


def _assertions(root: Path, rev: str, names: list[str]) -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for name in names:
        source = _at(root, rev, name)
        if source is None:
            continue
        reader = js_assertions if JS_TESTS.match(name) else python_assertions
        try:
            read = reader(source)
        except SyntaxError as e:
            raise ToolError(f"{rev}:{name}", e) from e
        for test, held in read.items():
            found.setdefault(test, set()).update(held)
    return found


def _definitions(root: Path, rev: str, names: list[str]) -> set[str]:
    found: set[str] = set()
    for name in names:
        source = _at(root, rev, name)
        if source is None:
            continue
        try:
            tree = ast.parse(source)
        except SyntaxError as e:
            raise ToolError(f"{rev}:{name}", e) from e
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                found.add(node.name)
            elif isinstance(node, ast.Dict):  # the values a record is built with, by their keys
                found.update(
                    k.value
                    for k in node.keys
                    if isinstance(k, ast.Constant) and isinstance(k.value, str)
                )
            elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
                found.add(node.attr)  # a value an object is given (`self.name = ...`)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                found.add(node.target.id)  # a record's declared field
        # a constant the module defines at its top (a function's own names are not the product's)
        found.update(
            t.id
            for node in tree.body
            if isinstance(node, ast.Assign)
            for t in node.targets
            if isinstance(t, ast.Name)
        )
    return found


def _page_ids(root: Path, rev: str, names: list[str]) -> set[str]:
    """Return the ids the markup of the pages `names` gives their elements, at `rev`."""
    found: set[str] = set()
    for name in names:
        source = _at(root, rev, name)
        if source is not None:
            found.update(ID_ATTR.findall(source))
    return found


def _names(assertion: str) -> set[str]:
    """Return what an assertion names: a function, a value by its key or attribute, an element.

    In Python also every name it reads (the parser's own reading, never a guess from the text).
    """
    named = {name for pair in NAMED.findall(assertion) for name in pair if name}
    named.update(PAGE_ID.findall(assertion))
    try:
        tree = ast.parse(assertion, mode="eval")
    except SyntaxError:  # a Playwright expect: the pattern alone reads it
        return named
    return named | {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}


def lost_assertions(root: Path, base: str, files: list[str]) -> list[str]:
    tests = [f for f in files if PYTHON_TESTS.match(f) or JS_TESTS.match(f)]
    product = [f for f in files if f.endswith(".py") and not f.startswith("tests/")]
    pages = [f for f in files if f.startswith("static/") and f.endswith(".html")]
    deleted = (_definitions(root, base, product) - _definitions(root, "HEAD", product)) | (
        _page_ids(root, base, pages) - _page_ids(root, "HEAD", pages)
    )
    before = _assertions(root, base, tests)
    after = _assertions(root, "HEAD", tests)
    out = []
    for test in sorted(before.keys() & after.keys()):
        lost = [
            a for a in sorted(before[test] - after[test]) if not deleted.intersection(_names(a))
        ]
        # an assertion corrected or strengthened is one for one; only a net loss is a loss
        if len(lost) > len(after[test] - before[test]):
            out.extend(f"{test}: assertion lost: {a}" for a in lost)
    return out


def added_markers(root: Path, base: str) -> list[str]:
    out = []
    path, in_hunk = "", False
    for line in _git(root, *DIFF, "--no-renames", f"{base}...HEAD").split("\n"):
        if line.startswith("diff --git "):
            in_hunk = False
        elif line.startswith("@@ "):
            in_hunk = True
        elif not in_hunk and line.startswith("+++ "):
            path = line.removeprefix("+++ b/").removesuffix("\t").strip('"')
        elif in_hunk and line.startswith("+") and path.endswith(CODE_SUFFIXES):
            if MARKERS.search(line):
                out.append(f"{path}: skip or deferred-work marker added: {line[1:].strip()[:90]}")
    return out


def duplicate_tests(root: Path) -> list[str]:
    """Return each Python test of the head that is another one again.

    The same code, arguments and decorators once its name and docstring are set aside, in a file
    importing the same names, over every test file.
    """
    seen: dict[str, list[str]] = {}
    for name in _git(root, "ls-tree", "-r", "-z", "--name-only", "HEAD").split("\0"):
        if not PYTHON_TESTS.match(name):
            continue
        source = _git(root, "show", f"HEAD:{name}")
        # the same body tests different code or data when the file's other top-level code differs:
        # its imports, constants, fixtures and helpers; not its tests, not its docstring
        tree = ast.parse(source)
        top = tree.body[1:] if ast.get_docstring(tree) else tree.body
        imports = "".join(
            ast.dump(n)
            for n in top
            if not (
                isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test")
            )
        )
        for node in _test_functions(source):
            body = node.body[1:] if ast.get_docstring(node) else node.body
            key = imports + ast.dump(ast.Module(body=body, type_ignores=[]))
            key += "".join(ast.dump(part) for part in (node.args, *node.decorator_list))
            seen.setdefault(key, []).append(f"{name}::{node.name}")
    return [f"a test duplicated: {', '.join(same)}" for same in seen.values() if len(same) > 1]


def violations(root: Path, base: str) -> list[str]:
    files = changed(root, base)
    return [
        *lost_assertions(root, base, files),
        *duplicate_tests(root),
        *added_markers(root, base),
    ]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base", required=True)
    a = ap.parse_args(argv)
    try:
        found = violations(Path.cwd(), a.base)
    except (ToolError, OSError, SyntaxError) as e:  # a test file that does not parse: exit 2
        print(f"the check failed: {e}", file=sys.stderr)
        return 2
    typing.cast(io.TextIOWrapper, sys.stdout).reconfigure(encoding="utf-8")  # the interpreter's
    for v in found:
        print(v)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
