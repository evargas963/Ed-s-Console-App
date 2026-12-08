"""A vendor outage degrades a capability; it does not decide whether the app exists.

docs/ARCHITECTURE.md "Failure domains" separates application availability from capability
availability:

    Schwab unavailable
        -> app stays alive
        -> Schwab capability unavailable/degraded
        -> Schwab-dependent decision influence fails closed

`config.schwab_credentials`, the gate `schwab_client` refuses on, blocks absent and
placeholder credentials; `/api/health` publishes the capability from the capture daemon's heartbeat
(the daemon is the only Schwab client), so health can never advertise a Schwab connection that is
not open.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import live_market_plane as lmp
import server
import time_et
from app.market_data.schwab.streaming import capture
from config import load_dotenv_file, schwab_credentials
from feed import schwab_client
from stream_spine import HealthRegistry, MessageBus
from tests.feed_live_helper import beat_with_no_page

pytestmark = pytest.mark.rail

REPO = Path(__file__).resolve().parent.parent

LIVE_KEY = "LiveLookingKey1234567890"
LIVE_SECRET = "LiveLookingSecret098765"

SCHWAB_ENV = ("SCHWAB_API_KEY", "SCHWAB_APP_SECRET", "ED_CI_OFFLINE")


def _blocked(**env: str) -> bool:
    """Whether config.schwab_credentials blocks, in a fresh interpreter with exactly `env` set.

    Its environment holds exactly `env` of the Schwab settings (each test states the situation
    it is testing).
    """
    base = {k: v for k, v in os.environ.items() if k not in SCHWAB_ENV}
    done = subprocess.run(
        [
            sys.executable,
            "-c",
            "import config; c = config.build_config(); "
            "print(config.schwab_credentials(c.api_key, c.app_secret) is None)",
        ],
        cwd=REPO,
        env={**base, **env},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip() == "True"


# ==================================================== the capability gate and fail-closed


def test_the_secrets_file_sets_what_is_not_set_and_never_what_is(tmp_path):
    """An entry point loads the host's secrets file once (config.load_dotenv_file).

    A variable the file names and the environment lacks is set from it; one already set keeps
    its value. The values are a test's, no credential. A file that is not there loads nothing.
    """
    fresh, held = "ED_TEST_DOTENV_FRESH", "ED_TEST_DOTENV_HELD"
    env_file = tmp_path / ".env"
    env_file.write_text(f"{fresh}=from-file\n{held}=from-file\n", encoding="utf-8")
    os.environ[held] = "already-set"
    try:
        load_dotenv_file(tmp_path / "absent.env")
        assert fresh not in os.environ
        load_dotenv_file(env_file)
        assert (os.environ[fresh], os.environ[held]) == ("from-file", "already-set")
    finally:
        os.environ.pop(fresh, None)
        os.environ.pop(held, None)


def test_absent_credentials_block_live_schwab():
    """PROOF 4a. Absent credentials block.

    With none, no client is built and no call goes out unauthenticated.
    """
    assert _blocked() is True, "no credentials must block live Schwab"
    assert schwab_credentials("", "") is None
    assert _blocked(SCHWAB_API_KEY=LIVE_KEY, SCHWAB_APP_SECRET=LIVE_SECRET) is False, (
        "PROOF 3: live credentials must NOT be blocked"
    )
    assert (
        _blocked(SCHWAB_API_KEY=LIVE_KEY, SCHWAB_APP_SECRET=LIVE_SECRET, ED_CI_OFFLINE="1") is True
    ), "CI offline must still block"
    # credentials handed to the gate are judged as handed, whatever the environment
    assert schwab_credentials(LIVE_KEY, LIVE_SECRET) == (LIVE_KEY, LIVE_SECRET)


def test_an_unavailable_capability_cannot_serve_live_data():
    """PROOF 4b. Fail closed at the one refusal site — no client, so no call.

    Nothing may reach the money path from an unavailable capability: not a client, not a
    fabricated quote, not a stale substitute.
    """
    state = schwab_client.build_client_from_token("nonexistent.json", "", "")
    assert state.ok is False and state.client is None, state
    assert "UNAVAILABLE" in state.message, state.message


# ================================================================= app availability


def test_health_reports_the_daemons_schwab_socket_and_the_app_stays_ok():
    """PROOF 1c/2. The app answers (HTTP 200) while Schwab is UNAVAILABLE, and health says which.

    Schwab is
    the capture daemon's (the console makes no Schwab call): its heartbeat says whether its Schwab
    socket is open and, when not, why, in its own words (the real daemon's status here); no
    current heartbeat is UNAVAILABLE, never AVAILABLE.
    """
    answer = TestClient(server.app, base_url="http://127.0.0.1").get("/api/health")
    assert answer.status_code == 200, "a vendor outage must not make the application unhealthy"
    payload = answer.json()
    assert payload["capabilities"] == {
        "schwab": "UNAVAILABLE",
        "schwab_reason": "the capture daemon's heartbeat is not current",
    }

    lmp.record_feed_heartbeat(
        beat_with_no_page(
            capture.Daemon(MessageBus(), HealthRegistry(), ["SPY", "$SPX"]).status(time_et.now())
        )
    )
    payload = server.health()
    assert payload["capabilities"] == {
        "schwab": "UNAVAILABLE",
        "schwab_reason": "NOT CONNECTED: the stream is logging in, "
        "or its connection has just ended",
    }

    now = time_et.now()
    lmp.record_feed_heartbeat(
        beat_with_no_page(
            {
                **capture.Daemon(MessageBus(), HealthRegistry(), ["SPY", "$SPX"]).status(now),
                "schwab_socket_open": True,
            }
        )
    )
    answer = TestClient(server.app, base_url="http://127.0.0.1").get("/api/health")
    assert answer.status_code == 200
    payload = answer.json()
    assert payload["capabilities"] == {"schwab": "AVAILABLE"}
    assert set(payload) == {"capabilities"}, (
        "health serves nothing no reader reads (the hooks read neither the session nor the hours "
        "since message 70; the HTTP 200 says the program answered)"
    )
