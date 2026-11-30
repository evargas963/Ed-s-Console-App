"""Deleting, moving, overwriting or unprotecting a file under data/ is refused at the agent layer.

data/ is gitignored, so nothing in it has a history to restore from. The guard judges what a
command RUNS, not text that mentions the folder; restores into it and reads stay legal.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tools import operator_law_guard as guard

pytestmark = pytest.mark.rail

REPO = Path(__file__).resolve().parent.parent

#: The protected tree and the backups folder, as the commands below name them.
D = "data/"
B = "backups/"


def _named(group: str, cmds: list[str]) -> list:
    """Each of `cmds` as a case whose id names its group and the command."""
    return [pytest.param(cmd, id=f"{group}: {cmd}") for cmd in cmds]


@pytest.mark.parametrize(
    "cmd",
    [
        *_named(
            "delete, remove, move, python file removal or redirect-overwrite",
            [
                f"rm -f {D}ed_console.db",
                f"rm -rf {D}",
                f"del {D}ed_console.db",
                f"erase {D}ed_console.db",
                f"Remove-Item {D}x.db",
                f"Remove-Item -Recurse -Force {D}",
                f"mv {D}ed_console.db /tmp/x",
                f"Move-Item {D}ed_console.db C:/temp/",
                f"python -c \"import os; os.remove('{D}ed_console.db')\"",
                f"python -c \"import shutil; shutil.rmtree('{D}')\"",
                f"echo x > {D}ed_console.db",
            ],
        ),
        *_named(
            "python from a heredoc, a shell heredoc or removing the OS protection",
            [
                f"python - <<'EOF'\nimport shutil\nshutil.rmtree('{D}')\nEOF",
                "python - <<'EOF'\nfrom pathlib import Path\n"
                f"Path('{D}ed_console.db').unlink()\nEOF",
                "python - <<'EOF'\nfrom pathlib import Path\n"
                f"Path('{D}ed_console.db').write_bytes(b'')\nEOF",
                f"python - <<'EOF'\nopen('{D}ed_console.db', 'w').close()\nEOF",
                f"bash <<'EOF'\nrm -f {D}stream_capture.db\nEOF",
                f"icacls {D}ed_console.db /remove:d someuser",
                f"icacls C:/repo/{D} /reset",
                f"cd /c/repo && rm -rf {D}",
            ],
        ),
    ],
)
def test_destruction_of_an_unrecoverable_tree_is_refused(cmd):
    """Code that would destroy data/ or unprotect it is refused.

    Delete, remove, move, python file removal and redirect-overwrite of data/; Python run from a
    heredoc, a shell heredoc, and removing the OS protection.
    """
    assert any(f"under {D}" in b for b in guard.bash_violations(cmd)), f"NOT blocked: {cmd}"


#: the one database as its files are named (data/ed.db, its -wal and -shm)
DB = f"{D}ed.db"


@pytest.mark.parametrize(
    ("cmd", "powershell"),
    [
        *[
            pytest.param(c, False, id=f"bash: {c}")
            for c in (
                # repo-review H6: no guard read SQL
                f'sqlite3 {DB} "DROP TABLE stream_quotes_raw"',
                f'sqlite3 {DB} "DELETE FROM stream_quotes_raw"',
                f'sqlite3 {DB} "VACUUM"',
                f'sqlite3 {DB} "UPDATE stream_quotes_raw SET last = 0"',
                f'sqlite3 {DB} "INSERT INTO stream_quotes_raw VALUES (1)"',
                f'sqlite3 {DB} "PRAGMA journal_mode = DELETE"',
                f"sqlite3 {DB} < drop.sql",
                f'sqlite3 {DB} ".read drop.sql"',
                'sqlite3 ed.db "DROP TABLE x"',
                f"python -c \"import sqlite3; sqlite3.connect('{DB}').execute('DROP TABLE x')\"",
                # repo-review H2: deletes and overwrites the guard did not see
                f"find . -path './{D}*' -delete",
                "find . -name 'ed.db' -delete",
                "find . -name 'ed.db*' -exec rm {} +",
                "python -c \"import os; os.remove(os.path.join('data', 'ed.db'))\"",
                "python -c \"from pathlib import Path; (Path('data') / 'ed.db').unlink()\"",
                "git clean --force -dx -- data",
                "rm -f dat[a]/ed.db",
                "rm -f *.db",
                f"dd if=/dev/zero of={DB} bs=1 count=1",
            )
        ],
        *[
            pytest.param(c, True, id=f"powershell: {c}")
            for c in (
                "Clear-Content data\\ed.db",
                "Set-Content data\\ed.db x",
                "Add-Content data\\ed.db x",
                "New-Item -Force data\\ed.db",
                "rni data\\ed.db ed.old",
                "[System.IO.File]::Delete('data\\ed.db')",
                "[System.IO.File]::WriteAllText('data\\ed.db', '')",
            )
        ],
    ],
)
def test_every_way_to_delete_overwrite_or_drop_the_record_is_refused(cmd, powershell):
    """What Schwab sent is never changed (Standard of care 6), however the command spells it.

    INDUCED: each form repo-review found passing on main 2026-11-30 (H2, H6), plus the SQL that
    writes: against the database, sqlite3 reads only.
    """
    said = guard.bash_violations(cmd, powershell=powershell)
    assert any(f"under {D}" in b for b in said), f"NOT blocked: {cmd}"


@pytest.mark.parametrize(
    ("cmd", "powershell"),
    [
        (f"Remove-Item -LiteralPath:{DB}", True),
        (f"Move-Item -Path:{DB} x.db", True),
        ("mv ed.db --target-directory=data", False),
    ],
)
def test_a_path_given_in_its_flags_word_is_still_a_path(cmd, powershell):
    """INDUCED: each passing on main d736f6450 2026-11-30.

    The guard read no word that began with `-`, so PowerShell's `-Path:x` and a long option's
    `--name=x` hid the path inside it.
    """
    said = guard.bash_violations(cmd, powershell=powershell)
    assert any(f"under {D}" in b for b in said), f"NOT blocked: {cmd}"


@pytest.mark.parametrize(
    "cmd",
    [
        f'sqlite3 {DB} "SELECT count(*) FROM stream_quotes_raw"',
        f'sqlite3 {DB} ".schema stream_quotes_raw"',
        f'sqlite3 -readonly {DB} "PRAGMA table_info(stream_quotes_raw)"',
        "python -c \"import sqlite3; sqlite3.connect('file:data/ed.db?mode=ro', uri=True)"
        ".execute('SELECT 1')\"",
        "find . -name '*.pyc' -delete",
        "rm -f *.pyc",
        f"dd if={DB} of=/tmp/ed_copy.db",
        "git clean -n",
    ],
)
def test_reading_the_record_and_cleaning_elsewhere_still_pass(cmd):
    """The record is read as freely as before; a delete that cannot reach it passes."""
    said = guard.bash_violations(cmd)
    assert not any(f"under {D}" in b for b in said), f"wrongly blocked: {cmd}"


@pytest.mark.parametrize(
    "cmd",
    [
        *_named(
            "restore, read or ordinary cleanup",
            [
                # The restore path must never be blocked -- it is the recovery route.
                f"cp {B}db/20260806_203509_ed_console.db {D}ed_console.db",
                f"Copy-Item {B}db/latest.db {D}ed_console.db",
                # Reads and queries are untouched.
                f'sqlite3 {D}ed_console.db "select count(*) from price_bars_1m"',
                f"python -c \"import sqlite3; sqlite3.connect('{D}ed_console.db')\"",
                # Deleting elsewhere is the cleanup work and must stay possible.
                "rm -f /tmp/scratch.txt",
                "rm -f reports/old_report.md",
                "rm -f tools/dead_tool.py",
                "git worktree remove --force ../EdWebConsole-item4",
            ],
        ),
        *_named(
            "text that only mentions a protected path",
            [
                # text written into a file is content, not a command
                f"cat > plan.md <<'EOF'\nMove {D}, logs/ and the token out of the checkout.\n"
                "EOF\nrm plan.md",
                f"cat > notes.md <<'EOF'\nrm -f {D}ed_console.db destroyed it twice\nEOF",
                # a Python string that only mentions a protected path
                f"python - <<'EOF'\nprint('never delete {D}ed_console.db')\nEOF",
                # adding protection is not removing it
                f'icacls {D}ed_console.db /deny "someuser:(DE)"',
                # deleting a temp file whose path shares no protected segment
                "rm ../ap.md",
            ],
        ),
    ],
)
def test_restore_read_and_ordinary_cleanup_pass(cmd):
    """Recovery into data/, reads, deletes elsewhere and text that only mentions it pass.

    The rule judges what runs: prose, file content and protection pass untouched.
    """
    assert not any(f"under {D}" in b for b in guard.bash_violations(cmd)), f"wrongly blocked: {cmd}"


def test_a_commit_message_quoting_a_destructive_command_is_not_blocked():
    """A commit message that quotes a destructive command is not refused.

    `git commit` cannot remove a file, so it is exempt — by verb, not by channel: heredocs stay
    watched everywhere else because they are a real write path.
    """
    msg = (
        f"git commit -F - <<'MSG'\n"
        f"RC-273: I destroyed the database twice.\n"
        f"Once with `mv {D}ed_console.db /tmp/_x`, once with `rm -f {D}ed_console.db`.\n"
        f"Restored from {B}db/20260806_203509_ed_console.db.\n"
        f"MSG"
    )
    assert not any(f"under {D}" in b for b in guard.bash_violations(msg)), (
        "the guard blocks a commit whose message quotes a destructive command"
    )


def test_the_commit_exemption_is_by_verb_not_by_heredoc():
    """A heredoc that is NOT a commit is judged."""
    payload = f"cat <<'EOF' | bash\nrm -f {D}ed_console.db\nEOF"
    assert any(f"under {D}" in b for b in guard.bash_violations(payload)), (
        "a heredoc piped to a shell is a write channel and must stay watched"
    )


def test_the_protected_tree_is_guarded_and_backups_is_not():
    """Destructive is defined by the TARGET's recoverability, not by the verb.

    No database backups are kept (operator's decision), so backups/ is no protected tree.
    """
    assert any(f"under {D}" in b for b in guard.bash_violations(f"rm -rf {D}x"))
    assert not any(f"under {D}" in b for b in guard.bash_violations(f"rm -rf {B}x"))


def test_empty_and_none_commands_do_not_crash():
    assert guard.bash_violations("") == []
    assert guard.bash_violations(None) == []
