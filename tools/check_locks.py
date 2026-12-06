"""The one-way locks: no pull request may raise a count, but for those in FREE, which are reported.

`.github/workflows/locks.yml` runs this file from the base, on `pull_request_target`, so a change
cannot edit its judge, and reads the change only as data: it runs no code of the head. Every count
is taken on the base and the head under the base's rules. A count at 0 is an absolute ban. A change
this refuses cannot merge: `locks` is a required check, and nothing approves past it.

    python tools/check_locks.py --base <sha>      from the head's root; exit 3 is refused
    ... --head-libraries <folder>                 pyright reads the head's imports there first
"""

from __future__ import annotations

import argparse
import io
import json
import re
import subprocess
import sys
import tempfile
import tokenize
import tomllib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

RULES = "locks.ruff.toml"
COUNTED_RULES = ".locks-counted.toml"
#: pyright's settings, the base's `[tool.pyright]` of pyproject.toml
TYPES = "pyproject.toml"
COUNTED_TYPES = ".locks-counted-pyright.json"
REFUSED = 3
#: the counts that may rise above 0, reported and never judged: size and work items, for which no
#: number is a limit
FREE = ("bytes of", "lines of", "open work items")
DATA = (
    ".json",
    ".md",
    ".mdc",
    ".csv",
    ".txt",
    ".png",
    ".ico",
    ".pdf",
    ".webmanifest",
    ".lock",
    ".gz",
)
PYTHON = (".py", ".pyi", ".pyw", ".ipynb")
#: what pyright reads
TYPED = (".py", ".pyi")
#: what Python can load, by any case of its suffix on Windows; not a `.pyi`, which type checkers
#: alone read (importlib.machinery.all_suffixes)
LOADABLE = (".py", ".pyw", ".ipynb", ".pyc", ".pyd", ".so")
#: a work item: each top-level bullet of ACTIVE_PROGRAM.md (a detail under one is indented)
ITEM = re.compile(r"^- ", re.M)
PATCH = re.compile(
    r"monkeypatch|mock\.|\bmock\b|mocker|\bMagicMock\b|\bMock\(|\bpatch\(|\bpatch\.|\bpin_clock\b",
    re.I,
)
FORMAT_OFF = re.compile(r"#\s*(?:ruff:\s*)?(?:fmt|yapf|isort):\s*(?:off|skip|disable)")
#: a comment that hides a type error from pyright, or lowers its mode for a file, or sets one of its
#: rules to anything but `error` (false, none, warning, information), which the count does not read
TYPES_OFF = re.compile(
    r"#\s*(?:type:\s*ignore|pyright:\s*(?:ignore|basic|standard|off"
    r"|[^#]*\breport\w+\s*=\s*(?!error\b)\w))"
)


def _run(*args: str, cwd: Path) -> str:
    done = subprocess.run(
        args, cwd=cwd, check=True, capture_output=True, text=True, encoding="utf-8"
    )
    return done.stdout


def _names(*args: str, cwd: Path) -> list[str]:
    return [name for name in _run("git", *args, "-z", cwd=cwd).split("\0") if name]


def _part(name: str) -> str:
    if name.lower().startswith("tests/"):
        return "tests"
    return "tools" if name.lower().startswith("tools/") else "product code"


def _outside_the_contracts(tree: Path, name: str) -> bool:
    """Return whether `name`, a file Python can load, is not one import-linter is sure to read.

    import-linter is sure to read a `.py` named as a module, in folders that are packages. grimp
    also reads a folder with no `__init__.py` at the top, until a root `__init__.py` stops it, so
    this is the stricter rule.
    """
    parts = name.removesuffix(".py").split("/")
    return not (
        name.endswith(".py")
        and all(part.isidentifier() for part in parts)
        and all((tree / Path(*parts[:i]) / "__init__.py").is_file() for i in range(1, len(parts)))
    )


def _ruff(tree: Path, names: list[str]) -> list[dict]:
    """Ruff's findings on exactly `names`, so no ignore file or exclusion hides one."""
    found: list[dict] = []
    for start in range(0, len(names), 200):
        report = _run(
            sys.executable,
            "-P",
            "-m",
            "ruff",
            "check",
            "--config",
            COUNTED_RULES,
            "--ignore-noqa",
            "--output-format",
            "json",
            "--no-cache",
            "--exit-zero",
            "--",
            *names[start : start + 200],
            cwd=tree,
        )
        found.extend(json.loads(report))
    return found


def _unformatted(tree: Path, names: list[str]) -> list[str]:
    """Return the files of `names` `ruff format` would change under the counted rules' settings.

    A file ruff cannot parse is no file it would change: `ruff check` counts it.
    """
    found: list[str] = []
    for start in range(0, len(names), 200):
        done = subprocess.run(
            [sys.executable, "-P", "-m", "ruff", "format", "--check", "--config", COUNTED_RULES]
            + ["--output-format", "json", "--no-cache", "--", *names[start : start + 200]],
            cwd=tree,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        # 1: a file it would change; 2: also one it cannot parse, each named in the report
        found += [
            item["filename"] for item in json.loads(done.stdout) if item["code"] == "unformatted"
        ]
    return found


def _comments(source: str) -> list[str]:
    """Return the comments of Python `source`, by Python's own tokenizer: a string is none."""
    tokens = tokenize.generate_tokens(io.StringIO(source).readline)
    return [token.string for token in tokens if token.type == tokenize.COMMENT]


def _pyright(tree: Path, names: list[str], types: dict) -> list[dict]:
    """Return pyright's errors on exactly `names` under `types`: no setting of the tree's counts.

    Imports are read from the packages of the Python that runs this, or from the folder `types`
    names as its `venv`, which pyright reads as files and never runs.
    """
    (tree / COUNTED_TYPES).write_text(json.dumps({**types, "include": names}), encoding="utf-8")
    try:
        done = subprocess.run(
            [sys.executable, "-P", "-m", "pyright", "-p", COUNTED_TYPES, "--outputjson"]
            + ([] if "venv" in types else ["--pythonpath", sys.executable]),
            cwd=tree,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
    finally:
        (tree / COUNTED_TYPES).unlink()
    if done.returncode > 1:  # 1 is errors found; 2 to 4 a fatal, settings or command error
        raise subprocess.CalledProcessError(done.returncode, done.args, done.stdout, done.stderr)
    report = json.loads(done.stdout)["generalDiagnostics"]
    return [item for item in report if item["severity"] == "error"]


def counts(tree: Path, rules: str, types: dict) -> Counter:
    """Return every lock's count in `tree` under `rules`, ruff's, and `types`, pyright's.

    The counts are the lines and bytes of everything that is not data, the open work items, the
    patching lines in tests, the format and type-check suppressions, the files Python can load that
    the import contracts may not read, each rule's findings, the files `ruff format` would change
    under the rules' settings, and pyright's errors in each part. A
    banned name counts per product file, so removing it from one module buys no use in another.
    """
    found: Counter = Counter()
    names = [n for n in _names("ls-files", cwd=tree) if (tree / n).is_file()]
    for name in names:
        if name.lower().endswith(LOADABLE) and _outside_the_contracts(tree, name):
            found["files outside the import contracts"] += 1
        if not name.endswith(DATA):
            text = (tree / name).read_text(encoding="utf-8", errors="replace")
            lines = [line for line in text.splitlines() if line.strip()]
            found[f"lines of {_part(name)}"] += len(lines)
            found[f"bytes of {_part(name)}"] += len(text.encode("utf-8"))
            found["format suppressions"] += sum(1 for ln in lines if FORMAT_OFF.search(ln))
            if name.endswith(TYPED):
                found["type-check suppressions"] += sum(
                    1 for c in _comments(text) if TYPES_OFF.search(c)
                )
            if _part(name) == "tests":
                found["patching lines in tests"] += sum(1 for ln in lines if PATCH.search(ln))
    work_list = (tree / "ACTIVE_PROGRAM.md").read_text(encoding="utf-8")
    found["open work items"] = len(ITEM.findall(work_list))
    for item in _pyright(tree, [n for n in names if n.endswith(TYPED)], types):
        name = Path(item["file"]).resolve().relative_to(tree.resolve()).as_posix()
        found[f"pyright errors in {_part(name)}"] += 1
    (tree / COUNTED_RULES).write_text(rules, encoding="utf-8")
    try:
        python = [n for n in names if n.endswith(PYTHON)]
        for item in _ruff(tree, python):
            name = Path(item["filename"]).resolve().relative_to(tree.resolve()).as_posix()
            if item["code"] == "TID251":
                where = name if _part(name) == "product code" else _part(name)
                found[f"banned in {where}: {item['message']}"] += 1
            else:
                found[f"ruff {item['code']}"] += 1
        found["files ruff format would change"] = len(_unformatted(tree, python))
    finally:
        (tree / COUNTED_RULES).unlink()
    return found


def rises(base: Counter, head: Counter) -> list[str]:
    """Each count the head raised that may not rise."""
    return [
        f"{name}: {base[name]} -> {head[name]}"
        for name in sorted(head)
        if head[name] > base[name] and not (base[name] and name.startswith(FREE))
    ]


def judge(root: Path, base_ref: str, libraries: str | None = None) -> list[str]:
    """Why the head at `root` is refused against `base_ref`; empty when it passes.

    `libraries`: a folder laid out as a virtual environment that holds the packages the head pins,
    unpacked and never run; pyright reads the head's imports there (its `venv`), so a change that
    adds a library is read with it. Without one both trees are read with the packages of the
    Python that runs this.
    """
    rules = _run("git", "show", f"{base_ref}:{RULES}", cwd=root)
    types = tomllib.loads(_run("git", "show", f"{base_ref}:{TYPES}", cwd=root))["tool"]["pyright"]
    its = types
    if libraries is not None:
        held = Path(libraries).resolve()
        its = {**types, "venvPath": str(held.parent), "venv": held.name}
    with tempfile.TemporaryDirectory() as scratch:
        tree = Path(scratch).resolve() / "base"
        _run("git", "worktree", "add", "--detach", "--quiet", str(tree), base_ref, cwd=root)
        try:  # each tree counted in a thread of its own: two pyright runs at once, not in turn
            with ThreadPoolExecutor() as pool:
                base, head = pool.map(counts, (tree, root), (rules, rules), (types, its))
        finally:
            _run("git", "worktree", "remove", "--force", str(tree), cwd=root)
    for name in sorted(head | base):
        print(f"{name}: {base[name]} -> {head[name]}")
    return rises(base, head)


def main() -> int:
    """Judge the checkout in the working folder against `--base`; return its exit code."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head-libraries", help="the folder of the packages the head pins")
    asked = parser.parse_args()
    refused = judge(Path.cwd(), asked.base, asked.head_libraries)
    if refused:
        print("REFUSED:", *refused, sep="\n  ")
        return REFUSED
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
