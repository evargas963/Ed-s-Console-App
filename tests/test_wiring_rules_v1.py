"""tools/wiring_rules.py: the operator's five rules reach the agent on every message he sends.

Run as `.claude/settings.json` wires it.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from tools.keep_going import ORDERS

pytestmark = pytest.mark.rail

REPO = Path(__file__).resolve().parent.parent


def _hook(stdin: str, temp: Path) -> subprocess.CompletedProcess[str]:
    """Run the hook as `.claude/settings.json` wires it, with its ledger under `temp`."""
    env = {**os.environ, "TMPDIR": str(temp), "TEMP": str(temp), "TMP": str(temp)}
    return subprocess.run(
        [sys.executable, "-m", "tools.wiring_rules"],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=REPO,
        env=env,
        check=False,
    )


def test_every_message_carries_the_three_rules_and_the_three_questions(tmp_path):
    settings = json.loads((REPO / ".claude" / "settings.json").read_text(encoding="utf-8"))
    wired = [h["command"] for e in settings["hooks"]["UserPromptSubmit"] for h in e["hooks"]]
    assert wired == [".venv/Scripts/python.exe -m tools.wiring_rules"]
    session = f"wiring-test-{uuid.uuid4().hex}"
    done = _hook(
        json.dumps({"hook_event_name": "UserPromptSubmit", "prompt": "go", "session_id": session}),
        tmp_path,
    )
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "ed_orders" / f"{session}.jsonl").is_file(), "recorded in the test's folder"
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
    # operator 2026-12-29: "one hook that says these are the rules i follow from the checklist";
    # "check each and everyone before you code, after you code, after you merge and push and put
    # into production"
    assert "The finish checklist's standing rules are checked one by one" in said
    assert "before coding, after coding, after the push and the merge, and after the deploy" in said
    for rule in ("1 simplify continually", "2 work from the list", "3 built means wired"):
        assert rule in said
    for rule in ("4 faster at the same accuracy", "5 accurate and honest", "6 nothing waits"):
        assert rule in said
    # operator 2026-11-07: "once i tell you do something, you must do it"; 2026-11-08: "you must
    # ask if it's an order and if it is an order then you must immediately tell me if it breaks"
    assert "This is MESSAGE 1. Ask the operator whether it is an order" in said
    assert "`MESSAGE 1 READ: ORDER - <what it orders>; BREAKS: <what, or nothing>`" in said
    assert "`MESSAGE 1 READ: NOT AN ORDER - <why>`" in said
    assert "`ORDER 1 DONE: <evidence>`" in said and "`ORDER 1 PUSHBACK: <reason>`" in said


@pytest.mark.parametrize(
    "stdin",
    ["not json", '"a string"', '{"prompt": "go"}', '{"prompt": "go", "session_id": "../x"}'],
)
def test_a_message_the_ledger_cannot_record_still_reaches_the_agent_and_says_so(stdin, tmp_path):
    """INDUCED: a payload the hook cannot read.

    On UserPromptSubmit, exit 2 erases the operator's prompt, and any other non-zero exit lets it
    through unrecorded with nothing said. So the hook exits 0, the five rules still come, and the
    agent is told the ledger did not record his message.
    """
    done = _hook(stdin, tmp_path)
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout)["hookSpecificOutput"]
    assert out["hookEventName"] == "UserPromptSubmit"
    assert "simple wiring job" in out["additionalContext"]
    assert "THE ORDER LEDGER COULD NOT RECORD THIS MESSAGE" in out["additionalContext"]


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
