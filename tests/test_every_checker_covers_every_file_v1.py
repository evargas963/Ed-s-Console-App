"""Every checker reads every file of its kind the repository tracks (AGENTS.md: repo wide).

Each checker's own settings are read, and the commands the workflows and hooks run it with, and
none may leave out a file the repository tracks. Left out by design, as each tool's own documents
do: what the repository did not write (a virtual environment, `node_modules`, vendored code under
`static/vendor`, compiled `__pycache__`, npm's `package-lock.json`) and what it records rather than
writes (`data/`, and the captured Schwab data under `tests/fixtures/`, kept byte for byte), none of
which git tracks but the vendored library, the lockfiles and the captures; and the tests in
coverage's `omit`, since coverage.py measures the code the tests run, not the tests.
"""

from __future__ import annotations

import fnmatch
import json
import re
import subprocess
import tomllib
from pathlib import Path, PurePosixPath

import pytest
import yaml

pytestmark = pytest.mark.rail

ROOT = Path(__file__).resolve().parent.parent
TRACKED = subprocess.run(
    ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True
).stdout.split()
#: the one tracked path no checker reads: a library the repository keeps as it came
VENDORED = "static/vendor/**"
#: coverage leaves the tests out of the measure of the code they run
COVERAGE_OMITS_THE_TESTS = "tests/*"
PYTHON = (".py", ".pyi")
#: what a command may leave out: the vendored library, the captures and npm's lockfiles
COMMANDS_LEAVE_OUT = {VENDORED, "tests/fixtures/**", "**/package-lock.json"}
#: a path a command leaves out, quoted: git's pathspec exclusion, or a glob's leading `!`
LEFT_OUT = re.compile(r"""["'](?::!:?|:\^|:\(exclude\)|!)([^"']+)["']""")


def _listed(table: dict, *keys: str) -> list[str]:
    """Every path `table` lists under `keys`, a key it does not hold listing none."""
    found: list[str] = []
    for key in (k for k in keys if k in table):
        value = table[key]
        found += value.split() if isinstance(value, str) else value
    return found


def _globbed(pattern: str, path: str) -> bool:
    """Whether a checker's glob leaves `path` out: a bare name anywhere, a folder and all in it."""
    p = PurePosixPath(path)
    if "/" not in pattern and "*" not in pattern:
        return pattern in p.parts
    pattern = pattern.removeprefix("./").rstrip("/")
    return p.full_match(pattern) or p.full_match(f"{pattern}/**")


def _coverage_omits(pattern: str, path: str) -> bool:
    """coverage.py's match: a pattern not opening with a wildcard is taken from the root."""
    return fnmatch.fnmatch(f"/{path}", pattern if pattern.startswith("*") else f"/{pattern}")


def _searched(pattern: str, path: str) -> bool:
    """Return whether gitleaks' and pre-commit's match holds: a regular expression in the path."""
    return re.search(pattern, path) is not None


def _eslint_ignores(text: str) -> list[str]:
    """Return the paths ESLint's flat config leaves out everywhere: an object of `ignores` alone."""
    return [
        word
        for block in re.findall(r"\{\s*ignores:\s*\[([^\]]*)\]\s*\}", text)
        for word in re.findall(r"""["']([^"']+)["']""", block)
    ]


def _settings() -> list:
    """Each checker by name: the files it reads, what its settings leave out, and how they match."""
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]
    locks = tomllib.loads((ROOT / "locks.ruff.toml").read_text(encoding="utf-8"))
    census = ROOT / "tools" / "census"
    eslint = (census / "eslint.config.mjs").read_text(encoding="utf-8")
    stylelint = json.loads((census / "stylelint.config.json").read_text(encoding="utf-8"))
    html = json.loads((census / "htmlvalidate.config.json").read_text(encoding="utf-8"))
    yamllint = yaml.safe_load((census / "yamllint.config.yml").read_text(encoding="utf-8"))
    gitleaks = tomllib.loads((ROOT / ".gitleaks.toml").read_text(encoding="utf-8"))
    pre_commit = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    hooks = [pre_commit, *(h for repo in pre_commit["repos"] for h in repo["hooks"])]
    omitted = [p for p in pyproject["coverage"]["run"]["omit"] if p != COVERAGE_OMITS_THE_TESTS]
    excludes = ("exclude", "extend-exclude")
    return [
        pytest.param(PYTHON, _listed(pyproject["ruff"], *excludes), _globbed, id="ruff"),
        pytest.param(PYTHON, _listed(locks, *excludes), _globbed, id="ruff, locks.ruff.toml"),
        pytest.param(PYTHON, _listed(pyproject["pyright"], "exclude"), _globbed, id="pyright"),
        pytest.param((".py",), omitted, _coverage_omits, id="coverage"),
        pytest.param((".js", ".mjs", ".cjs"), _eslint_ignores(eslint), _globbed, id="ESLint"),
        pytest.param((".css",), _listed(stylelint, "ignoreFiles"), _globbed, id="Stylelint"),
        pytest.param((".html",), _listed(html, "exclude"), _globbed, id="html-validate"),
        pytest.param((".yml", ".yaml"), _listed(yamllint, "ignore"), _globbed, id="yamllint"),
        pytest.param(
            ("",),
            [p for a in gitleaks["allowlists"] for p in _listed(a, "paths")],
            _searched,
            id="gitleaks",
        ),
        pytest.param(
            ("",),
            [p for h in hooks for p in _listed(h, "exclude", "files")],
            _searched,
            id="pre-commit",
        ),
    ]


@pytest.mark.parametrize(("kinds", "left_out", "matches"), _settings())
def test_no_checker_leaves_out_a_file_the_repository_tracks(kinds, left_out, matches):
    """INDUCED on main 2e2e6c675: pyright's `exclude` left out every file of tests/ and tools/."""
    mine = [f for f in TRACKED if f.endswith(kinds) and not PurePosixPath(f).full_match(VENDORED)]
    assert mine, "the checker reads files the repository tracks"
    unread = {p: [f for f in mine if matches(p, f)] for p in left_out}
    assert {p: files[:3] for p, files in unread.items() if files} == {}


def test_each_reader_finds_what_its_settings_leave_out():
    """A reader that found nothing would pass every file: each finds its third-party exclusions."""
    found = {p.id: p.values[1] for p in _settings()}
    assert ".venv" in found["ruff"]
    assert "**/node_modules" in found["pyright"]
    assert "*/node_modules/*" in found["coverage"]
    assert "**/static/vendor/**" in found["ESLint"]
    assert "__pycache__" in found["gitleaks"]


def test_no_command_a_workflow_or_hook_runs_leaves_out_a_file():
    """INDUCED on 1691d910d: hardening ran pyright on `git ls-files ... ':!:tests/'`."""
    files = [*(ROOT / ".github" / "workflows").glob("*.yml"), ROOT / ".pre-commit-config.yaml"]
    found = {p for f in files for p in LEFT_OUT.findall(f.read_text(encoding="utf-8"))}
    assert found == COMMANDS_LEAVE_OUT


def test_coverage_leaves_out_only_the_tests_and_measures_every_other_file():
    """The one omission the module names is the tests', and coverage's source is the root."""
    run = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]
    assert COVERAGE_OMITS_THE_TESTS in run["coverage"]["run"]["omit"]
    assert run["coverage"]["run"]["source"] == ["."]
