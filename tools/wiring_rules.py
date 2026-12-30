"""The operator's five rules and his checklist's, put in front of the agent on every message.

The hook is UserPromptSubmit. Wired by `.claude/settings.json`.

    python -m tools.wiring_rules < payload.json
Prints Claude Code's hook JSON with the rules as `additionalContext`. It refuses nothing: that they
were applied is the builder's audit (AGENTS.md rule 14). It also records the message as the
session's next message (tools/keep_going.record_message), which the Stop hook holds the turn open
on until the agent reads it, and, read as an order, answers it. The earlier orders are the
conversation's own and are not repeated here: what every message carries stays a few lines.
"""

from __future__ import annotations

import json
import sys

from tools.keep_going import record_message

RULES = (
    "The operator's five rules (they decide every question):\n"
    "1. This is a simple wiring job: Schwab -> program -> page, fewest hops, nothing extra.\n"
    "2. We use Schwab's data, as Schwab sends it; a value is derived only where Schwab does not"
    " send it.\n"
    "3. This is a financial app: answer each question by what a bank would do.\n"
    "4. Everything is repo wide: every rule, fix, check, test and answer covers every file of the"
    " repository and every ticker, never only the place a problem showed.\n"
    "5. Every repair is end to end: trace every link from cause to screen with evidence, repair"
    " each at its source, and test each way it can fail in real use (block, stall, crash,"
    " restart halfway, arrive late, twice or not at all); never a patch.\n"
    "They apply to all code in the repository and to every answer, proposal and change. For each,"
    " answer in one line each: Which"
    " Schwab field, or which registered derived value? What is the simplest direct wire? What"
    " would a bank do? Is it repo wide? Is every link repaired at its source?"
)

#: the finish checklist's standing rules and the four points of every change they are checked
#: at (operator 2026-12-29: "why can't you have one hook that says these are the rules i follow
#: from the checklist?"; "you must check each and everyone before you code, after you code, after
#: you merge and push and put into production")
CHECKPOINTS = (
    "\nThe finish checklist's standing rules are checked one by one, each check written in its"
    " item with the evidence, at four points of every change: before coding, after coding, after"
    " the push and the merge, and after the deploy. They head THE FINISH CHECKLIST"
    " (Trading/confluence_review_notes.md): the standard of work, 1 simplify continually, 2 work"
    " from the list, 3 built means wired, 4 faster at the same accuracy, 5 accurate and honest in"
    " every report, 6 nothing waits for the close."
)

#: what the agent is told about the operator's message it is reading
MESSAGE = (
    "\nThis is MESSAGE {n}. Ask the operator whether it is an order, giving your reading, and if it"
    " is one, tell him at once whether it breaks anything or conflicts with an earlier order: a"
    " line `MESSAGE {n} READ: ORDER - <what it orders>; BREAKS: <what, or nothing>` or"
    " `MESSAGE {n} READ: NOT AN ORDER - <why>`. An order is done, not chosen: answer it with"
    " `ORDER {n} DONE: <evidence>`, or `ORDER {n} PUSHBACK: <reason>` only when it is not allowed"
    " or not possible."
)


#: what the agent is told when the ledger cannot record the operator's message. The hook still
#: exits 0: on UserPromptSubmit, exit 2 erases his prompt, and any other failure lets it through
#: unrecorded with nothing said (Claude Code's hooks reference, exit code 2 behavior)
UNRECORDED = (
    "\nTHE ORDER LEDGER COULD NOT RECORD THIS MESSAGE ({why}). Read it as the operator's message"
    " all the same, give its reading and answer in your reply, and fix tools/wiring_rules.py."
)


def main() -> int:
    said = RULES + CHECKPOINTS
    try:
        payload = json.load(sys.stdin)
        n = record_message(payload)
        if n is not None:
            said += MESSAGE.format(n=n)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        said += UNRECORDED.format(why=repr(e))
    # the one event this hook is wired to (.claude/settings.json); a payload it could not read
    # names none
    out = {"hookEventName": "UserPromptSubmit", "additionalContext": said}
    print(json.dumps({"hookSpecificOutput": out}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
