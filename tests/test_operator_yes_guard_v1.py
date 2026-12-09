"""tools/operator_yes_guard.py (CLAUDE.md rule 5).

A start or a clean stop of the daemon or the console passes outside market hours and when no
program answers, and in market hours only for a live fault named on the command line (docs/
decisions.md 2026-12-01); killing the daemon, the console or launch.py is refused,
whatever its flags; a stop of any other process passes; a stop of the machine asks; a merge, and
every other action, a change to a test included, passes. Judged on real payloads and through the
hook chain the settings run.

STAND-INS: python processes whose command lines carry the daemon's module, the console's app and
launch.py (the guard reads command lines, as of production), and a copy of the system's own wait
program under a name of its own, so a stop by name reaches it alone.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import psutil
import pytest

import runtime_layout
import time_et
from tests.shared_helpers import end_tree, serving_health
from tools import operator_yes_guard as guard

pytestmark = pytest.mark.rail

REPO = Path(__file__).resolve().parent.parent
EXISTING = "tests/test_check_end_to_end_v1.py"  # a test that is on origin/main


def _edit(path: str) -> dict:
    return {
        "tool_name": "Edit",
        "tool_input": {"file_path": path, "old_string": "a", "new_string": "b"},
    }


def _shell(cmd: str, tool: str = "Bash") -> dict:
    return {"tool_name": tool, "tool_input": {"command": cmd}, "cwd": str(REPO)}


def _chain(payload: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "tools/hook_chain.py", "tools/operator_yes_guard.py"],
        cwd=REPO,
        input=json.dumps(payload),
        capture_output=True,
        text=True,
    )


def _stand_in(*marks: str, exe: str = sys.executable, cwd: Path | None = None) -> subprocess.Popen:
    """Start a sleeping process whose command line carries `marks`, running in `cwd`.

    `cwd` is production's checkout by default, as the daemon and the console run.
    """
    return subprocess.Popen(
        [exe, "-c", "import time; time.sleep(600)", *marks],
        cwd=cwd or runtime_layout.runtime_root(),
    )


#: the image name of a process of no production: a stop by a name the machine also runs under
#: another user, whose command line cannot be read, is put to the operator, so a test names its own
JOB = "ed_no_prod_job"


def _named_job(folder: Path) -> subprocess.Popen:
    """Start a copy of a system program named JOB, returned once it runs under that name.

    Windows names a process as it creates it: a copy of ping waits. Linux names it only after
    closing the exec pipe Popen returns on (fs/exec.c: close-on-exec, then the new name), so a
    read at once can see the parent's name: a copy of cat runs, and its echo of a line, which
    only the new program can give, comes after its name is set.
    """
    windows = sys.platform == "win32"
    image = folder / (JOB + (".exe" if windows else ""))
    system_program = shutil.which("ping" if windows else "cat")
    assert system_program is not None, "the system's own program is on PATH"
    shutil.copy(system_program, image)
    if windows:
        wait = ["-n", "600", "127.0.0.1"]
        return subprocess.Popen([str(image), *wait], stdout=subprocess.DEVNULL, cwd=folder)
    job = subprocess.Popen([str(image)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd=folder)
    assert job.stdin is not None and job.stdout is not None
    job.stdin.write(b"named\n")
    job.stdin.flush()
    assert job.stdout.readline() == b"named\n", "the copy runs as JOB"
    return job


@pytest.fixture(scope="module")
def procs(tmp_path_factory):
    """Run the stand-ins: the daemon, the console, launch.py, and three more.

    A process of no production, a test console in another checkout (as Playwright's in a
    worktree), and JOB, which a stop by name reaches alone.
    """
    running: dict[str, subprocess.Popen] = {}
    try:
        running["daemon"] = _stand_in("-m", "app.market_data.schwab.streaming.capture_main")
        running["console"] = _stand_in("-m", "uvicorn", "server:app")
        running["launch"] = _stand_in("launch.py")
        running["other"] = _stand_in("some_research_job")
        running["worktree_console"] = _stand_in(
            "-m", "uvicorn", "server:app", cwd=tmp_path_factory.mktemp("worktree")
        )
        running["job"] = _named_job(tmp_path_factory.mktemp("job"))
        assert psutil.Process(running["job"].pid).name().removesuffix(".exe") == JOB
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        if pythonw.exists():
            running["daemon_w"] = _stand_in(
                "-m", "app.market_data.schwab.streaming.capture_main", exe=str(pythonw)
            )
        yield {name: p.pid for name, p in running.items()}
    finally:
        for p in running.values():
            end_tree(p)


def _decide(cmd: str, tool: str = "Bash") -> str:
    return guard.decide(_shell(cmd, tool))[0]


STARTS_AND_CLEAN_STOPS = [
    "start_ed_console.cmd",
    ".\\start_capture_daemon.cmd",
    '& "C:\\x\\start_ed_console.cmd"',
    '& "C:\\x\\start_ed_console.bat"',
    "cmd /c start_ed_console.cmd",
    ".venv\\Scripts\\python.exe launch.py",
    "python launch.py stop",
    "py launch.py",
    "py -m uvicorn server:app",
    "python -m uvicorn server:app --port 8000",
    "pythonw -m app.market_data.schwab.streaming.capture_main",
    'Start-Process -FilePath "cmd.exe" '
    "-ArgumentList '/c','start','\"Ed Console\"','\"C:\\x\\start_ed_console.cmd\"'",
    'powershell -NoProfile -Command "cmd /c start_ed_console.cmd"',
    "Invoke-Item .\\start_ed_console.cmd",
    "ii launch.py",
    "explorer.exe start_ed_console.cmd",
    'iex "cmd /c start_capture_daemon.cmd"',
    "Start-Job { & .\\start_ed_console.cmd }",
    'wmic process call create "cmd /c C:\\x\\start_ed_console.cmd"',
    "[System.Diagnostics.Process]::Start('C:\\x\\start_ed_console.cmd')",
    "schtasks /run /tn EdConsole",
]


@pytest.mark.parametrize("cmd", STARTS_AND_CLEAN_STOPS)
def test_a_start_or_clean_stop_passes_at_any_hour(cmd):
    """With no program answering (the tests' port), a start or clean stop passes; no clock read."""
    assert guard.decide(_shell(cmd)) == (guard.PASS, []), cmd


#: the guard in a process of its own: its answer to each command (argv) by one shell tool
_PROBE = (
    "import json, sys\n"
    "from tools.operator_yes_guard import decide\n"
    "tool = sys.argv[1]\n"
    "print(json.dumps([decide({'tool_name': tool, 'tool_input': {'command': c}})[0] "
    "for c in sys.argv[2:]]))\n"
)
#: a named task, whose contents the guard cannot read, is not judged a start
IN_HOURS = [c for c in STARTS_AND_CLEAN_STOPS if not c.startswith("schtasks")]
#: commands that only name a launcher, or name a production module in a test's filter
ONLY_NAMED = [
    "git diff launch.py",
    "Get-Content .\\start_ed_console.cmd",
    "python -m pytest tests/test_launch_v1.py -k uvicorn",
]
LIVE_FAULT = "  # live fault: the Desk shows no prices since 10:02"


def _answers(port: int, commands: list[str], tool: str) -> list[str]:
    """Return the guard's answer to each command, run against the program on `port`."""
    run = subprocess.run(
        [sys.executable, "-c", _PROBE, tool, *commands],
        cwd=REPO,
        env={**os.environ, "ED_CONSOLE_PORT": str(port)},
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(run.stdout)


@pytest.mark.parametrize("tool", ["PowerShell", "Bash"])
@pytest.mark.parametrize(
    ("market_hours", "status"),
    [(True, 200), (None, 200), (True, 500)],
    ids=["in", "unknown", "500"],
)
def test_in_market_hours_production_is_not_started_or_stopped_but_for_a_live_fault(
    market_hours, status, tool
):
    """docs/decisions.md 2026-12-01: no restart in market hours, but for a fault on his screen.

    While the running program's /api/health says market hours, cannot say (no /markets answer
    held), or answers an error page, every start and clean stop is refused, and passes once the
    command names the live fault. A command that only names a launcher passes. INDUCED: a
    stand-in program.
    """
    with serving_health(time_et.RTH, status, market_hours=market_hours) as port:
        assert _answers(port, IN_HOURS, tool) == [guard.DENY] * len(IN_HOURS)
        faults = [c + LIVE_FAULT for c in IN_HOURS]
        assert _answers(port, faults, tool) == [guard.PASS] * len(IN_HOURS)
        assert _answers(port, ONLY_NAMED, tool) == [guard.PASS] * len(ONLY_NAMED)


@pytest.mark.parametrize(
    ("session", "fields"),
    [(time_et.CLOSED, {"market_hours": False}), (None, {}), (time_et.RTH, {})],
    ids=["outside hours", "not running", "from before the key"],
)
def test_outside_market_hours_or_with_no_program_production_starts_and_stops(session, fields):
    """After the close, before the open, with nothing answering (a program that is down).

    And a program from before `market_hours`, which says nothing of the hours, never that it cannot
    say: the deploy that brings the key stops and starts it.
    """
    with serving_health(session, **fields) as port:
        assert _answers(port, IN_HOURS, "PowerShell") == [guard.PASS] * len(IN_HOURS)


KILLS = [
    "Stop-Process -Id {pid}",
    "Stop-Process -Id {pid} -Force",
    "Stop-Process {pid}",
    "spps -Id {pid}",
    "kill {pid}",
    "kill -9 {pid}",
    "taskkill /PID {pid}",
    "taskkill /PID {pid} /F",
    "tskill {pid}",
    "pskill {pid}",
    "(Get-Process -Id {pid}).Kill()",
    "wmic process where processid={pid} delete",
    "wmic process where processid={pid} call terminate",
    'Get-CimInstance Win32_Process -Filter "ProcessId={pid}" '
    "| Invoke-CimMethod -MethodName Terminate",
    'Get-CimInstance Win32_Process -Filter "ProcessId={pid}" | Remove-CimInstance',
    "Stop-Process -Id 4194300,{pid} -Force",
]


@pytest.mark.parametrize("target", ["daemon", "console", "launch"])
@pytest.mark.parametrize("kill", KILLS)
def test_killing_the_daemon_the_console_or_launch_py_is_refused_at_any_hour(kill, target, procs):
    assert _decide(kill.format(pid=procs[target])) == guard.DENY


@pytest.mark.parametrize("kill", KILLS)
def test_killing_a_process_of_no_production_passes(kill, procs):
    assert _decide(kill.format(pid=procs["other"])) == guard.PASS
    assert _decide(kill.format(pid=procs["worktree_console"])) == guard.PASS
    assert _decide(kill.format(pid=4194300)) == guard.PASS  # no such process


@pytest.mark.parametrize(
    "cmd",
    [
        "taskkill /IM python.exe /F",
        "taskkill /IM python.exe",
        "Stop-Process -Name python",
        "Stop-Process -Name python -Force",
        "Get-Process python* | Stop-Process",
        "Get-Process python* | Stop-Process -Force",
        "tskill python",
        "wmic process where name='python.exe' delete",
        "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | Remove-CimInstance",
        "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like "
        "'*streaming.capture*' } | Stop-Process",
        # a target held in a variable, or a stop inside a script block
        "$ids = Get-CimInstance Win32_Process -Filter \"Name like 'python%'\" | Where-Object "
        "{ $_.CommandLine -like '*streaming.capture*' } | Select-Object -ExpandProperty "
        "ProcessId; Stop-Process -Id $ids -Force",
        "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'uvicorn' } | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }",
        "$p = Get-CimInstance Win32_Process -Filter \"Name like 'python%'\"; "
        "Stop-Process -Id $p.ProcessId -Force",
        # INDUCED: repo-review H4, passing on main 2026-11-30: taskkill's filter names the image
        'taskkill /F /FI "IMAGENAME eq python.exe"',
        "taskkill /FI 'IMAGENAME eq python.exe' /F",
    ],
)
@pytest.mark.usefixtures("procs")
def test_killing_the_python_image_with_production_in_it_is_refused(cmd):
    assert _decide(cmd) == guard.DENY


@pytest.mark.parametrize(
    "cmd",
    [
        "taskkill /F /PID $pid",
        "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'pytest' } | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }",
    ],
)
@pytest.mark.usefixtures("procs")
def test_a_kill_whose_targets_are_chosen_when_it_runs_asks_while_production_runs(cmd):
    """Its targets cannot be read before it runs: it may reach the daemon or the console."""
    assert _decide(cmd) == guard.ASK


@pytest.mark.usefixtures("procs")
def test_a_kill_inside_a_merge_is_judged_as_a_kill_too():
    """Every check runs on every statement and the strictest answer wins."""
    hidden = "gh pr merge 5 --subject (Get-Process python).Kill()"
    assert guard.decide(_shell(hidden, "PowerShell"))[0] == guard.DENY
    later = "gh pr merge 5 --subject $p.Kill()"
    answer, reasons = guard.decide(_shell(later, "PowerShell"))
    assert answer == guard.ASK and len(reasons) == 1, reasons
    text = 'gh pr merge 5 --subject="fix p.Kill() call"'  # text, read as a kill: the safe side
    assert guard.decide(_shell(text)) == (
        guard.ASK,
        [
            "stops processes chosen only when it runs while the daemon or the console runs "
            "(CLAUDE.md rule 5: production)",
        ],
    )
    for run in (
        'gh pr merge 5 --subject="$((Get-Process python).Kill())"',  # PowerShell runs "$( )"
        'echo a"$((Get-Process python).Kill())"',
        "gh pr merge 5 --subject=\"'$((Get-Process python).Kill())'\"",
        "echo a\"'$((Get-Process python).Kill())'\"",
        'gh pr merge 5 --subject=$(("$x")+(Get-Process python).Kill()+"y")',
    ):
        assert guard.decide(_shell(run, "PowerShell"))[0] == guard.DENY, run


@pytest.mark.usefixtures("procs")
def test_a_kill_names_every_ask_reason_that_applies():
    """A target whose command line cannot be read and one chosen when it runs: both reasons."""
    unreadable = 4 if os.name == "nt" else 1  # the System process; init
    answer, reasons = guard.decide(_shell(f"Stop-Process -Id {unreadable} -Name $n", "PowerShell"))
    assert answer == guard.ASK and len(reasons) == 2, reasons


def test_killing_the_pythonw_image_with_the_daemon_in_it_is_refused(procs):
    if "daemon_w" not in procs:
        pytest.skip("no pythonw beside this Python (pythonw exists on Windows only)")
    for cmd in (
        "taskkill /IM pythonw.exe /F",
        "Stop-Process -Name pythonw",
        "Get-Process pythonw | Stop-Process",
    ):
        assert _decide(cmd) == guard.DENY, cmd


@pytest.mark.parametrize(
    "cmd, answer",
    [
        ("Stop-Computer", guard.ASK),
        ("Restart-Computer -Force", guard.ASK),
        ("shutdown /r /t 0", guard.ASK),
        ("gh pr merge 445 --merge", guard.PASS),
        ("gh api -X PUT repos/o/r/pulls/445/merge", guard.PASS),
        ("git push -q -u origin fix/some-branch", guard.PASS),
    ],
)
def test_the_machine_a_merge_and_a_push(cmd, answer):
    assert _decide(cmd) == answer


@pytest.mark.parametrize(
    "cmd, tool",
    [
        ("gh -R evargas963/Ed-s-Console-App pr merge 515", "Bash"),  # options before merge
        ("gh pr -R o/r merge 5 --squash", "Bash"),
        ("gh api -X PUT repos/o/r/pulls/5/merge", "Bash"),  # API PUT through gh api
        (
            'gh api graphql -f query=\'mutation { mergePullRequest(input: {pullRequestId: "PR_x"}) '
            "{ clientMutationId } }'",
            "Bash",
        ),  # GraphQL through gh api
        (
            "curl -X PUT -H 'Accept: application/vnd.github+json' https://api.github.com/repos/o/r/pulls/5/merge",
            "Bash",
        ),
        (
            "curl -X POST https://api.github.com/graphql "
            '-d \'{"query":"mutation { mergePullRequest(input: '
            '{pullRequestId: \\"PR_x\\"}) { clientMutationId } }"}\'',
            "Bash",
        ),
        (
            "Invoke-RestMethod -Method Post -Uri https://api.github.com/graphql "
            '-Body \'{"query":"mutation '
            '{ mergePullRequest(input: {pullRequestId: \\"PR_x\\"}) { clientMutationId } }"}\'',
            "PowerShell",
        ),
        (
            "Invoke-RestMethod -Method Put -Uri https://api.github.com/repos/o/r/pulls/5/merge",
            "PowerShell",
        ),
        ('bash -c "gh pr merge 5"', "Bash"),  # wrapped in a shell
        ('bash -lc "gh pr merge 5"', "Bash"),
        ('cmd /c "gh pr merge 5"', "Bash"),
        ('pwsh -c "gh pr merge 5 --merge"', "PowerShell"),
        ("cmd /c gh pr merge 5", "Bash"),  # unquoted payload
        ("pwsh -c gh pr merge 5", "PowerShell"),
        ('/usr/bin/bash -c "gh pr merge 5"', "Bash"),  # a shell named by path
        (
            "gh api graphql -f query='\nmutation {\n"
            '  mergePullRequest(input: {pullRequestId: "PR_x"}) '
            "{ clientMutationId }\n}'",
            "Bash",
        ),  # a multi-line query
        ("gh api -X PUT repos/o/r/pulls/$PR/merge", "Bash"),  # the number in a variable
        (
            "gh api graphql -f query='mutation { "
            'enablePullRequestAutoMerge(input: {pullRequestId: "PR_x"}) '
            "{ clientMutationId } }'",
            "Bash",
        ),  # merges once checks pass
        (
            "gh api graphql -f query='mutation { "
            'mergeBranch(input: {repositoryId: "R_x", base: "main", '
            'head: "x"}) { clientMutationId } }\'',
            "Bash",
        ),  # a branch merge
        ("gh api -X POST repos/o/r/merges -f base=main -f head=x", "Bash"),  # the REST branch merge
        (
            "curl -X POST https://api.github.com/repos/o/r/merges "
            '-d \'{"base":"main","head":"x"}\'',
            "Bash",
        ),
        ("(( ($(gh pr merge 5)) > 0 ))", "Bash"),  # inside ( ) in bash arithmetic
    ],
)
def test_every_merge_route_goes_ahead_without_a_question(cmd, tool):
    """A merge does not wait on the operator (AGENTS.md, Working).

    Branch protection's green CI decides.
    """
    assert _decide(cmd, tool) == guard.PASS, cmd


@pytest.mark.parametrize(
    "cmd",
    [
        "gh pr view 515",
        "gh pr checks 515",
        "gh -R o/r pr list",
        "curl -s https://api.github.com/repos/o/r/pulls/5",
        'bash -c "gh pr view 5"',
        'git commit -m "asks for eval gh pr merge 5"',
    ],
)
def test_reading_a_pull_request_passes(cmd):
    assert _decide(cmd) == guard.PASS, cmd


def test_the_test_changed_below_is_on_main():
    assert (
        subprocess.run(["git", "cat-file", "-e", f"origin/main:{EXISTING}"], cwd=REPO).returncode
        == 0
    )


@pytest.mark.parametrize(
    "payload",
    [
        _edit(str(REPO / EXISTING)),
        {"tool_name": "Write", "tool_input": {"file_path": str(REPO / EXISTING), "content": "x"}},
        _shell(f"rm {EXISTING}"),
        _shell(f"git rm -q {EXISTING}"),
        _shell(f"echo x > {EXISTING}"),
        _shell(f"Remove-Item {EXISTING}", "PowerShell"),
        _edit(str(REPO / "server.py")),
        _shell(f"python -m pytest {EXISTING} -q"),
        _shell(
            "Get-CimInstance Win32_Process "
            "| Where-Object { $_.CommandLine -like '*streaming.capture*' }",
            "PowerShell",
        ),
        _shell("gh pr view 445 --json state"),
        _shell("git add launch.py tests/test_launch_v1.py"),
        _shell("python -m ruff check launch.py"),
        # commands that only name a launcher or a process, as reads, diffs and searches do
        _shell("Get-Content start_capture_daemon.cmd, start_ed_console.cmd", "PowerShell"),
        _shell(
            "git -C ..\\wt diff origin/main...HEAD -- app start_capture_daemon.cmd stream_spine.py"
        ),
        _shell('git grep -n -E "start_capture_daemon|uvicorn server:app|restart" -- .'),
        _shell("Select-String -Path logs\\ed_server.log -Pattern 'uvicorn restart'", "PowerShell"),
        _shell(
            'powershell -NoProfile -Command "Get-CimInstance Win32_Process '
            "| Where-Object { $_.CommandLine "
            "-like '*streaming.capture*' }\""
        ),
        _shell("file start_capture_daemon.cmd && grep -c x start_capture_daemon.cmd"),
        _shell(
            '"--- any python/uvicorn"; '
            "Get-Process | Where-Object { $_.ProcessName -match 'python' }",
            "PowerShell",
        ),
        _shell('grep -rn "stop.set()\\|\\"op\\"\\|taskkill" start_capture_daemon.cmd launch.py'),
        _shell(
            "git commit -q -F - @'\nstart_ed_console.cmd runs it again after a fast-forward\n'@",
            "PowerShell",
        ),
        # looking at processes, and stopping or opening something that is not production
        _shell("Get-Process python* | Select-Object Id, CPU", "PowerShell"),
        _shell("Get-Process -Id 18692", "PowerShell"),
        _shell(f"Stop-Process -Name {JOB}", "PowerShell"),
        _shell(f"taskkill /IM {JOB}.exe"),
        _shell("wmic process where name='python.exe' get processid,commandline"),
        _shell("ii .\\docs\\DATA_FLOW.md", "PowerShell"),
        _shell("explorer.exe .", "PowerShell"),
        _shell("schtasks /query /fo LIST"),
        _shell("git log --oneline --grep kill"),
        # a merge named only as data: loop strings, a heredoc body
        _shell('for c in "gh pr merge 427 --merge"; do echo "$c"; done'),
        _shell("python - <<'EOF'\nprint('gh pr merge 1')\nEOF"),
    ],
)
@pytest.mark.usefixtures("procs")
def test_everything_else_passes_at_any_hour(payload):
    assert guard.decide(payload) == (guard.PASS, [])


def test_the_hook_chain_answers_ask_refuses_and_passes_ordinary_work():
    """The real wiring: .claude/settings.json runs hook_chain with this guard.

    An action that needs a yes gets Claude Code's "ask" on stdout, a refused one exit 2 with the
    reason, other actions nothing.
    """
    settings = json.loads((REPO / ".claude" / "settings.json").read_text(encoding="utf-8"))
    commands = [h["command"] for e in settings["hooks"]["PreToolUse"] for h in e["hooks"]]
    assert all("tools/operator_yes_guard.py" in c for c in commands)
    r = _chain(_shell("shutdown /r /t 0"))
    out = json.loads(r.stdout)["hookSpecificOutput"]
    assert r.returncode == 0 and out["permissionDecision"] == "ask"
    assert "stops or restarts the machine" in out["permissionDecisionReason"]
    refused = _chain(
        _shell(
            "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'uvicorn' } | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }",
            "PowerShell",
        )
    )
    assert refused.returncode == 2 and "kills the daemon" in refused.stderr
    quiet = _chain(_edit(str(REPO / EXISTING)))
    assert quiet.returncode == 0 and quiet.stdout == ""
