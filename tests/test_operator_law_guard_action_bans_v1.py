# these tests INJECT banned shell / edit spellings to prove the
# action bans BLOCK and the sanctioned forms flow — that is their entire purpose.
"""Action-ban controls for tools/operator_law_guard.py.

Each banned action is refused and the sanctioned forms pass; the guard is wired for the edit
tools.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import psutil
import pytest
import yaml

import time_et
from tests.shared_helpers import serving_health
from tools.operator_law_guard import (
    _LOOK_BACK_DONE,
    _QUOTES_DONE,
    _STARTED,
    SECTIONS,
    _tests_beside_a_start,
    bash_violations,
    body_faults,
)
from tools.shell_parse import read

pytestmark = pytest.mark.rail

REPO = Path(__file__).resolve().parents[1]

LOCK = "disables a mechanical lock"


def test_the_locks_settings_are_the_operators():
    """Refuse a change the agent's sign-in could make, or a refused change could approve itself."""
    refused = "outside what the agent may run"
    repo = "repos/o/r"
    for cmd in (
        f"gh api -X POST {repo}/actions/runs/1/pending_deployments -f state=approved",
        f"gh api -XPOST {repo}/actions/runs/1/pending_deployments -fstate=approved",
        f"gh api {repo}/actions/runs/1/pending_deployments --input=x.json",
        f"gh api --method=PUT {repo}/environments/operator-locks --input x.json",
        f"gh api -X DELETE {repo}/branches/main/protection",
        f"gh api -XDELETE {repo}/branches/main/protection",
        f"gh api -X GET -X DELETE {repo}/branches/main/protection",
        f"gh api {repo}/rulesets -H 'X-HTTP-Method-Override: DELETE'",
        "gh api graphql -f query='mutation{approveDeployments(input:{}){clientMutationId}}'",
        "gh variable set OPERATOR_LOCKS --body approved",
        "gh -R o/r variable set OPERATOR_LOCKS --body approved",
        "gh secret set X",
        "gh ruleset list",
        "gh repo edit --default-branch x",
        "gh workflow disable locks",
        "gh extension install x",
        "gh auth login",
        "gh auth token",
        "gh auth status --show-token",
        "gh auth refresh -s admin:org",
        "gh pr merge 5 --admin",
        "gh pr merge 5 --merge --admin=true",
        "git status && gh pr merge 5 --merge --admin",
        "gh.exe variable set X",
        "gh alias set --shell k 'taskkill /F /IM python.exe'",
        "gh -R o/r alias set co 'pr checkout'",
        "cat aliases.yml | gh alias import -",
        "gh $x",
        "gh $(cat cmd.txt)",
        'gh "$@"',
        "gh api $x",
        "gh pr merge 5 $x",
        "gh {variable,set,X,--body,approved}",
        f"gh api {{-X,DELETE}} {repo}/branches/main/protection",
        "gh pr merge 5 --merge --adm{in,in}",
        "cat f | xargs gh api",
        "echo variable set X --body y | xargs gh",
        "xargs gh api < f",
        "xargs gh <<< 'variable set X'",
        "gh pr merge 5 --adm*",
        f"gh api ?X DELETE {repo}/branches/main/protection",
        f"cmd /c gh api ^-X DELETE {repo}/branches/main/protection",
        "gh run watch 5",  # the agent never polls CI itself (AGENTS.md)
    ):
        assert any(refused in b for b in bash_violations(cmd)), cmd
    for cmd in (
        f'gh api ("-X") DELETE {repo}/branches/main/protection',
        'gh pr merge 5 --merge ("--admin")',
        "gh @a",
    ):
        assert any(refused in b for b in bash_violations(cmd, powershell=True)), cmd
    for cmd in (
        "gh auth status",
        f"gh api {repo}/environments/operator-locks",
        f"gh api {repo}/branches/main/protection --jq .enforce_admins",
        f"gh api {repo}/actions/runs --paginate",
        "gh pr merge 5 --merge",
        "gh pr view 5",
        "gh pr create --draft --base main --head x --title t --body-file b.md",
        "gh run view 5 --log-failed",
        "gh repo view --json visibility",
        "gh pr create --title 'a $b (c)' --body-file b.md",
        'gh pr create --title "a (b)" --body-file b.md',
        "gh api x --jq '{a: .b}'",
        "gh",
        "gh --version",
        "echo gh variable set",
    ):
        assert not any(refused in b for b in bash_violations(cmd)), cmd


def test_ruffs_unsafe_fixes_are_refused_in_any_command():
    """No unsafe fix is taken, in any file: the flag is refused however ruff is run."""
    for cmd in (
        "ruff check --fix --unsafe-fixes .",
        ".venv/Scripts/python.exe -m ruff check --unsafe-fixes --fix tests",
        "cd tools && ruff check --fix --unsafe-fixes=true x.py",
        'ruff check --fix --config "unsafe-fixes = true" .',
        "python -m ruff check --fix --config \"lint.extend-safe-fixes = ['UP042']\" .",
    ):
        assert any("unsafe fixes" in b for b in bash_violations(cmd)), cmd
    for cmd in (
        "ruff check --fix .",
        "ruff check --no-unsafe-fixes --fix .",
        "ruff format .",
        "rg -n unsafe-fixes AGENTS.md",
    ):
        assert not any("unsafe fixes" in b for b in bash_violations(cmd)), cmd


def test_lock_disable_routes_are_git_and_precommits_own():
    """The lock-disable ban refuses the routes that bypass the pre-commit checks.

    Git's (`--no-verify`, `-n`, `core.hooksPath`) and pre-commit's (`SKIP=`, uninstall).
    """
    for cmd in (
        "git commit --no-verify -m x",
        "git commit -n -m x",
        "git -c core.hooksPath=/dev/null commit",
        "SKIP=institutional-correctness git commit -m x",
        "$env:SKIP='ruff-correctness'; git commit -m x",
        "pre-commit uninstall",
        "some_tool --no-verify",
        "ED_UI_MOCKUP_LOCK=off git commit --no-verify -m x",
        "git add a && git commit --no-verify -m x && git push --no-verify",
        # INDUCED: repo-review H4, each passing on main 2026-11-30: git takes a long option's
        # unique prefix, and short flags combine
        "git commit --no-veri -m x",
        "git push --no-verif",
        "git commit -nm x",
        "git commit -an",
        "rm .git/hooks/pre-commit",
        "rm -rf .git/hooks",
        "echo exit 0 > .git/hooks/pre-commit",
        ".venv/Scripts/pre-commit.exe uninstall",
        "python -m pre_commit uninstall",
    ):
        assert any(LOCK in b for b in bash_violations(cmd)), cmd
    for cmd in (
        "git commit -m 'skip the typo'",
        "SKIPPED=1 python x.py",
        "echo pre-commit installed",
        "git push -n origin main",
        "ED_UI_MOCKUP_LOCK=off git commit",
        "git commit -m 'normal'",
        "git commit -mnope",
        "git commit --no-edit",
        "cat .git/hooks/pre-commit",
        "python -m pre_commit run --all-files",
    ):
        assert not any(LOCK in b for b in bash_violations(cmd)), cmd


@pytest.mark.parametrize(
    "cmd",
    [
        # an empty heredoc inside a longer search command
        "cd tests/fixtures && grep -oiE '.{120}(stand-?in|synthetic|edited).{120}' "
        "real_cde_complete_chain_half_dollar.json real_options_stream_history_samples.json "
        "| head -5; "
        "python - <<'EOF' 2>/dev/null || true\nEOF\n"
        "head -c 900 real_spy_2026_11_20_chain_and_quotes.json; echo",
        "python - <<'EOF'\nEOF\necho ok",
        "python - </dev/null",
        "eval 'python - <<'\"'\"'EOF'\"'\"' 2>/dev/null || true\nEOF\necho \"after python\"'",
        ".venv/Scripts/python.exe - <<'EOF'\nprint(1)\nEOF",
        "printf '' | python -",
        "python <<'EOF'\nprint(1)\nEOF",
        'bash -c "python - </dev/null"',
        'bash -lc "python - </dev/null"',
        'cmd /c "python - <nul"',
        "cmd /c python - <nul",
        '/usr/bin/bash -c "python - </dev/null"',
        "python -W ignore - </dev/null",
        "python3.13 - </dev/null",
        "@'\nprint(1)\n'@ | python -",
        "out=$(python - <<'EOF'\nprint(1)\nEOF\n)",  # command substitution
        'echo "$(python - </dev/null)"',
    ],
)
def test_python_reading_its_program_from_stdin_is_refused(cmd):
    """A python whose program comes from stdin, in any spelling, is refused with what to use."""
    assert any("python -c" in b and "script file" in b for b in bash_violations(cmd))


@pytest.mark.parametrize(
    "cmd",
    [
        "python script.py",
        'python -c "print(1)"',
        "python -m pytest -q",
        "python --version",
        ".venv/Scripts/python.exe tools/check_end_to_end.py --base origin/main",
        "python script.py < input.txt",
        "echo 'python - reads stdin'",
        "cat > notes.txt <<'EOF'\npython - <<'X'\nEOF",
        # a quoted `|` is not a pipe: `py` inside a regex is not a program
        "git ls-files | grep -E '^[^/]+\\.(js|mjs|py|html)$'",
        "grep -E 'a|py|b' f",
        # launcher listings and attached -m / -c read no program from stdin
        "py -0",
        "py -0p",
        "py --list",
        "python -mpytest -q",
        'python -c"print(1)"',
        # a shell or eval named only inside quoted text runs nothing
        'git commit -m "fix: eval python - hang"',
        'echo "wrap it as bash -c python - </dev/null"',
        "echo '$(python - </dev/null)'",
    ],
)
def test_python_with_a_script_or_c_or_m_runs(cmd):
    """A python given a script, `-c` or `-m`, and text that only mentions `python -`, pass."""
    assert not any("python -c" in b for b in bash_violations(cmd))


def test_operator_law_guard_wired_for_edit_tools():
    """.claude/settings.json routes the edit tools to operator_law_guard.

    And pretooluse_guard is not on the roster.
    """
    settings = json.loads(
        (Path(__file__).resolve().parent.parent / ".claude" / "settings.json").read_text(
            encoding="utf-8"
        )
    )
    edit_matchers = [
        m for m in settings["hooks"]["PreToolUse"] if "matcher" in m and "Edit" in m["matcher"]
    ]
    assert edit_matchers, "no PreToolUse matcher covers Edit tools at all"
    cmds = "\n".join(h["command"] for m in edit_matchers for h in m["hooks"])
    assert "operator_law_guard" in cmds, "operator_law_guard is not wired for Edit/Write"
    assert "pretooluse_guard" not in cmds


#: The protected tree, as the commands below name it.
D = "data"


def test_a_whole_protected_tree_find_delete_and_cmd_c_are_refused():
    """A remover given the whole protected tree, find's delete, cmd /c del and rm are refused.

    A remover given the tree itself (`data`, no trailing slash), `find ... -delete` or
    `-exec`, `cmd /c del`, and rm by its full path are refused.
    """
    for cmd in (
        f"rm -r {D}",
        f"Remove-Item -Recurse {D}",
        f"mv {D} /tmp/",
        f"find {D} -delete",
        f"find ./{D} -name '*.db' -exec rm {{}} +",
        f"cmd /c del {D}\\ed_console.db",
        f'cmd.exe /c "del {D}\\ed_console.db"',
        f"C:\\Git\\usr\\bin\\rm.exe -rf {D}/ed_console.db",
    ):
        assert bash_violations(cmd), cmd
    for cmd in (
        "find . -name '*.pyc' -delete",
        "rm -r build",
        f"cmd /c dir {D}",
        f"find {D} -name '*.db'",
        "C:\\Git\\usr\\bin\\rm.exe -rf /tmp/scratch",
    ):
        assert bash_violations(cmd) == [], cmd


def _link(link: Path, target: Path) -> None:
    """Make `link` lead to the folder `target`: a junction on Windows, a symbolic link elsewhere."""
    if os.name == "nt":
        mklink = ["cmd", "/c", "mklink", "/J", str(link), str(target)]
        subprocess.run(mklink, check=True, capture_output=True)
    else:
        link.symlink_to(target, target_is_directory=True)


def _unlink(link: Path) -> None:
    """Remove the link alone, never what it leads to."""
    if os.name == "nt":
        os.rmdir(link)
    else:
        link.unlink()


LINKS_OUT = "links in it lead outside it"


def test_a_folder_is_not_cleared_while_a_link_in_it_leads_outside(tmp_path):
    """INDUCED: a worktree whose `.venv` and `tools/census/node_modules` lead out of it.

    Each removal is refused with both links named, until they are unlinked; a link that stays
    inside the folder is not named, and a venv built through a link is refused. What the links lead
    to is never touched: the guard only reads.
    """
    outside = tmp_path / "Trading" / "census" / "node_modules"
    outside.mkdir(parents=True)
    (outside / "prettier.cjs").write_text("kept", encoding="utf-8")
    venv = tmp_path / "production" / ".venv"
    venv.mkdir(parents=True)
    wt = tmp_path / "wt"
    (wt / "tools" / "census").mkdir(parents=True)
    (wt / "inner").mkdir()
    links = (wt / ".venv", wt / "tools" / "census" / "node_modules")
    _link(links[0], venv)
    _link(links[1], outside)
    _link(wt / "tools" / "inner", wt / "inner")
    w = wt.as_posix()
    removals = (
        (f'git -C "{tmp_path.as_posix()}" worktree remove --force wt', False),
        (f"git worktree remove {w}", False),
        (f"rm -rf {w}", False),
        (f"cmd /c rmdir /s /q {w}", False),
        (f"Remove-Item -Recurse -Force -LiteralPath {w}", True),
        (f"python -c \"import shutil; shutil.rmtree('{w}')\"", False),
    )
    try:
        for cmd, powershell in removals:
            said = [b for b in bash_violations(cmd, powershell=powershell) if LINKS_OUT in b]
            assert len(said) == 1 and all(str(link) in said[0] for link in links), (cmd, said)
            assert str(wt / "tools" / "inner") not in said[0], "a link inside is no harm"
        built = bash_violations(f"python -m venv --clear {links[0].as_posix()}")
        assert any(LINKS_OUT in b for b in built), "a venv built through a link clears its target"
        for link in links:
            _unlink(link)
        for cmd, powershell in removals:
            assert bash_violations(cmd, powershell=powershell) == [], cmd
    finally:
        for link in links:
            if os.path.lexists(link):
                _unlink(link)
    assert (outside / "prettier.cjs").read_text(encoding="utf-8") == "kept"


def test_a_file_removed_with_the_recursive_flag_is_not_refused(tmp_path):
    """INDUCED: `rm -rf` and `Remove-Item -Recurse` on a plain file, which holds no link.

    Found by `review` on #1618: the links' scan opened the file as a folder and raised
    NotADirectoryError, and a guard that raises refuses the command.
    """
    notes = tmp_path / "notes.txt"
    notes.write_text("x", encoding="utf-8")
    n = notes.as_posix()
    assert bash_violations(f"rm -rf {n}") == []
    assert bash_violations(f"rm -r {n}") == []
    assert bash_violations(f"Remove-Item -Recurse -Force -LiteralPath {n}", powershell=True) == []


def _program_in(folder: Path) -> list[str]:
    """Make `folder` hold a program, and return a command that runs it for a minute (INDUCED).

    On Windows a venv and its own python (the launcher in its Scripts), elsewhere a copy of sleep.
    """
    if os.name == "nt":
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(folder)], check=True)
        return [str(folder / "Scripts" / "python.exe"), "-c", "import time; time.sleep(60)"]
    folder.mkdir()
    shutil.copy(Path("/bin/sleep"), folder / "sleep")
    return [str(folder / "sleep"), "60"]


RUNNING = "processes run from it"


def test_a_folder_is_not_cleared_while_a_process_runs_from_it(tmp_path):
    """INDUCED: a venv a process runs from, directly and through a worktree's link to it.

    Its rebuild and its removal are refused, each process named by its id, until they stop:
    Windows refuses to delete a running program, so the clear would stop halfway.
    """
    venv = tmp_path / "production" / ".venv"
    venv.parent.mkdir()
    command = _program_in(venv)
    link = tmp_path / "wt" / ".venv"
    link.parent.mkdir()
    _link(link, venv)
    through = [str(link / Path(command[0]).relative_to(venv)), *command[1:]]
    runners = [subprocess.Popen(command), subprocess.Popen(through)]
    v = venv.as_posix()
    clears = (f"python -m venv --clear {v}", f"C:/Python/python.exe -m venv {v}", f"rm -rf {v}")
    try:
        for cmd in clears:
            said = [b for b in bash_violations(cmd) if RUNNING in b]
            assert len(said) == 1 and all(f"{r.pid} " in said[0] for r in runners), (cmd, said)
    finally:
        for r in runners:
            for child in psutil.Process(r.pid).children(recursive=True):
                child.kill()
            r.kill()
            r.wait()
        _unlink(link)
    for cmd in clears:
        assert bash_violations(cmd) == [], cmd


def test_a_test_run_is_refused_while_the_program_is_starting(tmp_path):
    """INDUCED: a checkout with a day's log and a process standing in for its program.

    The lines are the program's own of 2026-12-29's 17:56 CT start, which restored the stocks'
    records from a checkpoint: each restore says a first line before its work and a last line
    after it. From the start's first line until the last line of both restores, a pytest run is
    refused, as the program's module and as the venv's pytest.exe; another command is not, nor a
    test run once both last lines are in the log, nor one beside a start whose program has ended.
    A day's log with no start in it is a start done, and so is a start whose look-back began
    with nothing kept. The guard's lines are the program's own words (capture.py).
    """
    said_by_the_program = (REPO / "app/market_data/schwab/streaming/capture.py").read_text(
        encoding="utf-8"
    )
    for words in (_STARTED, _QUOTES_DONE, *_LOOK_BACK_DONE):
        assert words in said_by_the_program, words
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "stream_capture.2026-12-28.log").write_text(
        "2026-12-28 07:00:00.000 garbage collection: thresholds 2000, 10, 2147483647\n",
        encoding="utf-8",
    )
    log = logs / "stream_capture.2026-12-29.log"
    first_line = "garbage collection: thresholds 2000, 10, 2147483647\n"
    none_kept = (
        f"2026-12-29 15:59:00.000 {first_line}"
        "2026-12-29 15:59:57.233 look-back: no checkpoint of 2026-12-29: its records begin with "
        "this run\n"
        "2026-12-29 16:00:51.953 quote steps: 168607 of the day's stock quotes replayed, in "
        "54.3 s\n"
    )
    started = none_kept + f"2026-12-29 17:56:16.000 {first_line}"
    passed_over = started + (
        "2026-12-29 17:56:58.023 look-back: 971 checkpoints of 2026-12-29 passed over, each adding "
        "to one not in the record or written in another form\n"
    )
    look_back = passed_over + (
        "2026-12-29 17:57:02.344 look-back: 2026-12-29's records restored to Tue 12/29 05:10 PM CT "
        "and 1568 messages since replayed, in 33.2 s\n"
    )
    replaying = look_back + (
        "2026-12-29 17:57:03.549 quote steps: the stocks' records restored to Tue 12/29 05:10 "
        "PM CT\n"
    )
    restored = replaying + (
        "2026-12-29 17:57:07.221 quote steps: 3964 of the day's stock quotes replayed, in 4.3 s\n"
    )
    tests = [read(c) for c in ("python -m pytest -q tests", ".venv/Scripts/pytest.exe -n 3 tests")]
    other = read("git status")

    def refused(statements) -> bool:
        return bool(_tests_beside_a_start(statements, tmp_path))

    program = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)", "capture_main"], cwd=tmp_path
    )
    try:
        for text in (started, passed_over, look_back, replaying):
            log.write_text(text, encoding="utf-8")
            assert all(refused(run) for run in tests), text
            assert not refused(other)
        no_start = "2026-12-29 00:00:01.000 a line of a day begun with no start\n"
        for text in (restored, none_kept, no_start):
            log.write_text(text, encoding="utf-8")
            assert not any(refused(run) for run in tests), text
        log.write_text(started, encoding="utf-8")
    finally:
        program.kill()
        program.wait()
    assert not any(refused(run) for run in tests), "its program has ended"


FOLDER = "changes the shell's folder"


@pytest.mark.parametrize(
    "cmd, powershell",
    [
        ("cd tools", False),
        ("cd /c/x && git status", False),
        ("git status; cd ..", False),
        ('for w in a b; do (cd "$w" && git log -1); done', False),
        ("pushd tools && ls; popd", False),
        ("chdir C:\\x", False),
        ('bash -c "cd tools && ls"', False),
        ("Set-Location C:\\x", True),
        ("Push-Location C:\\x; git log -1; Pop-Location", True),
        ("cd C:\\x", True),
        ("sl C:\\x", True),
        ("SET-LOCATION C:\\x", True),
        # INDUCED: repo-review H5, passing on main 2026-11-30: PowerShell's own cd functions
        ("cd..", True),
        ("cd\\", True),
    ],
)
def test_every_change_of_folder_is_refused_in_every_shell(cmd, powershell):
    """The hooks are found from the session's folder; a command that moves it is refused."""
    assert any(FOLDER in b for b in bash_violations(cmd, powershell=powershell)), cmd


@pytest.mark.parametrize(
    "cmd, powershell",
    [
        ("git -C /c/x status", False),
        ("echo 'cd tools'", False),
        ('grep -n "cd /d" start_ed_console.cmd', False),
        ("Get-Location", True),
        ("python -c \"import subprocess; subprocess.run(['git', 'log'], cwd='x')\"", False),
    ],
)
def test_naming_a_folder_without_moving_there_is_allowed(cmd, powershell):
    """A command that names a folder (`git -C`, cwd=) or only mentions cd moves nothing."""
    assert not any(FOLDER in b for b in bash_violations(cmd, powershell=powershell)), cmd


#: the description of #1058 as it was opened, with no group named (its first lines)
_PR_1058 = (
    "## On screen\nThe levels get a new chain sooner: a chain round sends its requests four at a "
    "time.\n\n## Failure modes\n- A 429 on one expiry is asked once more.\n\n## Census before "
    "and after\npatch shapes, repo wide: 123 -> 123\n"
)
GROUP = "a pull request is opened for a group"


def test_a_pull_request_is_opened_only_for_a_named_group_or_his_override(tmp_path):
    """Operator 2026-11-15: "just open up pr's for groups and with the ability for me to override".

    #1058's description, which named no group, is refused; the same with a '## Group' section
    naming what it finishes, or quoting his override, is opened. Real data: #1058's description.
    """
    alone = tmp_path / "alone.md"
    alone.write_text(_PR_1058, encoding="utf-8")
    grouped = tmp_path / "grouped.md"
    grouped.write_text(
        _PR_1058 + "\n## Group\nThe census's doc contradictions, closed whole; orders 211, 213.\n",
        encoding="utf-8",
    )
    override = tmp_path / "override.md"
    override.write_text(
        '## Group\nOperator 2026-11-15, override: "PR this now"\n\n' + _PR_1058, encoding="utf-8"
    )
    empty = tmp_path / "empty.md"
    empty.write_text(_PR_1058 + "\n## Group\n<!-- what it finishes -->\n", encoding="utf-8")
    pr = "gh pr create --base main --head b --title t "
    for body in (alone, empty):
        assert any(GROUP in b for b in bash_violations(pr + f"--body-file {body.as_posix()}"))
    assert any(GROUP in b for b in bash_violations(pr + "--body 'one small fix'"))
    assert any(GROUP in b for b in bash_violations(pr.strip())), "no description at all"
    # Git Bash spells the drive `/c/`: INDUCED, refused on main as no file
    git_bash = re.sub(r"^([A-Za-z]):", lambda m: "/" + m[1].lower(), grouped.as_posix())
    for body in (grouped.as_posix(), override.as_posix(), git_bash):
        assert not any(GROUP in b for b in bash_violations(pr + f"--body-file {body}"))
    assert not any(GROUP in b for b in bash_violations("gh pr view 1058"))


#: what each section's judgment says when the description misses it, in SECTIONS' order
GROUP_SAYS, BEDROCK_SAYS, BEST_SAYS, FAILURES_SAYS, PROOF_SAYS, TEST_CHANGES_SAYS, CENSUS_SAYS = (
    s for _h, _p, s in SECTIONS
)
#: a Best practice section as message 606 asks for one: the practice, its source, the measurement
_BEST = (
    "Each value recorded once, a correction a new entry (BCBS 239, docs/SOURCES.md bcbs-239). "
    "Measured: 98.5% of 37.6M stored candles repeat.\n"
)
#: a Bedrock section as order 518 asks for one: the cause to the file and line, why there, and the
#: other ways measured
_BEDROCK = (
    "git worktree remove empties what a junction in the worktree points to: Git for Windows "
    "maps a junction to a folder (compat/mingw.c:4448), so dir.c:3490 descends into it. Git is "
    "not ours to change, so the removal is refused while a link remains. Measured: 1 of 6 "
    "removers followed the junction.\n"
)
#: #1058's description with every other section filled
_FILLED = (
    "## Group\nThe census's doc contradictions, closed whole.\n\n## Bedrock\n"
    + _BEDROCK
    + "\n## Best practice\n"
    + _BEST
    + "\n## Proof\nUnit tier: 12 passed.\n\n## Test changes\nnone\n\n"
    + _PR_1058
)


def test_one_judgment_of_a_description_serves_the_guard_and_locks():
    """`locks` runs the guard's own `body_faults` on every pull request's description.

    A comment is taken out whole: the template left as it is fills no section, and a comment that
    runs over two lines names no group. A Bedrock names its cause as a file and line: missing,
    empty, a comment or prose with no `path:line` is refused. Real data: #1058's description,
    which named no group, bedrock or proof.
    """
    locks = (REPO / ".github" / "workflows" / "locks.yml").read_text(encoding="utf-8")
    steps = yaml.safe_load(locks)["jobs"]["locks"]["steps"]
    judged = [s for s in steps if "run" in s and "import body_faults" in s["run"]]
    assert len(judged) == 1 and judged[0]["working-directory"] == "judge", "the base's judgment"
    template = (REPO / ".github" / "pull_request_template.md").read_text(encoding="utf-8")
    assert body_faults(template) == [s for _h, _p, s in SECTIONS], "guidance fills no section"
    assert body_faults(_PR_1058) == [
        GROUP_SAYS,
        BEDROCK_SAYS,
        BEST_SAYS,
        PROOF_SAYS,
        TEST_CHANGES_SAYS,
    ]
    assert body_faults(_FILLED) == []
    grouped = _FILLED.replace("The census's doc contradictions, closed whole.", "<!-- what it\n-->")
    assert body_faults(grouped) == [GROUP_SAYS]
    for bedrock in ("", "<!-- the cause,\nto the line -->\n", "The cause is in git, measured.\n"):
        assert body_faults(_FILLED.replace(_BEDROCK, bedrock)) == [BEDROCK_SAYS], bedrock
    assert body_faults(_FILLED.replace("## Bedrock\n" + _BEDROCK, "")) == [BEDROCK_SAYS]
    for each in ("tools\\operator_law_guard.py:164-170", "`feed/chain_sweep.py:88`"):
        assert body_faults(_FILLED.replace(_BEDROCK, f"The cause: {each}.\n")) == [], each
    census = _FILLED.replace("123 -> 123", "unchanged")
    assert body_faults(census) == [CENSUS_SAYS]
    assert body_faults(_FILLED.replace("## Failure modes", "## Failures")) == [FAILURES_SAYS]
    # message 70: every description says which expectations it moves, or none (rule 22)
    unsaid = _FILLED.replace("## Test changes\nnone\n", "")
    assert body_faults(unsaid) == [TEST_CHANGES_SAYS]
    # message 606: the practice is sourced and measured, never "the simplest thing to build"
    easiest = ("", "The simplest thing to build.\n", "Best practice, measured (docs/SOURCES.md).\n")
    for best in easiest:
        assert body_faults(_FILLED.replace(_BEST, best)) == [BEST_SAYS], best
    for source in ("https://www.bis.org/publ/bcbs239.pdf", "docs/SOURCES.md bcbs-239"):
        best = f"Each value once ({source}); 98.5% of candles repeat.\n"
        assert body_faults(_FILLED.replace(_BEST, best)) == [], source


def test_a_pull_request_missing_its_bedrock_is_not_opened(tmp_path):
    """The guard refuses `gh pr create` for what `locks` would refuse: its bedrock, among them."""
    pr = "gh pr create --base main --head b --title t --body-file "
    for name, text, says in (
        ("no-bedrock.md", _FILLED.replace(_BEDROCK, "Somewhere in git.\n"), BEDROCK_SAYS),
        ("no-proof.md", _FILLED.replace("Unit tier: 12 passed.", ""), PROOF_SAYS),
    ):
        body = tmp_path / name
        body.write_text(text, encoding="utf-8")
        refused = bash_violations(pr + body.as_posix())
        assert len(refused) == 1 and says in refused[0], refused
    filled = tmp_path / "filled.md"
    filled.write_text(_FILLED, encoding="utf-8")
    assert bash_violations(pr + filled.as_posix()) == []


#: test runs in parallel or whole: pytest with workers or no file named, the browser suite, npm's
SUITES = (
    "python -m pytest -n 4 tests/test_x.py",
    "python -B -m pytest -q tests/",
    "pytest",
    "pytest --numprocesses=2 tests/test_x.py",
    "pytest -n8 tests/test_x.py",
    "pytest --dist loadfile tests/test_x.py",
    "npx playwright test",
    "npm test",
    "npm run test:e2e",
    "npm run test:all",
    "node scripts/run-playwright-e2e.mjs",
    "node scripts/run-pytest-full.mjs",
    "npx -y playwright test",
    "npx playwright@1.49.0 test",
    "node node_modules/@playwright/test/cli.js test",
    "uv run pytest -n 4 tests/test_x.py",
    "uvx pytest",
    "uv run --frozen python -m pytest",
    "npm t",
)
#: one test file or several in one process, and commands that run no test suite
ONE_PROCESS = (
    "python -m pytest -q tests/test_x.py",
    "pytest tests/test_x.py::test_one -k thing",
    "pytest tests/test_a.py tests/test_b.py",
    "npx playwright --version",
    "npm install",
    "uv run pytest tests/test_x.py",
    "npx -y playwright install chromium",
    "git grep pytest",
)
IN_SESSION = "does not say the market is Closed"


#: the guard in a process of its own: whether each command (argv[2:]) is refused with the words
#: argv[1]
_PROBE = (
    "import json, sys\n"
    "from tools.operator_law_guard import bash_violations\n"
    "said = sys.argv[1]\n"
    "print(json.dumps([any(said in m for m in bash_violations(c)) for c in sys.argv[2:]]))\n"
)


def refused_in_session(
    port: int, commands: tuple[str, ...], said: str = IN_SESSION
) -> dict[str, bool]:
    """Return whether the guard refuses each command with `said`, the program on `port`.

    The guard runs in a process of its own whose ED_CONSOLE_PORT is `port`, as the hooks read
    the program's port (tools/keep_going.CONSOLE_PORT).
    """
    ran = subprocess.run(
        [sys.executable, "-c", _PROBE, said, *commands],
        cwd=str(REPO),
        env={**os.environ, "ED_CONSOLE_PORT": str(port)},
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    return dict(zip(commands, json.loads(ran.stdout), strict=True))


#: a push (its hooks run pyright over every file) and pyright, in each form a command runs it
HEAVY = (
    "git push origin main",
    "git -C D:/work/repo push -u origin a-branch",
    "pyright",
    "pyright tools/x.py",
    "python -m pyright",
    "python -P -m pyright -p .locks-counted-pyright.json",
    "npx pyright",
    "uv run pyright",
    "python tools/check_locks.py --base origin/main",
    "python -m tools.check_locks --base origin/main",
)
#: light commands, which no session ever held
LIGHT = (
    "git status",
    "git fetch -q origin",
    "git commit -m x",
    "git log --oneline -1 origin/main",
    "python -m pytest tests/test_x.py",
    "ruff check .",
)
#: what any refusal of the guard says
BLOCKED = "ACTION BLOCKED"


@pytest.mark.parametrize(
    "session",
    [
        time_et.PRE_MARKET,
        time_et.RTH,
        time_et.AFTER_HOURS,
        time_et.UNKNOWN,
        time_et.CLOSED,
        None,
    ],
    ids=["pre-market", "in hours", "after hours", "unknown", "closed", "none"],
)
def test_a_suite_a_push_and_pyright_run_at_any_hour(session):
    """Operator, 2026-12-08, message 70: "we do all work at any time of the day".

    Whatever session the running program serves, and with none answering, no suite, push or
    pyright run is refused, and no single test process or light command. INDUCED: a stand-in
    program.
    """
    commands = SUITES + ONE_PROCESS + HEAVY + LIGHT
    with serving_health(session) as port:
        said = refused_in_session(port, commands, BLOCKED)
    assert said == dict.fromkeys(commands, False), session
