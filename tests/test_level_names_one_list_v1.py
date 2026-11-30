"""Every screen names an option level by the one list, served with the page.

`terrain_engine.OPTION_LEVELS` holds each level's key and its one name (AGENTS.md rule 17). The
page the console serves carries it (meta ed-level-names), and the page draws each name from it by
its key (tests/e2e/console-level-names.spec.js); the program's own sentences about a level say
the list's name.
"""

from __future__ import annotations

import html
import json
import re

import pytest

import server
from calc.terrain_engine import (
    FLIP_CURVE_DISAGREES,
    FLIP_RELATION_TEXT,
    OPTION_LEVELS,
)
from calc.terrain_read import LEVEL_ABOVE, LEVEL_AT, LEVEL_BELOW

pytestmark = pytest.mark.no_schwab_value

NAMES = dict(OPTION_LEVELS)


def test_the_page_is_served_with_the_one_list_of_level_names():
    page = bytes(server.root().body).decode("utf-8")
    meta = re.search(r'<meta name="ed-level-names" content="([^"]*)" />', page)
    assert meta is not None
    assert json.loads(html.unescape(meta.group(1))) == NAMES


def test_the_programs_sentences_about_the_flip_say_its_name_in_the_list():
    flip = NAMES["gamma_flip"]
    assert {
        LEVEL_ABOVE: f"Above {flip}",
        LEVEL_AT: f"At {flip}",
        LEVEL_BELOW: f"Below {flip}",
        None: None,
    } == FLIP_RELATION_TEXT
    assert FLIP_CURVE_DISAGREES.startswith(f"{flip} is placed by a modelled curve")
