"""Each numbered rule of AGENTS.md names its row in rules.toml, and each row's claims are true.

AGENTS.md states the rule; `rules.toml` says what enforces it. A row's checks run where it says,
in a workflow job or a hook stage that exists; its open work items are in ACTIVE_PROGRAM.md; and
the paths its clause names exist (tests/test_governing_docs_v1.py reads rules.toml too).
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

pytestmark = pytest.mark.rail

ROOT = Path(__file__).resolve().parent.parent
#: a numbered rule of AGENTS.md's rules section: its number and its bold name
RULE = re.compile(r"^(\d+)\. \*\*(.+?)\*\*", re.M)
#: a job id under a workflow's `jobs:`
JOB = re.compile(r"^  ([A-Za-z][\w-]*):\s*$", re.M)


def rules_section(agents: str) -> str:
    """Return AGENTS.md's "Rules and what enforces them" section."""
    start = agents.index("## Rules and what enforces them")
    return agents[start : agents.index("\n## ", start + 1)]


def places(root: Path) -> set[str]:
    """Return every place a check can run: the workflows' jobs, the commit stages, the hooks."""
    out: set[str] = set()
    for workflow in sorted((root / ".github" / "workflows").glob("*.yml")):
        text = workflow.read_text(encoding="utf-8")
        out |= set(JOB.findall(text[text.index("\njobs:") :]))
    stages = (root / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    out |= {"commit"} if "default_stages: [pre-commit]" in stages else set()
    out |= {"push"} if "stages: [pre-push]" in stages else set()
    hooks = (root / ".claude" / "settings.json").read_text(encoding="utf-8")
    out |= {"hook"} if '"PreToolUse"' in hooks else set()
    return out


def faults(section: str, rows: list[dict], where: set[str], work: str) -> list[str]:
    """Return each way the register and AGENTS.md's rules section disagree, or a row is untrue."""
    items = re.split(r"\n(?=\d+\. \*\*)", section)[1:]
    stated = {int(n): name for n, name in RULE.findall(section)}
    out = []
    if [r["n"] for r in rows] != sorted(stated):
        out.append(f"rows {[r['n'] for r in rows]} are not rules {sorted(stated)}")
    for row, item in zip(rows, items, strict=False):
        n = row["n"]
        if stated.get(n) != row["name"]:
            out.append(f"rule {n} is named {stated.get(n)!r} in AGENTS.md, {row['name']!r} here")
        flat = " ".join(item.split())
        if (
            not flat.endswith(f"Enforced by: `rules.toml` rule {n}.")
            or flat.count("Enforced by") > 1
        ):
            out.append(f"rule {n} does not end 'Enforced by: `rules.toml` rule {n}.' alone")
        out += [
            f"rule {n} runs in {p!r}, which does not exist" for p in row["runs"] if p not in where
        ]
        out += [
            f"rule {n}'s open item {i} is not in the work list"
            for i in row["open"]
            if not re.search(rf"\b{re.escape(i)}\b", work)
        ]
        if not row["enforced_by"].strip() or not (row["runs"] or row["open"]):
            out.append(f"rule {n} names no check and no work item")
    return out


def _real() -> tuple[str, list[dict], set[str], str]:
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    rows = tomllib.loads((ROOT / "rules.toml").read_text(encoding="utf-8"))["rule"]
    work = (ROOT / "ACTIVE_PROGRAM.md").read_text(encoding="utf-8")
    return rules_section(agents), rows, places(ROOT), work


def test_every_rule_names_its_row_and_every_row_is_true():
    section, rows, where, work = _real()
    assert {
        "commit",
        "push",
        "hook",
        "hardening",
        "locks",
        "pytest-full",
        "pytest-windows",
    } <= where
    assert faults(section, rows, where, work) == []


def test_the_check_refuses_a_row_that_is_missing_misnamed_or_untrue():
    """INDUCED: each fault made in a copy of the real rows, and each named."""
    section, rows, where, work = _real()
    renamed = [dict(rows[0], name="Short"), *rows[1:]]
    assert any("named" in f for f in faults(section, renamed, where, work))
    nowhere = [dict(rows[0], runs=["nightly"]), *rows[1:]]
    assert any(
        "'nightly', which does not exist" in f for f in faults(section, nowhere, where, work)
    )
    unlisted = [dict(rows[0], open=["ENF-999"]), *rows[1:]]
    assert any(
        "ENF-999 is not in the work list" in f for f in faults(section, unlisted, where, work)
    )
    empty = [dict(rows[0], runs=[], open=[]), *rows[1:]]
    assert any("names no check and no work item" in f for f in faults(section, empty, where, work))
    assert any("are not rules" in f for f in faults(section, rows[:-1], where, work))
    restated = section.replace("`rules.toml` rule 2.", "`tests/test_schwab_as_sent_v1.py`.")
    assert restated != section
    assert any("rule 2 does not end" in f for f in faults(restated, rows, where, work))
