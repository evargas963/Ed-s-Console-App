"""INDUCED, for one run of the pull request: a failure in one half fails the required check."""

import pytest

pytestmark = pytest.mark.rail


def test_a_failure_in_one_half_reaches_the_required_check() -> None:
    """Fail, so the run shows pytest-full and pytest-windows refuse a change on one half."""
    assert 1 + 1 == 3
