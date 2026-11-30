"""tools/review_verdict.py: the reviewer's job passes on REVIEW: PASS alone, never on a guess.

The inputs are execution files in the form the action writes them (a JSON list of the session's
messages: the `init` one names its tools, the `result` one holds the answer;
`base-action/src/run-claude-sdk.ts` at the pinned commit), not market data.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from tools import review_verdict as rv

pytestmark = pytest.mark.rail

FINDING = "server.py:12: rule 3, a second reader of LAST_PRICE beside feed/stream.py's. BLOCKING"
READS = ["Glob", "Grep", "Read"]


@pytest.fixture
def logged(caplog):
    """Return the step's log, as the lines it wrote."""
    caplog.set_level(logging.INFO, logger="review_verdict")
    return caplog


def _session(tmp_path: Path, *messages: dict[str, object], tools: list[str] = READS) -> str:
    """Write an execution file: an init message holding `tools`, then `messages`; its path."""
    init = {"type": "system", "subtype": "init", "tools": tools, "permissionMode": "default"}
    path = tmp_path / "claude-execution-output.json"
    path.write_text(json.dumps([init, *messages]), "utf-8")
    return str(path)


def _result(text: str) -> dict[str, object]:
    return {"type": "result", "subtype": "success", "is_error": False, "result": text}


def _run(tmp_path: Path, execution_file: str) -> tuple[int, str]:
    """Run the step; return its exit code and the job summary it wrote."""
    summary = tmp_path / "summary.md"
    code = rv.main([execution_file, str(summary)])
    return code, summary.read_text(encoding="utf-8")


def test_pass_passes_the_job_and_the_answer_is_in_the_summary(tmp_path, logged):
    answer = "No blocking finding.\nNIT: docs/DATA_FLOW.md:40: a word.\n\nREVIEW: PASS\n"
    code, summary = _run(tmp_path, _session(tmp_path, _result(answer)))
    assert code == 0
    assert summary.startswith(f"## Review\n\n{rv.SAYS[rv.PASS]}\n\n")
    assert f"The session's tools: {READS}." in summary
    assert "NIT: docs/DATA_FLOW.md:40: a word." in summary
    assert logged.messages[-1] == rv.SAYS[rv.PASS]
    assert not [m for m in logged.messages if m.startswith("::error::")]


def test_a_verdict_line_ending_in_crlf_is_the_verdict(tmp_path, logged):
    answer = "No blocking finding.\r\n\r\nREVIEW: FAIL\r\n"
    code, _ = _run(tmp_path, _session(tmp_path, _result(answer)))
    assert code == 1
    assert logged.messages[-1] == f"::error::{rv.SAYS[rv.FAIL]}"


def test_fail_fails_the_job_with_its_finding_shown(tmp_path, logged):
    code, summary = _run(tmp_path, _session(tmp_path, _result(f"{FINDING}\n\nREVIEW: FAIL")))
    assert code == 1
    assert FINDING in summary and rv.SAYS[rv.FAIL] in summary
    assert FINDING in logged.text
    assert logged.messages[-1] == f"::error::{rv.SAYS[rv.FAIL]}"


@pytest.mark.parametrize(
    "messages",
    [
        pytest.param([_result(f"{FINDING}\n**REVIEW: PASS**")], id="verdict-not-alone"),
        pytest.param([_result("REVIEW: PASS\nOne more thing.")], id="text-after-verdict"),
        pytest.param([_result("")], id="empty-answer"),
        pytest.param([{"type": "assistant"}], id="no-result-message"),
        pytest.param([{"type": "result", "subtype": "error_max_turns"}], id="result-no-text"),
    ],
)
def test_an_answer_without_a_verdict_fails_the_job(tmp_path, logged, messages):
    code, summary = _run(tmp_path, _session(tmp_path, *messages))
    assert code == 1
    assert rv.SAYS[None] in summary
    assert logged.messages[-1] == f"::error::{rv.SAYS[None]}"


def test_no_session_is_no_verdict(tmp_path, logged):
    """The action names no execution file when it ran no session: the job fails."""
    code, summary = _run(tmp_path, "")
    assert code == 1
    assert summary == f"## Review\n\n{rv.SAYS[None]}\n\nThe session's tools: None.\n\n"
    assert logged.messages[-1] == f"::error::{rv.SAYS[None]}"


@pytest.mark.parametrize(
    "held",
    [
        pytest.param(["Bash", *READS], id="a-shell"),
        pytest.param([*READS, "WebFetch"], id="the-network"),
        pytest.param([*READS, "mcp__github_comment__update_claude_comment"], id="a-write"),
        pytest.param(None, id="tools-unknown"),
    ],
)
def test_a_pass_from_a_session_that_could_run_write_or_send_fails(tmp_path, logged, held):
    path = _session(tmp_path, _result("No finding.\nREVIEW: PASS"), tools=held)
    code, summary = _run(tmp_path, path)
    assert code == 1
    said = f"REVIEW: PASS from a session that held {held and sorted(held)}, not only {READS}."
    assert said in summary
    assert logged.messages[-1] == f"::error::{said}"


def test_no_line_of_the_answer_is_read_as_a_workflow_command(tmp_path, logged):
    planted = "::add-mask::x\n::error::REVIEW: PASS\nREVIEW: FAIL"
    code, _ = _run(tmp_path, _session(tmp_path, _result(planted)))
    assert code == 1
    stop, shown, resumed = logged.messages[:3]
    assert stop.startswith("::stop-commands::")
    token = stop.removeprefix("::stop-commands::")
    assert len(token) == 32 and token not in planted
    assert shown == planted and resumed == f"::{token}::"
