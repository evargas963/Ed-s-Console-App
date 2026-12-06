"""The one-way locks, on real git repositories and the repository's own rules."""

from __future__ import annotations

import gzip
import json
import shutil
import subprocess
import sys
import sysconfig
import tomllib
from collections import Counter
from pathlib import Path

import pytest
import yaml

from tests.shared_helpers import write
from tools import check_locks

pytestmark = pytest.mark.rail

ROOT = Path(__file__).resolve().parent.parent
#: the repository's pyright settings, the one table of its pyproject.toml the locks read
PYRIGHT = tomllib.loads((ROOT / check_locks.TYPES).read_text(encoding="utf-8"))["tool"]["pyright"]


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=repo, check=True
    )


def _repo(tmp_path: Path) -> Path:
    """Make a repository on main with the locks' rules, pyright's, one module and one work row."""
    repo = tmp_path / "repo"
    repo.mkdir()
    shutil.copy(ROOT / check_locks.RULES, repo)
    # pyright's table alone: coverage's (`relative_files`, `source`) would steer the measure of
    # every Python process a test starts in the repository, and name its files from there
    table = "".join(f"{key} = {json.dumps(value)}\n" for key, value in PYRIGHT.items())
    (repo / check_locks.TYPES).write_text(f"[tool.pyright]\n{table}", encoding="utf-8")
    (repo / "ACTIVE_PROGRAM.md").write_text("- ONE (NEXT): an item\n", encoding="utf-8")
    (repo / "product.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _commit(repo)
    _git(repo, "checkout", "-q", "-b", "change")
    return repo


def _commit(repo: Path) -> None:
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "x", "--no-verify", "--allow-empty")


def _refused(repo: Path) -> str:
    _commit(repo)
    return "\n".join(check_locks.judge(repo, "main"))


def _types(repo: Path) -> dict:
    return tomllib.loads((repo / check_locks.TYPES).read_text(encoding="utf-8"))["tool"]["pyright"]


def _merged(repo: Path) -> None:
    """Make what the change holds the base, as a merge to main does."""
    _commit(repo)
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-verify", "change")
    _git(repo, "checkout", "-q", "change")


def test_a_finding_at_zero_is_refused_and_a_line_or_a_work_item_more_is_not(tmp_path):
    repo = _repo(tmp_path)
    write(repo, "product.py", "VALUE = 1\nOTHER = print('x')\n")
    write(repo, "ACTIVE_PROGRAM.md", "- ONE (NEXT): an item\n- TWO (QUEUED): an item\n- P-1 x\n")
    refused = _refused(repo)
    assert "lines of product code" not in refused
    assert "open work items" not in refused
    assert "ruff T201: 0 -> 1" in refused


def test_compressed_data_adds_no_lines(tmp_path):
    """A gzip file is data: its bytes split at a newline byte are no lines of code."""
    repo = _repo(tmp_path)
    rules = (repo / check_locks.RULES).read_text(encoding="utf-8")
    before = check_locks.counts(repo, rules, _types(repo))
    (repo / "tests").mkdir()
    (repo / "tests" / "capture.json.gz").write_bytes(gzip.compress(b'{"a": 1}\n' * 5000))
    _commit(repo)
    after = check_locks.counts(repo, rules, _types(repo))
    assert (after["lines of tests"], after["bytes of tests"]) == (
        before["lines of tests"],
        before["bytes of tests"],
    )


def test_every_item_of_the_work_list_is_counted_and_a_detail_under_one_is_not(tmp_path):
    repo = _repo(tmp_path)
    write(
        repo,
        "ACTIVE_PROGRAM.md",
        "# Work\n\nOne line per item.\n\n- ONE (NEXT): an item\n- STAND-INS (QUEUED; also P-1): x\n"
        "  - a detail of it\n- RESEARCH: still designed\n",
    )
    _commit(repo)
    rules = (repo / check_locks.RULES).read_text(encoding="utf-8")
    assert check_locks.counts(repo, rules, _types(repo))["open work items"] == 3


def test_only_size_may_rise_above_zero():
    for name in (
        "lines of tests",
        "bytes of product code",
        "open work items",
    ):
        assert check_locks.rises(Counter({name: 5}), Counter({name: 6})) == []
    for name in (
        "ruff D205",
        "banned in tests: `sqlite3` is banned: Only the Recorder uses a database.",
        "banned in server.py: `sqlite3` is banned",
        "banned in tests: `websockets` is banned: Only Feed talks to Schwab.",
        "format suppressions",
        "type-check suppressions",
        "patching lines in tests",
        "pyright errors in tests",
        "ruff BLE001",
    ):
        assert check_locks.rises(Counter({name: 5}), Counter({name: 6})) == [f"{name}: 5 -> 6"]


def test_a_change_that_only_removes_passes(tmp_path):
    repo = _repo(tmp_path)
    write(repo, "ACTIVE_PROGRAM.md", "")
    assert _refused(repo) == ""


def test_no_comment_hides_a_finding(tmp_path):
    repo = _repo(tmp_path)
    write(repo, "a.py", "# ruff: noqa\nX = print(1)\n")
    write(repo, "b.py", "# ruff: disable[T201]\nX = print(1)\n")
    write(repo, "c.py", "X = print(1)  # noqa\n")
    assert "ruff T201: 0 -> 3" in _refused(repo)


def test_no_ignore_file_or_excluded_folder_hides_a_finding(tmp_path):
    repo = _repo(tmp_path)
    write(repo, ".ignore", "*.py\n")
    write(repo, "dist/a.py", "X = print(1)\n")
    assert "ruff T201: 0 -> 1" in _refused(repo)


@pytest.mark.parametrize(
    "name",
    [
        "windows.pyw",
        "book.ipynb",
        "upper.PY",
        "compiled.pyc",
        "native.pyd",
        "native.abi3.so",
        "two.dots.py",
        ".hidden.py",
        "not-a-name/__init__.py",
        "orphans/a.py",
    ],
)
def test_a_file_outside_the_import_contracts_is_refused(tmp_path, name):
    repo = _repo(tmp_path)
    write(repo, name, "#!/usr/bin/env python\nVALUE = 1\n")
    refused = _refused(repo)
    assert "files outside the import contracts: 0 -> 1" in refused


def test_a_module_in_a_package_is_inside_them(tmp_path):
    repo = _repo(tmp_path)
    write(repo, "part/__init__.py", "")
    write(repo, "part/inner/__init__.py", "")
    write(repo, "part/inner/module.py", "VALUE = 1\n")
    write(repo, "root_module.py", "VALUE = 1\n")
    assert _refused(repo) == ""


def test_a_type_stub_python_never_loads_is_not_counted(tmp_path):
    """A `.pyi` is read by type checkers alone.

    No loader of Python's takes it (importlib.machinery.all_suffixes), so it imports nothing
    when the program runs.
    """
    repo = _repo(tmp_path)
    write(repo, "typings/lib/__init__.pyi", "VALUE: int\n")
    write(repo, "typings/lib/Part.PYI", "VALUE: int\n")
    assert _refused(repo) == ""


def test_a_file_named_ruff_in_the_change_does_not_answer_for_ruff(tmp_path):
    repo = _repo(tmp_path)
    write(repo, "ruff.py", "print('[]')\n")
    assert "ruff T201: 0 -> 1" in _refused(repo)


def test_a_new_kind_of_file_and_a_foreign_name_are_counted(tmp_path, capsys):
    repo = _repo(tmp_path)
    write(repo, "módulo.py", "VALUE = 1\n")
    write(repo, "script.cmd", "echo hi\n")
    _refused(repo)
    reported = capsys.readouterr().out
    before, after = reported.split("bytes of product code: ")[1].split("\n")[0].split(" -> ")
    assert int(after) - int(before) == len("VALUE = 1\necho hi\n")


def test_a_banned_name_in_a_new_module_is_not_bought_by_removing_it_elsewhere(tmp_path):
    repo = _repo(tmp_path)
    write(repo, "product.py", "import sqlite3\n\nVALUE = sqlite3\n")
    _merged(repo)
    (repo / "product.py").unlink()
    write(repo, "other.py", "import sqlite3\n\nVALUE = sqlite3\n")
    refused = _refused(repo)
    assert "banned in other.py" in refused
    assert "Only the Recorder uses a database" in refused


def test_pyright_errors_may_not_rise_and_none_starts_in_the_product(tmp_path):
    """INDUCED: hardening's pyright read no test (`':!:tests/'`); every tracked file is counted."""
    repo = _repo(tmp_path)
    write(repo, "tests/test_x.py", "X: int = 'x'\n")
    _merged(repo)
    write(repo, "tests/test_y.py", "Y: str = 1\n")
    write(repo, "product.py", "VALUE: int = 'x'\n")
    refused = _refused(repo)
    assert "pyright errors in tests: 1 -> 2" in refused
    assert "pyright errors in product code: 0 -> 1" in refused
    write(repo, "tests/test_x.py", "X: int = 1\n")
    (repo / "tests" / "test_y.py").unlink()
    write(repo, "product.py", "VALUE = 1\n")
    assert _refused(repo) == ""


def test_no_setting_or_comment_of_the_change_hides_a_type_error(tmp_path):
    """The base's pyright settings judge the head, and each comment that hides an error counts."""
    repo = _repo(tmp_path)
    write(repo, "pyrightconfig.json", '{"typeCheckingMode": "off", "exclude": ["tests"]}\n')
    write(repo, "tests/test_x.py", "X: int = 'x'\n")
    write(
        repo,
        "tests/test_z.py",
        "Z: int = 'x'  # type: ignore\n# pyright: basic\nT = '# type: ignore'\n"
        "# pyright: reportAssignmentType=false\n# pyright: strict, reportCallIssue=warning\n"
        "# pyright: reportUnusedImport=error\n",
    )
    refused = _refused(repo)
    assert "pyright errors in tests: 0 -> 1" in refused
    assert "type-check suppressions: 0 -> 4" in refused


def test_no_module_of_the_change_runs_inside_the_judge(tmp_path):
    """A head's own `pyright.py` is data to the judge: the installed pyright reads it, never runs.

    INDUCED: `python -m pyright` in the head's folder put that folder first on the module path, so
    the head's file ran in place of pyright, free to rewrite the base's tools before they judge.
    """
    repo = _repo(tmp_path)
    write(repo, "pyright.py", 'open("ran", "w", encoding="utf-8").write("the head ran")\n')
    assert _refused(repo) == ""
    assert not (repo / "ran").exists()


def test_a_change_that_adds_a_library_is_read_with_the_packages_it_pins(tmp_path):
    """A change's imports are read from the packages it pins, as files: none of them runs.

    INDUCED: a head that imports a package the judge's own Python does not hold. Read with the
    judge's packages alone its import is unknown and the change is refused, whatever it pins
    (#1654: 0 -> 276 for adding one library). Read with the folder its pins were unpacked into it
    passes, a type error against the library is still refused, and the folder's start-up file,
    which a Python started there would run, is never run.
    """
    repo, held = _repo(tmp_path), tmp_path / "libraries"
    site = Path(sysconfig.get_path("purelib", vars={"base": str(held)})).relative_to(held)
    write(held, f"{site.as_posix()}/newly_pinned/__init__.py", "VALUE: int = 1\n")
    write(held, f"{site.as_posix()}/newly_pinned/py.typed", "")
    ran = tmp_path / "ran"
    write(
        held, f"{site.as_posix()}/ran.pth", f"import pathlib; pathlib.Path({str(ran)!r}).touch()\n"
    )
    write(repo, "product.py", "from newly_pinned import VALUE\n\nHELD = VALUE\n")
    assert "pyright errors in product code: 0 -> " in _refused(repo)
    assert check_locks.judge(repo, "main", str(held)) == []
    write(repo, "product.py", "from newly_pinned import VALUE\n\nHELD: str = VALUE\n")
    _commit(repo)
    assert check_locks.judge(repo, "main", str(held)) == ["pyright errors in product code: 0 -> 1"]
    assert not ran.exists()


def test_the_judge_unpacks_the_changes_pins_and_runs_none_of_them():
    """`locks` unpacks the head's pinned wheels into a folder and hands it to the judge.

    By hash and as wheels alone (no build step of a package runs), into a folder no Python is
    started from.
    """
    text = (ROOT / ".github/workflows/locks.yml").read_text(encoding="utf-8")
    steps = yaml.safe_load(text)["jobs"]["locks"]["steps"]
    # each command on one line: a trailing backslash joins a command's lines
    runs = " ".join(" ".join(s["run"].replace("\\\n", " ").split()) for s in steps if "run" in s)
    assert (
        "pip install --quiet --require-hashes --only-binary :all: --no-compile --target"
        ' "$libraries/lib/python$minor/site-packages" -r requirements.txt -r requirements-dev.txt'
    ) in runs
    assert '../judge/tools/check_locks.py --base "$base" --head-libraries "$libraries"' in runs
    assert runs.count("$libraries") == 2, "the folder is unpacked into and read, nothing else"


def test_a_patch_in_a_test_is_refused(tmp_path):
    repo = _repo(tmp_path)
    write(repo, "tests/test_x.py", "def test_x(m):\n    m.MonkeyPatch()\n")
    assert "patching lines in tests: 0 -> 1" in _refused(repo)


def test_a_folder_in_another_case_is_the_same_folder(tmp_path):
    repo = _repo(tmp_path)
    write(repo, "Tests/test_y.py", "def test_y(m):\n    m.MonkeyPatch()\n")
    write(repo, "Tools/y.py", "VALUE = 1\n")
    refused = _refused(repo)
    assert "lines of tests" in refused
    assert "lines of tools" in refused
    assert "patching lines in tests: 0 -> 1" in refused


def test_a_file_named_as_an_option_is_not_read_as_one(tmp_path):
    repo = _repo(tmp_path)
    write(repo, "--config=lint.ignore=['ALL']#.py", "X = print(1)\n")
    assert "ruff T201: 0 -> 1" in _refused(repo)


def test_a_format_suppression_is_refused(tmp_path):
    repo = _repo(tmp_path)
    write(
        repo, "product.py", "VALUE = [1, 2]  # fmt: skip\n# isort: skip_file\n# ruff: isort: off\n"
    )
    assert "format suppressions: 0 -> 3" in _refused(repo)


def test_a_change_s_own_settings_lift_no_rule_and_no_layout(tmp_path):
    """INDUCED: the change deselects ASYNC and quotes in its own style in its own pyproject.toml.

    hardening ran ruff and `ruff format` under the change's own settings, so both passed there,
    and no rule the locks counted saw either.
    """
    repo = _repo(tmp_path)
    settings = (repo / check_locks.TYPES).read_text(encoding="utf-8")
    loosened = (
        '[tool.ruff.format]\nquote-style = "single"\n\n[tool.ruff.lint]\nignore = ["ASYNC"]\n'
    )
    write(repo, check_locks.TYPES, f"{settings}\n{loosened}")
    write(
        repo,
        "product.py",
        "import time\n\nVALUE = 'x'\n\n\nasync def wait():\n    time.sleep(1)\n",
    )
    refused = _refused(repo)
    assert "ruff ASYNC251: 0 -> 1" in refused
    assert "files ruff format would change: 0 -> 1" in refused
    write(repo, check_locks.TYPES, settings)
    write(repo, "product.py", "VALUE = 1\n")
    assert _refused(repo) == ""


def test_every_other_checker_a_change_could_loosen_runs_from_the_base():
    """These ran in hardening under the change's own settings, ignore files and inline disables.

    Each runs in locks, the base's checker with the base's settings named outright.
    """
    workflows = ROOT / ".github" / "workflows"
    hardening = (workflows / "hardening.yml").read_text(encoding="utf-8").lower()
    for checker in ("ruff", "pyright", "one_reader", "eslint", "stylelint", "html-validate"):
        assert checker not in hardening, checker
    assert "prettier" not in hardening and "gitleaks" not in hardening
    job = yaml.safe_load((workflows / "locks.yml").read_text(encoding="utf-8"))["jobs"]["locks"]
    runs = " ".join(" ".join(step["run"].split()) for step in job["steps"] if "run" in step)
    for settings in (
        "../judge/tools/check_locks.py --base",  # ruff, `ruff format` and pyright
        "../judge/tools/check_one_reader.py --base",
        "eslint.js --config ../judge/tools/census/eslint.config.mjs --no-inline-config",
        "--config ../judge/tools/census/stylelint.config.json --config-basedir"
        " ../judge/tools/census --ignore-path ../judge/.stylelintignore --ignore-disables",
        '--config "$GITHUB_WORKSPACE/judge/tools/census/htmlvalidate.config.json"',
        "--check --config ../judge/.prettierrc.json --no-editorconfig --ignore-path"
        " ../judge/.prettierignore",
        "--config ../judge/.gitleaks.toml --gitleaks-ignore-path ../judge",
        "--ignore-gitleaks-allow",
    ):
        assert settings in runs, settings
    html = json.loads((ROOT / "tools/census/htmlvalidate.config.json").read_text(encoding="utf-8"))
    assert html["root"] is True, "no .htmlvalidate.json of the change is read beside it"


def test_loading_code_from_a_data_file_is_refused(tmp_path):
    repo = _repo(tmp_path)
    write(repo, "product.py", "import importlib.util\n\nVALUE = importlib.util\n")
    assert "No code runs from a data file" in _refused(repo)


def test_a_refused_change_exits_3_and_a_clean_one_0(tmp_path):
    repo = _repo(tmp_path)
    tool = [sys.executable, str(ROOT / "tools" / "check_locks.py"), "--base", "main"]
    assert subprocess.run(tool, cwd=repo, capture_output=True, check=False).returncode == 0
    write(repo, "product.py", "VALUE = 1\nOTHER = print(2)\n")
    _commit(repo)
    assert subprocess.run(tool, cwd=repo, capture_output=True, check=False).returncode == 3
