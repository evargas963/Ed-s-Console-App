"""Prose in code: a comment that tells history (AGENTS.md rule 1), in every code file tracked.

History is a date, a work item, a pull request, an incident, or what code once was; it belongs
in the commit message. "No longer" and "the operator asked" describe today's behavior (a
contract no longer held, the pan the person at the screen asked for), so they are not history.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath

HISTORY = re.compile(
    r"\b20\d\d-\d\d-\d\d\b|\boperator 20\d\d|\boperator ruled|\bRC-\d+|\bPR ?#?\d+|"
    r"(?<![\w&])#\d{3,}\b|\bincident\b|\bused to\b|\bpreviously\b|"
    r"\bwas (?:removed|replaced|changed)",
    re.I,
)
#: the code the repository holds, by suffix: Python, JavaScript, the workflows and settings, and
#: the batch files; a document, a page's markup or captured data is not code
CODE = frozenset({".py", ".js", ".mjs", ".yml", ".yaml", ".toml", ".cmd", ".bat", ".ps1"})


def code_files(tracked: list[str]) -> list[str]:
    """Return every code file of `tracked`, but what the repository did not write.

    A vendored library and captured Schwab data are another's words, kept as they came.
    """
    return [
        f
        for f in tracked
        if PurePosixPath(f).suffix in CODE and "vendor" not in f and "/fixtures/" not in f
    ]


def prose_in_code(text: str) -> list[tuple[int, str]]:
    """Return each comment line of `text` that tells history, with its line number."""
    found = []
    for n, line in enumerate(text.splitlines(), 1):
        s = line.strip()
        comment = s.startswith(("#", "//", "*")) or "  # " in line or " // " in line
        if comment and HISTORY.search(s):
            found.append((n, s))
    return found
