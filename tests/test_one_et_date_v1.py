"""An instant's ET date has one producer, time_et.et_date (AGENTS.md rule 13: a time by time_et).

Every Python file the repository tracks, the tests' included, reads an instant's Eastern date
through it: none turns an instant into Eastern time and takes its date itself
(`datetime.fromtimestamp(t, ET).date()`, `when.astimezone(ET).date()`).
"""

from __future__ import annotations

import ast
import subprocess
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

import time_et

pytestmark = pytest.mark.rail

ROOT = Path(__file__).resolve().parent.parent
#: the one producer
PRODUCER = "time_et.py"


def _eastern(node: ast.expr) -> bool:
    """Whether `node` names the Eastern zone: `ET` or `<module>.ET`."""
    return (isinstance(node, ast.Name) and node.id == "ET") or (
        isinstance(node, ast.Attribute) and node.attr == "ET"
    )


def _own_et_date(node: ast.Call) -> bool:
    """Whether `node` is `<x>.fromtimestamp(..., ET).date()` or `<x>.astimezone(ET).date()`."""
    if not (
        isinstance(node.func, ast.Attribute)
        and node.func.attr == "date"
        and isinstance(inner := node.func.value, ast.Call)
        and isinstance(inner.func, ast.Attribute)
        and inner.func.attr in {"fromtimestamp", "astimezone"}
    ):
        return False
    return any(_eastern(a) for a in inner.args) or any(
        k.arg == "tz" and _eastern(k.value) for k in inner.keywords
    )


def _sites(text: str) -> list[int]:
    """The lines of `text` that take an ET date themselves."""
    calls = (n for n in ast.walk(ast.parse(text)) if isinstance(n, ast.Call))
    return [n.lineno for n in calls if _own_et_date(n)]


def test_every_et_date_of_an_instant_is_time_ets():
    """No tracked Python file but time_et.py takes an instant's Eastern date itself."""
    tracked = subprocess.run(
        ["git", "ls-files", "*.py", "*.pyi"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.split()
    assert len(tracked) > 300  # the whole repository (388 files on 2026-12-07), never a part
    found = [
        f"{path}:{line}"
        for path in tracked
        if path != PRODUCER
        for line in _sites((ROOT / path).read_text(encoding="utf-8"))
    ]
    assert found == [], "take the ET date with time_et.et_date:\n" + "\n".join(found)


def test_the_check_finds_each_way_of_writing_it():
    """INDUCED: each form the check refuses is found, and time_et.et_date's own call is not."""
    text = (
        "a = datetime.fromtimestamp(t, ET).date()\n"
        "b = datetime.fromtimestamp(t / 1000, tz=time_et.ET).date()\n"
        "c = now.astimezone(ET).date()\n"
        "d = (\n    _dt.fromtimestamp(t, ET)\n    .date()\n)\n"
        "e = time_et.et_date(t)\n"
        "f = datetime.fromtimestamp(t, UTC).date()\n"
    )
    assert _sites(text) == [1, 2, 3, 5]  # a call written over lines is found on its first


def test_the_et_date_is_eastern_across_midnight_and_daylight_saving():
    """Eastern midnight, not UTC's, ends a date, in standard and in daylight time alike."""
    # 2026-11-11 04:30 UTC is 23:30 EST on 11-10; 2026-07-01 03:30 UTC is 23:30 EDT on 06-30
    assert time_et.et_date(datetime(2026, 11, 11, 4, 30, tzinfo=UTC).timestamp()) == date(
        2026, 11, 10
    )
    assert time_et.et_date(datetime(2026, 7, 1, 3, 30, tzinfo=UTC)) == date(2026, 6, 30)
    assert time_et.et_date(datetime(2026, 7, 1, 4, 0, tzinfo=UTC)) == date(2026, 7, 1)
