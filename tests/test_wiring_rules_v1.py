"""tools/wiring_rules.py: the operator's five rules reach the agent on every message he sends.

Run as `.claude/settings.json` wires it.
"""

from __future__ import annotations

import json
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from tools.keep_going import ORDERS

pytestmark = pytest.mark.rail

REPO = Path(__file__).resolve().parent.parent


def test_every_message_carries_the_three_rules_and_the_three_questions():
    settings = json.loads((REPO / ".claude" / "settings.json").read_text(encoding="utf-8"))
    wired = [h["command"] for e in settings["hooks"]["UserPromptSubmit"] for h in e["hooks"]]
    assert wired == [".venv/Scripts/python.exe -m tools.wiring_rules"]
    done = subprocess.run(
        [sys.executable, "-m", "tools.wiring_rules"],
        input=json.dumps(
            {
                "hook_event_name": "UserPromptSubmit",
                "prompt": "go",
                "session_id": f"wiring-test-{uuid.uuid4().hex}",
            }
        ),
        capture_output=True,
        text=True,
        cwd=REPO,
        check=True,
    )
    out = json.loads(done.stdout)["hookSpecificOutput"]
    assert out["hookEventName"] == "UserPromptSubmit"
    said = out["additionalContext"]
    assert "simple wiring job" in said
    # all code, and every answer, proposal and change: never a list of folders or only edits
    assert "all code in the repository and to every answer, proposal and change" in said
    assert "app/" not in said and "product" not in said and "edit" not in said
    assert "as Schwab sends it" in said
    assert "what a bank would do" in said
    assert "Which Schwab field, or which registered derived value?" in said
    assert "What is the simplest direct wire?" in said
    assert "What would a bank do?" in said
    # operator 2026-11-05: "everything we do is repo wide"; "always end to end repairs"
    assert "Everything is repo wide" in said and "every ticker" in said
    assert "Every repair is end to end" in said and "never a patch" in said
    assert "Is it repo wide? Is every link repaired at its source?" in said
    # operator 2026-11-07: "once i tell you do something, you must do it"; 2026-11-08: "you must
    # ask if it's an order and if it is an order then you must immediately tell me if it breaks"
    assert "This is MESSAGE 1. Ask the operator whether it is an order" in said
    assert "`MESSAGE 1 READ: ORDER - <what it orders>; BREAKS: <what, or nothing>`" in said
    assert "`MESSAGE 1 READ: NOT AN ORDER - <why>`" in said
    assert "`ORDER 1 DONE: <evidence>`" in said and "`ORDER 1 PUSHBACK: <reason>`" in said


def test_a_message_never_repeats_the_earlier_orders():
    """What every message carries stays a few lines: the earlier orders are the conversation's own.

    Operator 2026-11-30: everything proportional to the app. Repeating every order already given on
    every message grew to 44 KB a message. INDUCED: a session whose ledger holds one order.
    """
    session = f"wiring-test-{uuid.uuid4().hex}"
    ledger = ORDERS / f"{session}.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    order = "fix all 13 now " * 30
    ledger.write_text(
        json.dumps({"n": 1, "message": order})
        + "\n"
        + json.dumps({"read": 1, "order": True})
        + "\n",
        encoding="utf-8",
    )
    try:
        done = subprocess.run(
            [sys.executable, "-m", "tools.wiring_rules"],
            input=json.dumps(
                {"hook_event_name": "UserPromptSubmit", "prompt": "next", "session_id": session}
            ),
            capture_output=True,
            text=True,
            cwd=REPO,
            check=True,
        )
    finally:
        ledger.unlink()
    said = json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "This is MESSAGE 2." in said
    assert "fix all 13 now" not in said and len(said) < 2_000
