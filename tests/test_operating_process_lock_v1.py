# inject cross-checkout edits and destructive git to prove the locks
# BLOCK.
"""Operating process lock — negative controls + quiet paths."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

import tools.operating_process_lock as opl
import tools.process_lock_guard as plg

ROOT = Path(__file__).resolve().parent.parent


def test_edit_branch_topology_rails_only_no_role_denylist(tmp_path):
    """No role/mission/authority edit denylist exists.

    The Edit branch carries one topology rail
    that names no agent: an edit whose target belongs to the production checkout. A linked
    worktree editing its own files stays unblocked: that is where development belongs.
    Deterministic against a temp topology, so it holds in a primary clone (CI) and a linked
    worktree alike.
    """
    primary, wt = _linked_worktree_layout(tmp_path)
    (wt / "server.py").write_text("# mine\n", encoding="utf-8")
    (primary / "notes.md").write_text("# doc\n", encoding="utf-8")
    # a LINKED-worktree session editing its OWN app code → unblocked (ordinary dev work)
    assert plg.production_checkout_edit_violations({"file_path": str(wt / "server.py")}, wt) == []
    # a session that IS the production primary editing its OWN app code → BLOCKED (invariant #4)
    bad = plg.production_checkout_edit_violations({"file_path": str(primary / "db.py")}, primary)
    assert any("PROD_CHECKOUT_EDIT" in b for b in bad), bad
    # ...and so is a doc in the primary: every file of it is gated (everything is repo wide)
    doc = plg.production_checkout_edit_violations({"file_path": str(primary / "notes.md")}, primary)
    assert any("PROD_CHECKOUT_EDIT" in b and "notes.md" in b for b in doc), doc


def _linked_worktree_layout(tmp_path: Path) -> tuple[Path, Path]:
    """Make a primary checkout (.git directory) and a linked worktree (.git FILE).

    The worktree's .git FILE points at primary/.git/worktrees/wt — pure file topology, exactly
    what the rail reads.
    """
    primary = tmp_path / "primary"
    (primary / ".git").mkdir(parents=True)
    (primary / ".git" / "worktrees" / "wt").mkdir(parents=True)
    (primary / "db.py").write_text("# live\n", encoding="utf-8")
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {primary / '.git' / 'worktrees' / 'wt'}\n", encoding="utf-8")
    (wt / "own.py").write_text("# mine\n", encoding="utf-8")
    return primary, wt


def _nested_worktree_layout(tmp_path: Path) -> tuple[Path, Path]:
    """Make a primary and a worktree nested at `primary/.claude/worktrees/nested`, as git does.

    The worktree's .git FILE names its entry in `primary/.git/worktrees`, and the entry's
    `gitdir` names that file back: the registration the app's own worktrees carry.
    """
    primary, _ = _linked_worktree_layout(tmp_path)
    nested = primary / ".claude" / "worktrees" / "nested"
    entry = primary / ".git" / "worktrees" / "nested"
    nested.mkdir(parents=True)
    entry.mkdir()
    (nested / ".git").write_text(f"gitdir: {entry}\n", encoding="utf-8")
    (entry / "gitdir").write_text(f"{nested / '.git'}\n", encoding="utf-8")
    return primary, nested


#: every spelling of a production file the edit rail refuses (as in
#: test_an_edit_target_is_placed_once_whatever_its_spelling), and the batch files
_PRODUCTION_TARGETS = (
    "db.py",
    "tools/x.py",
    "tests/test_x.py",
    "docs/x.py",
    "scratchpad/x.py",
    "start.bat",
    "start.cmd",
)


def test_a_session_in_its_nested_worktree_edits_only_that_worktree_under_productions_hooks(
    tmp_path,
):
    """Production's hooks judge a session the app works in `<primary>/.claude/worktrees/<name>`.

    With the payload's `cwd` in that registered worktree, its own files are free. Every production
    target refused today is still refused, written absolute or relative, as is every target when
    `cwd` is the primary, missing, or an unregistered folder under `.claude/worktrees`.
    """
    primary, nested = _nested_worktree_layout(tmp_path)
    for rel in ("own.py", "server.py", "tools/x.py", "tests/test_x.py", "start.cmd"):
        assert (
            plg.production_checkout_edit_violations(
                {"file_path": str(nested / rel)}, primary, cwd=str(nested)
            )
            == []
        ), rel
    for cwd in (str(nested), str(nested / "tools"), str(primary), ""):
        for target in (*_PRODUCTION_TARGETS, *(str(primary / t) for t in _PRODUCTION_TARGETS)):
            bad = plg.production_checkout_edit_violations({"file_path": target}, primary, cwd=cwd)
            assert len(bad) == 1 and "PROD_CHECKOUT_EDIT" in bad[0], (cwd, target, bad)
    for cwd in (str(primary), ""):
        bad = plg.production_checkout_edit_violations(
            {"file_path": str(nested / "own.py")}, primary, cwd=cwd
        )
        assert len(bad) == 1 and "PROD_CHECKOUT_EDIT" in bad[0], (cwd, bad)
    unregistered = primary / ".claude" / "worktrees" / "unregistered"
    unregistered.mkdir()
    (unregistered / ".git").write_text(
        f"gitdir: {primary / '.git' / 'worktrees' / 'nested'}\n", encoding="utf-8"
    )
    bad = plg.production_checkout_edit_violations(
        {"file_path": str(unregistered / "own.py")}, primary, cwd=str(unregistered)
    )
    assert len(bad) == 1 and "PROD_CHECKOUT_EDIT" in bad[0], bad


def test_cross_checkout_edit_into_primary_blocks(tmp_path):
    """A linked-worktree session editing the PRIMARY working tree.

    The rail fires on that exact topology.
    """
    primary, wt = _linked_worktree_layout(tmp_path)
    bad = plg.production_checkout_edit_violations({"file_path": str(primary / "db.py")}, repo=wt)
    assert len(bad) == 1 and "PROD_CHECKOUT_EDIT" in bad[0], bad


@pytest.mark.parametrize("name", ["start.bat", "start.cmd"])
def test_a_batch_file_in_the_primary_is_app_code(tmp_path, name):
    """The batch files start and restart production: a session in the primary may not edit one."""
    primary, _ = _linked_worktree_layout(tmp_path)
    (primary / name).write_text("@echo off\r\n", encoding="utf-8")
    bad = plg.production_checkout_edit_violations({"file_path": str(primary / name)}, repo=primary)
    assert len(bad) == 1 and "PROD_CHECKOUT_EDIT" in bad[0], bad


def test_a_shell_write_to_a_batch_file_in_the_primary_is_refused():
    primary = plg._primary_worktree_root(ROOT) or ROOT
    bad = plg.production_checkout_shell_app_write_violations(
        plg.read("echo x > start_ed_console.cmd", str(primary))
    )
    assert len(bad) == 1 and "PROD_CHECKOUT_EDIT" in bad[0], bad


def test_own_worktree_edit_stays_unblocked(tmp_path):
    primary, wt = _linked_worktree_layout(tmp_path)
    assert plg.production_checkout_edit_violations({"file_path": str(wt / "own.py")}, repo=wt) == []
    # Relative paths resolve against the session checkout, not the primary.
    assert plg.production_checkout_edit_violations({"file_path": "own.py"}, repo=wt) == []


def test_the_primary_session_is_refused_only_its_own_app_code(tmp_path):
    """From the production checkout, a linked worktree's file is not the production checkout's.

    The production checkout's .git is a directory. Only the production checkout's app code is
    refused.
    """
    primary, wt = _linked_worktree_layout(tmp_path)
    assert (
        plg.production_checkout_edit_violations({"file_path": str(wt / "own.py")}, repo=primary)
        == []
    )
    bad = plg.production_checkout_edit_violations(
        {"file_path": str(primary / "db.py")}, repo=primary
    )
    assert len(bad) == 1 and "PROD_CHECKOUT_EDIT" in bad[0], bad


def test_rail_fails_open_on_unreadable_topology(tmp_path):
    """A malformed .git file must never block.

    The rail blocks only on an affirmative cross-checkout hit.
    """
    wt = tmp_path / "wt2"
    wt.mkdir()
    (wt / ".git").write_text("not a gitdir line\n", encoding="utf-8")
    assert (
        plg.production_checkout_edit_violations(
            {"file_path": str(tmp_path / "anything.py")}, repo=wt
        )
        == []
    )


def test_reset_guard_blocks_destructive_git_on_product():
    """The reset guard: soft tree-destructive git against product scope BLOCKS.

    The guard's own static inventory (PRODUCT_WIPE_PROTECTED) is the only thing that can
    satisfy it.
    """
    for cmd in (
        "git restore -- static/chart.html",
        "git checkout -- server.py",
        "git restore -- calc/math_levels.py",
        "git checkout -- math_exposure_core.py",
        "git clean -fd static/",
        "git reset --hard",
        "git stash",
    ):
        assert opl.reset_guard_violations(cmd), f"reset guard silent on: {cmd}"


def test_reset_guard_permits_safe_git():
    """The reset guard's negative control: index-only and read-only git stays legal."""
    for cmd in (
        "git status",
        "git log --oneline -3",
        "git restore --staged governance/root_cause_log.md",
        "git stash list",
        "git checkout -b feature/x",
    ):
        assert not opl.reset_guard_violations(cmd), f"reset guard false-fired on: {cmd}"


# ---------------------------------------------------------------------------
# Pipe-masked commits: a `git commit` piped into a filter reports the filter's
# exit code, not the commit's.
# ---------------------------------------------------------------------------


def test_rc234_piped_commit_blocks():
    bad = opl.commit_pipe_violations('git commit -m "t6 + t12 slice" 2>&1 | tail -3')
    assert bad and bad[0].startswith("PIPE_MASKED_COMMIT:")


def test_rc234_powershell_out_null_blocks():
    bad = opl.commit_pipe_violations("git commit -m 'x' | Out-Null")
    assert bad and bad[0].startswith("PIPE_MASKED_COMMIT:")


def test_rc234_unpiped_commit_allows():
    assert opl.commit_pipe_violations('git commit -m "clean landing" 2>&1') == []


def test_rc234_pipe_inside_quoted_message_allows():
    assert (
        opl.commit_pipe_violations(
            'git commit -m "RC row schema: 7-cell | pipes live in prose here"'
        )
        == []
    )


def test_rc234_pipe_on_other_segment_allows():
    assert opl.commit_pipe_violations('pytest -q | tail -2 && git commit -m "after tests"') == []


def test_a_piped_commit_is_refused_whatever_text_the_command_carries():
    for cmd in (
        'git commit -m "x" | tail -1  # pipe-ok: operator demo',
        'git commit -m "# pipe-ok: in the message" | tail -1',
    ):
        bad = opl.commit_pipe_violations(cmd)
        assert bad and bad[0].startswith("PIPE_MASKED_COMMIT:"), cmd


def test_an_edit_target_is_placed_once_whatever_its_spelling(tmp_path):
    """A file of the production checkout is refused however the target is spelled.

    Absolute or relative to the checkout, tests/, docs/ and scratch files as much as app code; a
    file in another checkout is not the production checkout's.
    """
    primary, wt = _linked_worktree_layout(tmp_path)
    for target in (
        str(primary / "db.py"),
        "db.py",
        "tools/x.py",
        "tests/test_x.py",
        "docs/x.py",
        "scratchpad/x.py",
    ):
        bad = plg.production_checkout_edit_violations({"file_path": target}, primary)
        assert any("PROD_CHECKOUT_EDIT" in b for b in bad), (target, bad)
    assert plg.production_checkout_edit_violations({"file_path": str(wt / "own.py")}, primary) == []


def test_every_file_the_console_and_daemon_run_is_app_code_to_the_rails():
    """The rails' list of what is app code is checked against what runs.

    Every repository file
    the console (server) and the capture daemon load is app code in the production checkout, so
    an edit to it there is refused. A folder of running code left off the list fails here. The two
    load in a fresh process, so what other tests imported into this worker is not counted.
    """
    loaded = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, server, app.market_data.schwab.streaming.capture; "
            "print('\\n'.join(m.__file__ for m in list(sys.modules.values()) "
            "if getattr(m, '__file__', None)))",
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    files = {
        Path(f).resolve()
        for f in loaded
        if Path(f).resolve().is_relative_to(ROOT)
        and not {".venv", "tests"} & set(Path(f).resolve().relative_to(ROOT).parts[:1])
    }
    assert any(f.parent.name == "calibration" for f in files)  # the daemon's chain sweep
    missed = sorted(
        str(f.relative_to(ROOT)) for f in files if plg.live_file(str(f), ROOT, ROOT, ROOT) is None
    )
    assert missed == [], missed


def test_an_edit_target_that_cannot_be_placed_is_refused(tmp_path):
    """INDUCED CONDITION: a target holding a NUL byte, inside the production checkout.

    Where the
    filesystem cannot place it (Linux), the guard raises and hook_chain refuses the event; where
    it can (Windows), it is app code and refused. It is never let through.
    """
    primary, _wt = _linked_worktree_layout(tmp_path)
    target = {"file_path": str(primary / "tools" / "x\x00.py")}
    if sys.platform != "win32":
        with pytest.raises(ValueError):  # a raising guard is a block (test_hook_chain_v1)
            plg.production_checkout_edit_violations(target, primary)
        return
    bad = plg.production_checkout_edit_violations(target, primary)
    assert any("PROD_CHECKOUT_EDIT" in b for b in bad), bad


def test_a_cross_checkout_target_that_cannot_be_placed_is_refused(tmp_path):
    """INDUCED CONDITION: a linked worktree's production-checkout edit target holding a NUL byte.

    The target is in the production checkout. The rail places it with the same function as the
    shell rail: it raises (a block) or it is refused, never let through.
    """
    primary, wt = _linked_worktree_layout(tmp_path)
    target = {"file_path": str(primary / "x\x00.md")}
    if sys.platform != "win32":
        with pytest.raises(ValueError):  # a raising guard is a block (test_hook_chain_v1)
            plg.production_checkout_edit_violations(target, repo=wt)
        return
    bad = plg.production_checkout_edit_violations(target, repo=wt)
    assert len(bad) == 1 and "PROD_CHECKOUT_EDIT" in bad[0], bad


def test_every_way_to_change_the_production_tree_or_main_is_refused():
    """INDUCED: repo-review H3, each passing on main 2026-11-30.

    The production tree changes by a delete as much as a write, by any PowerShell alias, by git
    verbs that write the tree or index, and by a git aimed there through GIT_DIR or a second -C.
    Main moves by a ref written with options, or by origin/main made to point at another branch.
    """
    primary = plg._primary_worktree_root(ROOT) or ROOT
    p = primary.as_posix()
    for cmd, ps in (
        (f"rm {p}/server.py", False),
        (f"rm -f {p}/static/x.js", False),
        (f"robocopy C:/tmp/src {p} server.py", True),
        (f"copy x.py {p}/server.py", True),
        (f"cpi x.py {p}/server.py", True),
        (f"Set-Content -Value x -LiteralPath {p}/server.py", True),
        (f"Remove-Item {p}/server.py", True),
    ):
        bad = plg.production_checkout_shell_app_write_violations(plg.read(cmd, str(primary), ps))
        assert bad, cmd
    for cmd in (
        f"git -C {p} apply C:/x.patch",
        f"git -C {p} rm -f server.py",
        f"git -C {p} mv server.py x.py",
        f"git -C {p} read-tree -u --reset HEAD~1",
        f"GIT_DIR={p}/.git git checkout -b evil",
        f"git -C {primary.parent.as_posix()} -C {primary.name} checkout -b evil",
    ):
        assert plg.prod_checkout_git_move_violations(plg.read(cmd, str(ROOT))), cmd
    for cmd in (
        "git update-ref -m x refs/heads/main HEAD~5",
        "git update-ref -d refs/heads/main",
        "git fetch origin +claude/feature:refs/remotes/origin/main",
        "git update-ref refs/remotes/origin/main HEAD",
    ):
        assert plg.main_ref_write_violations(plg.read(cmd, str(ROOT))), cmd
    for cmd in (
        f"git -C {p} apply --check C:/x.patch",
        f"git -C {p} merge --ff-only origin/main",
        "git fetch origin",
        "git fetch origin main:refs/remotes/origin/main",
    ):
        statements = plg.read(cmd, str(ROOT))
        assert not plg.prod_checkout_git_move_violations(statements), cmd
        assert not plg.main_ref_write_violations(statements), cmd
    quiet = plg.read("git status 2>$null", str(primary), True)
    assert plg.production_checkout_shell_app_write_violations(quiet) == [], "$null is no file"


def test_a_write_is_read_as_the_shell_binds_its_words(tmp_path):
    """INDUCED: each write passing on main d736f6450 2026-11-30.

    PowerShell names a parameter by any prefix of it, takes its value after a colon and binds the
    positionals the named ones leave; GNU's cp and mv take `-t DIR` in a cluster or by a long
    option's prefix. A read of the production checkout stays free.
    """
    primary = plg._primary_worktree_root(ROOT) or ROOT
    p = primary.as_posix()
    out = (tmp_path / "x.py").as_posix()
    for cmd, ps in (
        (f"Copy-Item -Dest {p}/server.py -Path x.py", True),
        (f"Copy-Item x.py -Destination:{p}/server.py", True),
        (f"Copy-Item {p}/server.py -Path x.py", True),
        (f"Copy-Item -ToSession s x.py {p}/server.py", True),
        (f"Set-Content -Path:{p}/server.py -Value x", True),
        (f"cp -t {p} x.py", False),
        (f"cp -rt {p} x.py", False),
        (f"cp --target-directory={p} x.py", False),
        (f"mv --target {p} x.py", False),
        (f"cp x.py {p}", False),
        (f"Copy-Item x.py {p}", True),
    ):
        statements = plg.read(cmd, str(tmp_path), ps)
        assert plg.production_checkout_shell_app_write_violations(statements), cmd
    for cmd, ps in (
        (f"Copy-Item {p}/server.py {out}", True),
        (f"Copy-Item -Path {p}/server.py -Destination {out}", True),
        (f"Copy-Item -LiteralPath:{p}/server.py {out}", True),
        (f"cp {p}/server.py {out}", False),
        (f"cp -r {p}/static {out}", False),
    ):
        statements = plg.read(cmd, str(tmp_path), ps)
        assert not plg.production_checkout_shell_app_write_violations(statements), cmd


def test_a_delete_or_move_of_the_checkout_or_a_folder_holding_it_is_refused(tmp_path):
    """INDUCED: each passing on main d736f6450 2026-11-30, `rm -rf` of the checkout among them.

    The rail kept a file of the checkout and never the checkout itself, so a delete of it, of a
    folder holding it (`..` from a sibling worktree) or of a pattern there took it whole, with the
    record inside; a move takes its sources away as much as a delete. `~` is the user's home.
    """
    primary = plg._primary_worktree_root(ROOT) or ROOT
    p = primary.as_posix()
    holder = primary.parent.as_posix()
    out = (tmp_path / "x.py").as_posix()
    for cmd, ps in (
        (f"rm -rf {p}", False),
        (f"Remove-Item -Recurse -Force {p}", True),
        (f"rm -rf {holder}", False),
        (f"rm -rf {holder}/*", False),
        (f"rm -f {p}/static/*.js", False),
        (f"mv {p}/server.py {out}", False),
        (f"Move-Item {p}/server.py {out}", True),
        (f"rsync -a --remove-source-files {p}/static {tmp_path.as_posix()}", False),
        (f"robocopy {p}/static {tmp_path.as_posix()} /MOVE", True),
    ):
        statements = plg.read(cmd, str(tmp_path), ps)
        assert plg.production_checkout_shell_app_write_violations(statements), cmd
    for cmd, ps in (
        (f"rm -rf {(tmp_path / 'build').as_posix()}", False),
        (f"Remove-Item -Recurse {(tmp_path / 'build').as_posix()}", True),
        (f"mv {out} {(tmp_path / 'y.py').as_posix()}", False),
        (f"rsync -a {p}/static {tmp_path.as_posix()}", False),
    ):
        statements = plg.read(cmd, str(tmp_path), ps)
        assert not plg.production_checkout_shell_app_write_violations(statements), cmd
    assert Path(plg._join_dir(str(tmp_path), "~/x")) == Path.home() / "x", "~ is the home"


def test_a_link_into_the_checkout_is_removed_as_a_link(tmp_path):
    """A worktree's `.venv` is a junction to production's; housekeeping unlinks it first.

    INDUCED: the housekeeping skill's `cmd /c rmdir <worktree>\\.venv`, on a link that exists, was
    refused on main d736f6450: the rail followed the link to the folder it points to, which a
    delete of the link leaves alone. A delete that descends may go through it, and stays refused.
    """
    primary = plg._primary_worktree_root(ROOT) or ROOT
    link = tmp_path / "venv"
    if os.name == "nt":
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(primary / "tools")])
        assert made.returncode == 0, "a junction is made as the worktrees' are"
    else:
        link.symlink_to(primary / "tools", target_is_directory=True)
    try:
        for cmd, ps in (
            (f"cmd /c rmdir {link}", True),
            (f"rm {link.as_posix()}", False),
            (f"Remove-Item {link}", True),
            (f"mv {link.as_posix()} {(tmp_path / 'old').as_posix()}", False),
        ):
            statements = plg.read(cmd, str(tmp_path), ps)
            assert not plg.production_checkout_shell_app_write_violations(statements), cmd
        for cmd, ps in (
            (f"rm -rf {link.as_posix()}", False),
            (f"cmd /c rmdir /s /q {link}", True),
            (f"Remove-Item -Recurse -Force {link}", True),
        ):
            statements = plg.read(cmd, str(tmp_path), ps)
            assert plg.production_checkout_shell_app_write_violations(statements), cmd
    finally:  # the link alone, never what it points to
        if os.name == "nt":
            os.rmdir(link)
        else:
            link.unlink()


def test_a_shell_write_to_a_production_file_is_refused_and_devices_are_not():
    """The shell rail places each write destination with `live_file`, in this repository's own.

    A redirect into static/ or docs/ of the production checkout is refused; a device
    (`/dev/null`, and `NUL` where Windows makes it one) or an empty name is no file there, and
    placing it does not raise.
    """
    primary = plg._primary_worktree_root(ROOT) or ROOT
    for cmd in ("echo x > static/x.js", "echo x > docs/x.md"):
        bad = plg.production_checkout_shell_app_write_violations(plg.read(cmd, str(primary)))
        assert len(bad) == 1 and "PROD_CHECKOUT_EDIT" in bad[0], bad
    devices = ("echo x > NUL", "echo x > nul") if os.name == "nt" else ()
    for cmd in ("echo x > /dev/null", 'echo x > ""', *devices):
        assert (
            plg.production_checkout_shell_app_write_violations(plg.read(cmd, str(primary))) == []
        ), cmd
