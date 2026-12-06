"""The Mutation workflow's tests collect in the copy mutmut makes (pyproject.toml `[tool.mutmut]`).

mutmut runs the tests in `mutants/`, which holds `source_paths` and `also_copy` alone
(https://mutmut.readthedocs.io, "also_copy"). A test that reads or imports a file the list leaves
out fails to collect there, and the run stops at it: main's run 47545082713 (2026-12-05) failed
every job on `.gitleaks.toml`, with `reauth_schwab.py` and `.python-version` behind it. This makes
the copy the same way and collects the same selection, so a pull request that adds such a read
fails here, not on the next Saturday's run.

A `--deselect` that names no test is ignored by pytest without a word: #1525 renamed a test the
list kept out of mutmut's runs (its profiler counts calls mutmut's trampoline renames), and the
next run failed on it. Each one must name a test that exists.
"""

from __future__ import annotations

import ast
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

pytestmark = pytest.mark.rail

ROOT = Path(__file__).resolve().parents[1]
MUTMUT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["mutmut"]


def test_every_selected_test_collects_in_mutmuts_copy(tmp_path: Path) -> None:
    """Copy what mutmut copies, then collect the selection there: no collection error."""
    for name in [*MUTMUT["source_paths"], *MUTMUT["also_copy"]]:
        if (ROOT / name).is_dir():
            shutil.copytree(
                ROOT / name, tmp_path / name, ignore=shutil.ignore_patterns("__pycache__")
            )
        else:
            shutil.copy2(ROOT / name, tmp_path / name)
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-p",
            "no:cacheprovider",
            *MUTMUT["pytest_add_cli_args_test_selection"],
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    errors = [line for line in run.stdout.splitlines() if line.startswith("ERROR ")]
    assert run.returncode == 0, errors or run.stdout[-2000:] + run.stderr[-2000:]


def test_every_deselected_test_exists() -> None:
    """Each `--deselect=<file>::<test>` of the selection names a test function in that file."""
    stale = []
    for arg in MUTMUT["pytest_add_cli_args_test_selection"]:
        if arg.startswith("--deselect="):
            path, _, name = arg.removeprefix("--deselect=").partition("::")
            tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
            if name not in {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}:
                stale.append(arg)
    assert not stale, stale
