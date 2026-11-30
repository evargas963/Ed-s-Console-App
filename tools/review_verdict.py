"""The automated reviewer's verdict: its answer's last line, `REVIEW: PASS` or `REVIEW: FAIL`.

`.github/workflows/review.yml` runs Claude Code on a pull request's diff. The action writes the
session's messages to its execution file, a JSON list: the `system` `init` message names the tools
the session held, and the `result` message holds the answer (`base-action/src/run-claude-sdk.ts`
at the pinned commit). This writes the answer and the tools to the job summary and the log, and
passes only on `REVIEW: PASS` from a session that held Read, Grep and Glob alone: a FAIL fails the
job, and so does an answer with no verdict, no answer at all (a missing verdict is never a pass),
or a session that held a tool that runs, writes or sends.

The answer is the model's text about code it was given: the log prints it with workflow commands
stopped (GitHub's `::stop-commands::`), so no line of it is read as one.

    python tools/review_verdict.py <execution file> <job summary file>
"""

from __future__ import annotations

import json
import logging
import secrets
import sys
from pathlib import Path

log = logging.getLogger("review_verdict")

PASS = "REVIEW: PASS"
FAIL = "REVIEW: FAIL"
#: the only tools the reviewer may hold: it reads, and nothing it reads can make it run a command,
#: write a file or reach the network
READ_ONLY = frozenset({"Read", "Grep", "Glob"})
#: what the job says for each verdict; an answer with no verdict, or none, fails as a FAIL does
SAYS = {
    PASS: "REVIEW: PASS: no blocking finding.",
    FAIL: "REVIEW: FAIL: a blocking finding, above.",
    None: "No verdict: the answer does not end with REVIEW: PASS or REVIEW: FAIL alone on a line.",
}

#: the execution file's messages; an alias any Python 3 the runner holds reads
Session = list[dict[str, object]]


def session(execution_file: str) -> Session | None:
    """Return the session's messages, or None when the action ran none (it names no file)."""
    if not execution_file:
        return None
    return json.loads(Path(execution_file).read_text(encoding="utf-8"))


def tools(messages: Session | None) -> list[str] | None:
    """Return the tools the session held, from its init message, or None when it sent none."""
    if messages is None:
        return None
    inits = [m for m in messages if m.get("type") == "system" and m.get("subtype") == "init"]
    held = inits[0].get("tools") if inits else None
    return sorted(str(t) for t in held) if isinstance(held, list) else None


def answer(messages: Session | None) -> str | None:
    """Return the text of the session's last result message, or None when it gave none."""
    if messages is None:
        return None
    results = [m for m in messages if m.get("type") == "result"]
    text = results[-1].get("result") if results else None
    return text if isinstance(text, str) else None


def verdict(text: str | None) -> str | None:
    """Return PASS or FAIL when the answer's last line is exactly one of them, else None."""
    if text is None:
        return None
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines and lines[-1] in (PASS, FAIL) else None


def main(argv: list[str]) -> int:
    """Write the answer, its verdict and the session's tools to the summary and the log.

    Return 0 on a PASS from a read-only session, else 1.
    """
    execution_file, summary_file = argv
    messages = session(execution_file)
    held = tools(messages)
    text = answer(messages)
    found = verdict(text)
    says = SAYS[found]
    if found == PASS and (held is None or not READ_ONLY.issuperset(held)):
        says = f"REVIEW: PASS from a session that held {held}, not only {sorted(READ_ONLY)}."
    with Path(summary_file).open("a", encoding="utf-8") as summary:
        summary.write(f"## Review\n\n{says}\n\nThe session's tools: {held}.\n\n")
        if text is not None:
            summary.write(f"{text.strip()}\n")
    resume = secrets.token_hex(16)
    log.info("::stop-commands::%s", resume)
    if text is not None:
        log.info("%s", text.strip())
    log.info("::%s::", resume)
    log.info("The session's tools: %s.", held)
    if says == SAYS[PASS]:
        log.info("%s", says)
        return 0
    log.error("::error::%s", says)
    return 1


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    sys.exit(main(sys.argv[1:]))
