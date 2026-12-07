"""The Mutation workflow's copy holds the whole repository (pyproject.toml `[tool.mutmut]`).

mutmut runs the tests in `mutants/`, which holds `source_paths` and `also_copy` alone
(https://mutmut.readthedocs.io, "also_copy"), and it passes over a listed path that does not exist
without a word (mutmut 3.8.1, `utils/file_utils.copy_also_copy_files`). A test that reads a file
the list leaves out fails there, and the run stops at the first: main's run 47545082713
(2026-12-05) failed every job on `.gitleaks.toml`, and behind it stood `reauth_schwab.py`,
`.python-version`, `schwab_token.json.example` and `.github/`, one a run. So the two lists
together are every tracked file and folder of the repository's top, no more and no fewer: a pull
request that adds one fails here, not on the next Saturday's run.

A `--deselect` that names no test is ignored by pytest without a word: #1525 renamed a test the
list kept out of mutmut's runs (its profiler counts calls mutmut's trampoline renames), and the
next run failed on it. Each one must name a test that exists.

A mutant's tests run in a process forked from one that has run no test (`process_isolation`,
`docs/SOURCES.md` mutmut-process-isolation). mutmut's default forks it from the process that ran
the suite, where the program's chain-pricing pool (`server.chain_pricing`, one thread) had started
its thread; a forked process holds the pool and no thread, so every test's setup waited its 120 s
on it and failed (`tests/conftest.py`), and mutmut counted a kill. Run 47655255680 (2026-12-06)
checked 1,742 mutants that way and tested none: each of its 882 "killed" took 120.1 to 120.5 s,
its 860 "timeout" were cut sooner by mutmut's own limit, and none survived.
"""

from __future__ import annotations

import ast
import tomllib
from pathlib import Path

import pytest

pytestmark = pytest.mark.rail

ROOT = Path(__file__).resolve().parents[1]
MUTMUT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["mutmut"]


def test_mutmuts_copy_is_every_tracked_file_and_folder(tracked_files: list[str]) -> None:
    """`source_paths` and `also_copy` name each tracked entry of the repository's top, once."""
    top = {name.split("/", 1)[0] + ("/" if "/" in name else "") for name in tracked_files}
    assert sorted([*MUTMUT["source_paths"], *MUTMUT["also_copy"]]) == sorted(top)


def test_a_mutants_process_is_forked_from_one_that_ran_no_test() -> None:
    """`process_isolation` is mutmut's `forkserver`: no mutant inherits a test run's threads."""
    assert MUTMUT.get("process_isolation") == "forkserver"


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
