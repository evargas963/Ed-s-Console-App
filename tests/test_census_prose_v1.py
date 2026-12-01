"""tools.census.prose: the census counts history told in a comment, in every code file tracked.

AGENTS.md rule 1: no prose in code, repo wide. The row read product Python and page JavaScript
only, so 283 comment lines in tests, tools and settings that tell history were never counted
(repo-review W1).
"""

from __future__ import annotations

import pytest

from tools.census.prose import code_files, prose_in_code

pytestmark = pytest.mark.rail


def test_every_code_file_is_read_but_what_the_repository_did_not_write():
    tracked = [
        "server.py",
        "static/js/ed-core.js",
        "tests/test_x_v1.py",
        "tools/census/census.py",
        "locks.ruff.toml",
        "playwright.config.mjs",
        ".github/workflows/locks.yml",
        "start_ed_console.cmd",
        "static/js/vendor/lightweight-charts.js",
        "tests/fixtures/real_chain.json",
        "tests/e2e/fixtures/expiries.js",
        "docs/DATA_FLOW.md",
        "static/index.html",
    ]
    assert code_files(tracked) == tracked[:8]


@pytest.mark.parametrize(
    ("text", "told"),
    [
        # the two spaces written as escapes: this file's own line holds no comment
        ("x = 1\x20\x20# removed in PR #1408\n", [(1, "x = 1\x20\x20# removed in PR #1408")]),
        (
            "// the operator 2026-11-24 asked for it\nf();\n",
            [(1, "// the operator 2026-11-24 asked for it")],
        ),
        ("y = 2\n# this used to read the cache\n", [(2, "# this used to read the cache")]),
        ("  * RC-515: the incident behind it\n", [(1, "* RC-515: the incident behind it")]),
        ("# a contract no longer held is left out\n", []),
        ("# the pan the person at the screen asked for\n", []),
        ('day = "2026-11-24"\n', []),
        ("color = '#123456'\n", []),
    ],
)
def test_a_comment_that_tells_history_is_counted_and_code_is_not(text, told):
    assert prose_in_code(text) == told
