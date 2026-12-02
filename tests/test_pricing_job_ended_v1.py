"""A pricing-thread job's end: a failure is logged with its error; one the stop cancelled is not.

Seen on production 2026-12-02 07:59:07 CT: at a clean stop the queued pricing jobs are cancelled
(#1572), and the callback asked a cancelled future for its exception, which raises CancelledError,
logged as "exception calling callback". INDUCED: futures in each state, as concurrent.futures sets
them.
"""

from __future__ import annotations

import logging
from concurrent.futures import Future

import pytest

import server


def test_a_job_the_stop_cancelled_logs_nothing_and_raises_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A cancelled job is not a failure: no warning, no CancelledError out of the callback."""
    done: Future[None] = Future()
    assert done.cancel()
    with caplog.at_level(logging.WARNING):
        server._pricing_job_ended(done)
    assert caplog.records == []


def test_a_job_that_failed_is_logged_with_its_error(caplog: pytest.LogCaptureFixture) -> None:
    """A job that raised is logged once, with its message and its traceback."""
    done: Future[None] = Future()
    assert done.set_running_or_notify_cancel()
    done.set_exception(ValueError("chain unreadable"))
    with caplog.at_level(logging.WARNING):
        server._pricing_job_ended(done)
    assert [r.getMessage() for r in caplog.records] == [
        "a job of the pricing thread failed: chain unreadable"
    ]
    assert caplog.records[0].exc_info is not None


def test_a_job_that_finished_logs_nothing(caplog: pytest.LogCaptureFixture) -> None:
    """A job that ran to its end is not logged."""
    done: Future[None] = Future()
    assert done.set_running_or_notify_cancel()
    done.set_result(None)
    with caplog.at_level(logging.WARNING):
        server._pricing_job_ended(done)
    assert caplog.records == []
