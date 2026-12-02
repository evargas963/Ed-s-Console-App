"""One exact Python and one exact Node.js, written once, run by CI and by production alike.

`.python-version` and `.node-version` at the root each hold one exact version. Every setup step of
every workflow and action reads them (setup-python's `python-version-file`, setup-node's
`node-version-file`) and none names a version of its own; each tool that reads a Python line
(ruff's target, pyright's, uv's compile of the pins) reads the pin's. The interpreter running this
suite is the pinned one, as /api/build reports it: in CI the runner's, here production's `.venv`.
So is the `node` on the PATH. A move to a new patch or line is one edit of a pin file, made in CI
first (docs/SOURCES.md python-version-status, nodejs-release-schedule).
"""

from __future__ import annotations

import re
import shutil
import sqlite3
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

import server as srv

pytestmark = pytest.mark.rail

REPO = Path(__file__).resolve().parents[1]
PINS = {n: (REPO / n).read_text(encoding="utf-8") for n in (".python-version", ".node-version")}
PYTHON_PIN = PINS[".python-version"].strip()
NODE_PIN = PINS[".node-version"].strip()
PYTHON_LINE = ".".join(PYTHON_PIN.split(".")[:2])


def _steps(node: object):
    """Yield every step of a workflow or action file: each mapping that names an action it uses."""
    if isinstance(node, dict):
        if "uses" in node:
            yield node
        for value in node.values():
            yield from _steps(value)
    elif isinstance(node, list):
        for value in node:
            yield from _steps(value)


def test_each_pin_file_holds_one_exact_version():
    """major.minor.micro on one line: a line ("3.13") or a range floats to whatever is newest."""
    for name, text in PINS.items():
        assert re.fullmatch(r"\d+\.\d+\.\d+\n", text), (name, text)


def test_the_python_the_program_runs_is_the_pinned_one():
    """/api/build reports the process's Python, and it is the one `.python-version` pins."""
    client = TestClient(srv.app, base_url="http://127.0.0.1")
    assert client.get("/api/build").json()["python_version"] == PYTHON_PIN


def test_the_sqlite_python_loads_is_the_one_the_set_up_pins():
    """The suite runs on production's SQLite, never the runner image's own (#1619).

    Ubuntu 24.04's 3.45.1 has no PRAGMA optimize 0x10000, so the writer's analysis at its open
    counted nothing there; the set-up step loads sqlite.org's 3.54.1, as production's Python does.
    """
    action = yaml.safe_load(
        (REPO / ".github" / "actions" / "set-up-tools" / "action.yml").read_text(encoding="utf-8")
    )
    (step,) = [s for s in action["runs"]["steps"] if s.get("name") == "Set up SQLite"]
    assert sqlite3.sqlite_version == step["env"]["SQLITE"]


def test_the_node_on_the_path_is_the_pinned_one():
    node = shutil.which("node")
    assert node, "no node on the PATH"
    ran = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=30.0)
    assert ran.stdout.strip() == f"v{NODE_PIN}"


def test_every_setup_step_takes_its_version_from_the_pin_files():
    """setup-python reads `.python-version`, setup-node `.node-version`; no step names a version."""
    files = sorted((REPO / ".github").rglob("*.yml"))
    assert files
    taken = {"python": 0, "node": 0}
    for path in files:
        for step in _steps(yaml.safe_load(path.read_text(encoding="utf-8"))):
            for tool in taken:
                if str(step["uses"]).startswith(f"actions/setup-{tool}@"):
                    pin = str(step["with"][f"{tool}-version-file"])
                    assert pin.endswith(f".{tool}-version"), (path, step)
                    taken[tool] += 1
                if "with" in step:
                    assert f"{tool}-version" not in step["with"], (path, step)
    assert all(taken.values()), taken


def test_every_job_that_runs_python_sets_up_the_pinned_one_first():
    """A job's `python` is the pinned one, never the runner image's own, which moves with it."""
    for path in sorted((REPO / ".github" / "workflows").glob("*.yml")):
        for job, spec in yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"].items():
            set_up = False
            for step in spec["steps"]:
                uses = str(step["uses"]) if "uses" in step else ""
                set_up |= uses.startswith("actions/setup-python@")
                set_up |= uses.endswith("/.github/actions/set-up-tools")
                if "run" in step and re.search(r"\bpython3?\b", step["run"]):
                    assert set_up, (path.name, job, step["run"][:80])


def test_every_tool_that_reads_a_python_line_reads_the_pinned_one():
    """The pin's line is ruff's and pyright's target and uv's for every requirement file."""
    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    locks = tomllib.loads((REPO / "locks.ruff.toml").read_text(encoding="utf-8"))
    target = "py" + PYTHON_LINE.replace(".", "")
    assert project["tool"]["ruff"]["target-version"] == target
    assert locks["target-version"] == target
    assert project["tool"]["pyright"]["pythonVersion"] == PYTHON_LINE
    compiled = [*REPO.glob("requirements*.txt"), *REPO.glob("tools/*/requirements.txt")]
    assert compiled
    line = re.compile(rf"--python-version {re.escape(PYTHON_LINE)}(\s|$)")
    for path in compiled:
        header = path.read_text(encoding="utf-8").split("\n", 3)[1]
        assert line.search(header), (path, header)


def test_every_requirement_file_is_compiled_from_its_in():
    """Each `.txt` pins every requirement its `.in` names, at a version the `.in` allows.

    AGENTS.md rule 18: uv compiles each requirement file from its `.in`, the command at its top. A
    `.in` changed without the `.txt` compiled again leaves a package uninstalled or at another
    version.
    """
    compiled = [*REPO.glob("requirements*.txt"), *REPO.glob("tools/*/requirements.txt")]
    for txt in compiled:
        command = re.search(r"uv pip compile (\S+)", txt.read_text(encoding="utf-8"))
        assert command, f"{txt} names the .in it is compiled from"
        source = txt.parent / command.group(1)
        pinned = {
            canonicalize_name(m.group(1)): Version(m.group(2))
            for m in re.finditer(
                r"^([\w.-]+)(?:\[[^\]]*\])?==([\w.]+)", txt.read_text("utf-8"), re.M
            )
        }
        for ln in source.read_text(encoding="utf-8").splitlines():
            if ln.strip() and not ln.lstrip().startswith(("#", "-")):
                wanted = Requirement(ln.split("#")[0].strip())
                name = canonicalize_name(wanted.name)
                assert name in pinned, f"{source.name} names {name}, which {txt.name} does not pin"
                assert pinned[name] in wanted.specifier, (txt.name, name, str(pinned[name]))
