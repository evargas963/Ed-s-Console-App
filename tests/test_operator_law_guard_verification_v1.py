# crafted command strings prove the action bans block and permit
# correctly.
"""operator_law_guard — the host-wide action bans, in both directions.

The bans are unrecoverable trees, lock disable, blind staging: each blocks its action and stays
quiet on the forms that only look like it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tools import operator_law_guard as guard

pytestmark = pytest.mark.rail

REPO = Path(__file__).resolve().parent.parent


# ── unrecoverable trees ───────────────────────────────────────────────────────────────
def test_appdata_redirect_not_protected_tree():
    """The protected tree is path-segment anchored: `AppData/` is not `data/`."""
    cmd = "git show HEAD:x > /c/scratch/AppData/Local/Temp/out.txt"
    assert not any("under data/" in b for b in guard.bash_violations(cmd))


@pytest.mark.parametrize(
    "cmd",
    [
        "rm data/ed_console.db",
        "> data/x.db",
        "mv data/ed_console.db b",
    ],
)
def test_real_protected_tree_targets_block(cmd):
    assert any("under data/" in b for b in guard.bash_violations(cmd)), cmd


@pytest.mark.parametrize(
    "cmd",
    [
        "cp /tmp/x.db data/ed_console.db",  # a restore INTO the tree is legal
        "git commit -m 'RC-273: refused rm data/ed_console.db'",  # a message describing it
        "ls data/",
        "rm backups/db/x.db",  # backups/ is no protected tree (no backups are kept)
    ],
)
def test_protected_tree_permits_restores_messages_and_reads(cmd):
    assert not any("under data/" in b for b in guard.bash_violations(cmd)), cmd


# ── lock disable ───────────────────────────────────────────────────────────────────────
def test_git_push_dry_run_not_lock_disable():
    for cmd in ("git push -n origin main", "git push --dry-run origin main"):
        out = guard.bash_violations(cmd)
        assert not any("disables a mechanical lock" in v for v in out), (cmd, out)
    for cmd in (
        "git commit -n -m x",
        "git push --no-verify",
        "SKIP=ruff-correctness git commit -m x",
        "$env:SKIP='secrets-and-paths'; git commit -m x",
        "pre-commit uninstall",
        "git -c core.hooksPath=/dev/null commit -m x",
    ):
        out = guard.bash_violations(cmd)
        assert any("disables a mechanical lock" in v for v in out), (cmd, out)


# ── blind staging ──────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "cmd",
    [
        "git add -A",
        "git add --all",
        "git add .",
        "git add -u",
        "git add *",
        'cd "../OtherRepo" && git add -A && git commit -m x',
        # INDUCED: repo-review H4, each passing on main 2026-11-30
        "git add -v -A",
        "git add -f .",
        "git add ./",
        "git add :/",
        "git commit -am x",
        "git commit -a -m x",
        "git commit --all -m x",
    ],
)
def test_blind_staging_blocks(cmd):
    assert any("blind staging" in v for v in guard.bash_violations(cmd)), cmd


@pytest.mark.parametrize(
    "cmd",
    [
        "git add tools/x.py",
        "git add -p",
        "git add tests/ tools/",
        "git add -v tools/x.py",
        "git commit -m 'stage all of it'",
        "git commit --amend -m x",
    ],
)
def test_explicit_staging_passes(cmd):
    assert guard.bash_violations(cmd) == [], cmd
