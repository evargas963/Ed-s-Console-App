# temp directories stand in for a relocated runtime root.
"""Runtime state is rooted in `runtime_layout`, not the source files.

docs/ARCHITECTURE.md "Runtime state is not source". The controls of an environment variable
drive the real modules through a subprocess with it set and unset, so each starts from its own
environment.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from runtime_layout import _default_runtime_root

pytestmark = pytest.mark.rail

REPO = Path(__file__).resolve().parent.parent


def _python(script: str, env: dict) -> subprocess.CompletedProcess:
    """Run `script` in a Python of its own in the checkout, with `env`; return its run."""
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(REPO),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_linked_worktree_metadata_failure_refuses_local_runtime(tmp_path: Path) -> None:
    """The module's own file in a linked checkout whose .git marker cannot be followed."""
    linked = tmp_path / "linked" / "checkout"
    linked.mkdir(parents=True)
    (linked / "runtime_layout.py").write_bytes((REPO / "runtime_layout.py").read_bytes())
    base = {k: v for k, v in os.environ.items() if k != "ED_RUNTIME_ROOT"}

    def default_root() -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-c", "import runtime_layout; runtime_layout._default_runtime_root()"],
            cwd=str(linked),
            env=base,
            capture_output=True,
            text=True,
            timeout=60,
        )

    (linked / ".git").write_text("not-a-gitdir", encoding="utf-8")
    assert "cannot resolve canonical runtime root" in default_root().stderr

    # a marker naming a worktree folder git cannot use (no HEAD, no commondir): git refuses it
    gitdir = tmp_path / "primary" / ".git" / "worktrees" / "linked"
    gitdir.mkdir(parents=True)
    (linked / ".git").write_text(f"gitdir: {gitdir}", encoding="utf-8")
    assert "git rev-parse --git-common-dir answered" in default_root().stderr


def test_a_linked_worktree_resolves_to_its_primary_checkout(tmp_path: Path) -> None:
    """A real Git repository with a linked worktree (git worktree add), as this machine's are.

    A standalone checkout is its own runtime root; a linked worktree's is its primary checkout,
    as git names it; a linked worktree whose .git marker names a folder git cannot use is
    refused with git's answer. With ED_RUNTIME_ROOT unset, this checkout's runtime root is the
    one worked out here.
    """
    primary, linked = tmp_path / "primary", tmp_path / "linked"

    def git(*args: str) -> None:
        subprocess.run(["git", *args], check=True, capture_output=True, text=True, timeout=60)

    git("init", "-q", str(primary))
    who = ("-c", "user.name=test", "-c", "user.email=test@example.invalid")
    git("-C", str(primary), *who, "commit", "-q", "--allow-empty", "-m", "first")
    git("-C", str(primary), "worktree", "add", "-q", str(linked))
    assert _default_runtime_root(primary) == primary, "a standalone checkout is its own"
    assert _default_runtime_root(linked).resolve() == primary.resolve(), "a linked one, its primary"
    broken = tmp_path / "broken"  # git makes a worktree's own .git marker read-only on Windows
    broken.mkdir()
    (broken / ".git").write_text(f"gitdir: {tmp_path / 'nowhere'}", encoding="utf-8")
    with pytest.raises(RuntimeError, match="git rev-parse --git-common-dir answered"):
        _default_runtime_root(broken)
    env = {k: v for k, v in os.environ.items() if k != "ED_RUNTIME_ROOT"}
    unset = _python("import runtime_layout; print(runtime_layout.runtime_root())", env)
    assert unset.returncode == 0, unset.stderr
    assert Path(unset.stdout.strip().splitlines()[-1]) == _default_runtime_root()


def test_a_named_runtime_root_never_works_out_the_default(tmp_path):
    """ED_RUNTIME_ROOT set: the checkout's own root is not resolved (it was, on every call).

    The module's own file in a checkout whose .git marker is broken: with the variable set, its
    runtime is the one named; without it, the broken marker is refused as before.
    """
    checkout, runtime = tmp_path / "checkout", tmp_path / "runtime"
    checkout.mkdir()
    (checkout / "runtime_layout.py").write_bytes((REPO / "runtime_layout.py").read_bytes())
    (checkout / ".git").write_text("not-a-gitdir", encoding="utf-8")
    read = "import runtime_layout; print(runtime_layout.runtime_root())"

    def root(**env):
        base = {k: v for k, v in os.environ.items() if k != "ED_RUNTIME_ROOT"}
        return subprocess.run(
            [sys.executable, "-c", read],
            cwd=str(checkout),
            env={**base, **env},
            capture_output=True,
            text=True,
            timeout=60,
        )

    named = root(ED_RUNTIME_ROOT=str(runtime))
    assert named.returncode == 0, named.stderr
    assert named.stdout.strip() == str(runtime.resolve())
    unnamed = root()
    assert unnamed.returncode != 0
    assert "cannot resolve canonical runtime root" in unnamed.stderr


def test_runtime_root_cannot_be_a_linked_worktree(tmp_path):
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / ".git").write_text("gitdir: ../primary/.git/worktrees/linked", encoding="utf-8")
    for runtime_root in (linked, linked / "runtime"):
        env = dict(os.environ)
        env["ED_RUNTIME_ROOT"] = str(runtime_root)
        result = subprocess.run(
            [sys.executable, "-c", "import runtime_layout; runtime_layout.runtime_root()"],
            cwd=str(REPO),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode != 0
        assert "cannot select a linked source worktree" in result.stderr


def test_a_runtime_root_set_after_the_imports_places_the_token_and_the_databases(tmp_path):
    """The token and the database follow ED_RUNTIME_ROOT as it is when they are asked for.

    Not as it was when their modules were imported: an entry point that loads `.env` after its
    imports gets `.env`'s runtime.
    """
    sandbox = tmp_path / "runtime"
    script = f"""
import json, os
import config, db_authority, runtime_layout
os.environ["ED_RUNTIME_ROOT"] = {str(sandbox)!r}
print(json.dumps([
    str(runtime_layout.runtime_root()),
    config.token_path(),
    str(db_authority.canonical_db_path()),
]))
"""
    env = {k: v for k, v in os.environ.items() if k not in ("ED_RUNTIME_ROOT", "SCHWAB_TOKEN_PATH")}
    result = _python(script, env)
    assert result.returncode == 0, result.stderr
    root, token, db = json.loads(result.stdout.strip().splitlines()[-1])
    assert Path(root) == sandbox.resolve()
    assert Path(token) == sandbox.resolve() / "schwab_token.json"
    assert Path(db).parent == sandbox.resolve() / "data"
    assert Path(db).name == "ed.db"


def _pytest_path_probe(worker: str | None) -> dict:
    script = r"""
import json, runpy, shutil
state = runpy.run_path("tests/conftest.py")
import db_authority, runtime_layout
payload = {
    "db": str(db_authority.canonical_db_path()),
    "runtime": str(runtime_layout.runtime_root()),
    "worker": __import__("os").environ.get("PYTEST_XDIST_WORKER"),
}
print(json.dumps(payload))
shutil.rmtree(runtime_layout.runtime_root(), ignore_errors=True)
"""
    env = dict(os.environ)
    env.pop("ED_RUNTIME_ROOT", None)
    if worker is None:
        env.pop("PYTEST_XDIST_WORKER", None)
    else:
        env["PYTEST_XDIST_WORKER"] = worker
    result = _python(script, env)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_serial_pytest_runs_get_distinct_temporary_databases():
    first = _pytest_path_probe(None)
    second = _pytest_path_probe(None)
    assert first["db"] != second["db"]
    assert Path(first["db"]).parent == Path(first["runtime"]) / "data"
    assert Path(second["db"]).parent == Path(second["runtime"]) / "data"
    assert not Path(first["db"]).is_relative_to(_default_runtime_root().resolve())
    assert not Path(second["db"]).is_relative_to(_default_runtime_root().resolve())


def test_xdist_workers_get_distinct_temporary_databases():
    first = _pytest_path_probe("gw0")
    second = _pytest_path_probe("gw1")
    assert first["db"] != second["db"]
    assert first["worker"] == "gw0"
    assert second["worker"] == "gw1"
