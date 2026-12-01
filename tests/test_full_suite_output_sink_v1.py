"""The full-suite command never blocks on the caller's terminal pipe.

scripts/run-pytest-full.mjs (and the Playwright step in scripts/run-playwright-e2e.mjs) give the
child file descriptors on a log file, never the terminal, and echo only a bounded tail. One test
drives it with a reader that never drains and proves the child still completes; the others
check, with an ordinary reader, that the exit code is exact, the log is kept and the terminal
output is bounded.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

import psutil
import pytest

from tests.shared_helpers import end_processes, end_tree, until

pytestmark = pytest.mark.rail

ROOT = Path(__file__).resolve().parent.parent
log = logging.getLogger(__name__)
RUNNER = ROOT / "scripts" / "run-pytest-full.mjs"
NODE = shutil.which("node")

#: Enough child output to overflow any OS pipe buffer (Windows anonymous pipes and Linux
#: pipes are both well under 1 MiB) so a non-draining reader is guaranteed to block a
#: writer that talks to the pipe directly.
_NOISY_LINES = 20_000
_NOISY_LINE = "x" * 100

#: Per-process runtime selectors exported by tests/conftest.py at import; a nested pytest
#: owns its own runtime root and never reads this session's (see _child_env).
_OUTER_SESSION_RUNTIME_SELECTORS = frozenset({"ED_RUNTIME_ROOT"})


def _child_env(log_dir: Path) -> dict[str, str]:
    """Return the env for the nested run: this suite's own pytest/xdist variables must not leak in.

    The runner's log goes to a private directory, never the checkout's logs/.

    The runtime selector tests/conftest.py exports (ED_RUNTIME_ROOT) is dropped too, for the
    same reason the conftest states: every pytest process owns a fresh runtime root; the nested
    run must never read or write this session's.
    """
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("PYTEST_") and k not in _OUTER_SESSION_RUNTIME_SELECTORS
    }
    env["ED_TEST_LOG_DIR"] = str(log_dir)
    return env


def _noisy_test_file(tmp_path: Path) -> Path:
    p = tmp_path / "test_rc535_noisy.py"
    p.write_text(
        "import sys\n"
        "def test_noisy():\n"
        f"    for _ in range({_NOISY_LINES}):\n"
        f"        sys.stdout.write({_NOISY_LINE!r} + '\\n')\n",
        encoding="utf-8",
    )
    return p


def _runner_cmd(*pytest_args: str, rootdir: Path) -> list[str]:
    """`rootdir` pins pytest's rootdir to the directory that holds the target file.

    Otherwise, with the target under %TEMP% and cwd at the repo, pytest takes their common
    ancestor as rootdir and walks %TEMP%, where other xdist workers create and delete their
    runtime roots.
    """
    assert NODE, "node is required (the canonical runner is a Node script)"
    return [
        NODE,
        str(RUNNER),
        *pytest_args,
        "--rootdir",
        str(rootdir),
        "-n",
        "0",
        "-p",
        "no:cacheprovider",
    ]


def _spawn_with_non_draining_reader(cmd: list[str], env: dict[str, str]) -> subprocess.Popen:
    """Start `cmd` with stdout+stderr on ONE pipe that nobody ever reads."""
    return subprocess.Popen(
        cmd,
        cwd=str(ROOT),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )


def test_stopping_the_runner_stops_what_it_started_and_one_already_ended_raises_nothing():
    """The timeout path's cleanup: a parent whose child sleeps leaves nothing running once stopped.

    A runner that has already exited is stopped without an error.
    """
    sleeper = (
        "import subprocess, sys, time; "
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); time.sleep(60)"
    )
    proc = subprocess.Popen([sys.executable, "-c", sleeper])
    try:
        started = asyncio.run(until(lambda: psutil.Process(proc.pid).children(recursive=True)))
        assert started, "the parent started no child"
    finally:
        end_tree(proc)
    psutil.wait_procs(started, timeout=10)
    assert [p.pid for p in started if p.is_running() and p.status() != psutil.STATUS_ZOMBIE] == []
    ended = subprocess.Popen([sys.executable, "-c", "pass"])
    ended.wait(timeout=30)
    end_tree(ended)


#: the interpreter itself, never a virtual environment's launcher, which runs its interpreter in a
#: job that ends every process under the launcher when it is killed (measured on this machine)
_BASE_PYTHON = str(
    Path(sys.base_prefix) / ("python.exe" if sys.platform == "win32" else "bin/python3")
)
#: a parent with a child of its own, which outlives the parent's kill (a killed process's children
#: run on, on Windows and POSIX alike); it says so once the child is made, as a kill while the
#: child is still being made ends that child too
_LEAVER = (
    "import subprocess, sys, time\n"
    "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
    "print('started', flush=True)\n"
    "time.sleep(60)\n"
)


def _leaver() -> subprocess.Popen[str]:
    return subprocess.Popen([_BASE_PYTHON, "-c", _LEAVER], stdout=subprocess.PIPE, text=True)


def _tree_of(proc: subprocess.Popen[str]) -> list[psutil.Process]:
    """Return the processes under `proc` once it says its child is made."""
    assert proc.stdout is not None and proc.stdout.readline() == "started\n", "no child made"
    return psutil.Process(proc.pid).children(recursive=True)


def test_a_process_under_the_one_a_test_started_is_ended_though_it_outlives_that_ones_kill():
    """INDUCED: a child that outlives its parent's kill, as the yes-guard's stand-ins did theirs.

    The first process's kill alone leaves the processes under it running; end_tree, which every
    test's teardown runs, ends them all.
    """
    left: list[psutil.Process] = []
    with _leaver() as alone:
        try:
            left = _tree_of(alone)
            alone.kill()
            alone.wait(timeout=30)
            assert [p for p in left if p.is_running()], "the induced child did not outlive the kill"
        finally:
            end_tree(alone)
            end_processes(left)  # the induced survivors, which its kill alone left running
            psutil.wait_procs(left, timeout=30)
    with _leaver() as whole:
        try:
            tree = _tree_of(whole)
        finally:
            end_tree(whole)
    assert tree, "the parent made no child"
    assert [p.pid for p in tree if p.is_running() and p.status() != psutil.STATUS_ZOMBIE] == []


def test_runner_completes_when_the_terminal_reader_never_drains(tmp_path):
    noisy = _noisy_test_file(tmp_path)
    env = _child_env(tmp_path / "logs")
    proc = _spawn_with_non_draining_reader(_runner_cmd(str(noisy), "-s", rootdir=tmp_path), env)
    try:
        rc = proc.wait(timeout=180)  # completes without the reader ever recovering
    except subprocess.TimeoutExpired:
        end_tree(proc)
        raise AssertionError(
            "the canonical runner froze behind a non-draining terminal reader"
        ) from None
    assert rc == 0, f"runner exit code {rc}"
    log = tmp_path / "logs" / "test_pytest_last.log"
    assert log.is_file(), "the full pytest output was not written to the log file"
    text = log.read_text(encoding="utf-8", errors="replace")
    assert "1 passed" in text
    assert text.count(_NOISY_LINE) == _NOISY_LINES, "the child's output was not fully captured"


def test_failure_exit_code_is_exact_and_the_log_is_retained(tmp_path):
    failing = tmp_path / "test_rc535_fails.py"
    failing.write_text(
        "def test_boom():\n    assert 1 == 2, 'deliberate RC-535 failure'\n", encoding="utf-8"
    )
    r = subprocess.run(
        _runner_cmd(str(failing), rootdir=tmp_path),
        cwd=str(ROOT),
        env=_child_env(tmp_path / "logs"),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert r.returncode == 1, f"expected pytest's exit code 1, got {r.returncode}\n{r.stdout}"
    log = (tmp_path / "logs" / "test_pytest_last.log").read_text(encoding="utf-8", errors="replace")
    assert "deliberate RC-535 failure" in log and "1 failed" in log
    # bounded terminal echo: the tail, not the stream — and the failure is visible in it.
    # The bound is BYTES: Windows anonymous pipes hold 4 KiB, and the whole `test:all`
    # footprint (npm banner + E2E step + this step) must fit so a dead reader cannot hold
    # the exit code hostage.
    assert "1 failed" in r.stdout and "exit code 1" in r.stdout
    assert len(r.stdout.encode("utf-8")) <= 2300, (
        f"terminal output is not bounded: {len(r.stdout.encode('utf-8'))} bytes"
    )


def test_the_alone_tests_run_after_the_workers_with_none_beside_them_and_either_part_fails_it(
    tmp_path,
):
    """The runner runs the suite as CI does (.github/workflows/pytest.yml).

    Every test but those marked `alone` goes in the first part, then each `alone` test (a limit
    on the wall clock) in a second part with none beside it, each part with its own log. A
    failure in either part fails the run.
    """
    target = tmp_path / "test_rc_parts.py"
    alone = "import pytest\n@pytest.mark.alone\ndef test_with_none_beside_it():\n    assert {}\n"
    runs = {}
    for name, result in (("passes", "True"), ("fails", "False")):
        target.write_text(
            f"def test_with_the_workers():\n    pass\n{alone.format(result)}", encoding="utf-8"
        )
        r = subprocess.run(
            _runner_cmd(str(target), "-v", rootdir=tmp_path),
            cwd=str(ROOT),
            env=_child_env(tmp_path / name),
            capture_output=True,
            text=True,
            timeout=180,
        )
        logs = [
            (tmp_path / name / log).read_text(encoding="utf-8", errors="replace")
            for log in ("test_pytest_last.log", "test_pytest_alone_last.log")
        ]
        runs[name] = (r.returncode, logs, len(r.stdout.encode("utf-8")))
    (passed, (workers, by_itself), size) = runs["passes"]
    assert passed == 0
    assert "test_with_the_workers PASSED" in workers and "test_with_none_beside_it" not in workers
    assert (
        "test_with_none_beside_it PASSED" in by_itself and "test_with_the_workers" not in by_itself
    )
    assert size <= 2300, f"terminal output is not bounded: {size} bytes"
    (failed, (_, by_itself), _) = runs["fails"]
    assert failed == 1 and "test_with_none_beside_it FAILED" in by_itself


def test_success_is_visible_and_exit_code_zero(tmp_path):
    r = subprocess.run(
        _runner_cmd("tests/test_time_et_authority.py", rootdir=ROOT),
        cwd=str(ROOT),
        env=_child_env(tmp_path / "logs"),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert r.returncode == 0, r.stdout
    assert "passed" in r.stdout and "exit code 0" in r.stdout
    assert (tmp_path / "logs" / "test_pytest_last.log").is_file()


def test_forwarded_selection_arguments_reach_the_native_playwright_cli(tmp_path):
    """run-playwright-e2e.mjs spawns Playwright's own CLI with no shell.

    It spawns it with `runWithFileSink(..., shell: false)`, so the caller's selection arguments
    arrive as sent: arguments a shell would change (a space, an embedded double quote,
    `$(...)` and backtick substitution, a Windows `%VAR%`, and `;`, `|`, `&`) reach the child
    byte for byte, in order, each as its own argv entry.
    """
    marker = tmp_path / "argv_dump.json"
    log_path = tmp_path / "probe.log"
    dangerous_args = [
        "tests/e2e/some.spec.js",
        "-g",
        "shell structure",
        "failed additional-contracts request (RC-UI-3)",
        'a "quoted" name',
        "$(touch PWNED_POSIX)",
        "`touch PWNED_BACKTICK`",
        "%WINDIR%",
        "a;b|c&d",
        "a^b",
    ]
    # The child just dumps the argv it actually received (everything after the `--`
    # separator `node -e` uses to distinguish its own script from forwarded args) to a
    # file -- proving receipt without relying on runWithFileSink's own log-file plumbing.
    child_code = (
        "const fs = require('fs');"
        "fs.writeFileSync(process.env.ARGV_MARKER, JSON.stringify(process.argv.slice(1)));"
    )
    script = (
        "import(" + json.dumps(RUNNER.as_uri()) + ").then(m => {\n"
        "  const code = m.runWithFileSink(\n"
        "    'argv-probe', process.execPath,\n"
        "    ['-e', " + json.dumps(child_code) + ", '--', ..." + json.dumps(dangerous_args) + "],\n"
        "    { logPath: " + json.dumps(str(log_path)) + ", shell: false,\n"
        "      env: { ...process.env, ARGV_MARKER: " + json.dumps(str(marker)) + " } }\n"
        "  );\n"
        "  process.exit(code);\n"
        "});\n"
    )
    assert NODE, "node is required (the canonical runner is a Node script)"
    r = subprocess.run(
        [NODE, "-e", script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert marker.exists(), (
        "child process never ran / never received its ARGV_MARKER env var\n" + r.stdout + r.stderr
    )
    got = json.loads(marker.read_text(encoding="utf-8"))
    assert got == dangerous_args, (
        f"an argument was reinterpreted in transit: got {got!r}, expected {dangerous_args!r}"
    )
    # No POSIX command substitution actually ran (would prove a real shell reparsed
    # `$(touch ...)` / `` `touch ...` `` instead of forwarding it as an inert string).
    assert not (ROOT / "PWNED_POSIX").exists(), (
        "a shell executed $(...) inside a forwarded argument"
    )
    assert not (ROOT / "PWNED_BACKTICK").exists(), (
        "a shell executed a backtick substitution inside a forwarded argument"
    )


def test_a_failed_browser_run_echoes_why_each_test_failed(tmp_path):
    """A failed Playwright run's terminal output carries Playwright's numbered failure reports.

    Not only a 700-byte tail, so a CI log says why a test failed (2026-11-07: two CI failures,
    on #768 and #775, showed only the test's name). The relayed server lines stay in the log
    alone. The lines are a real failing run's, as Playwright and the console printed them.
    """
    log = tmp_path / "test_e2e_last.log"
    log.write_text(
        "\n".join(
            [
                "Running 208 tests using 8 workers",
                '[WebServer] INFO:     127.0.0.1:54003 - "GET /static/js/ed-core.js HTTP/1.1"'
                " 200 OK",
                "  1) tests\\e2e\\console-gamma-chain.spec.js:235:3 › D — Gamma Chain subview ›"
                " switching the expiry dropdown re-fetches and renders that expiry's own distinct"
                " contracts ",
                "    Error: locator.selectOption: Test timeout of 120000ms exceeded.",
                '[WebServer] INFO:     127.0.0.1:51145 - "GET /api/changes?ticker=QQQ HTTP/1.1"'
                " 200 OK",
                "  10 failed",
                "  199 passed (7.7m)",
            ]
        ),
        encoding="utf-8",
    )
    script = (
        "import("
        + json.dumps((ROOT / "scripts" / "run-playwright-e2e.mjs").as_uri())
        + ").then(m => m.printFailureReports("
        + json.dumps(str(log))
        + "));"
    )
    assert NODE, "node is required (the canonical runner is a Node script)"
    out = subprocess.run(
        [NODE, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout
    assert "1) tests\\e2e\\console-gamma-chain.spec.js:235:3" in out
    assert "Error: locator.selectOption: Test timeout of 120000ms exceeded." in out
    assert "10 failed" in out and "199 passed" in out
    assert "[WebServer]" not in out and "Running 208 tests" not in out
