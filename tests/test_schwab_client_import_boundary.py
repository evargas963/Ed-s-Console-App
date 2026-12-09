"""Schwab import boundary — CI-safe module load without live auth or network."""

from __future__ import annotations

import json
import os
import select
import socket
import subprocess
import sys
import threading
from pathlib import Path

import server
import time_et
from feed import schwab_client

REPO = Path(__file__).resolve().parent.parent


def test_schwab_client_imports_without_constructing_live_client() -> None:
    assert callable(schwab_client.build_client_from_token)
    assert not hasattr(schwab_client, "_client")


def test_build_client_from_token_fails_closed_without_token_file(tmp_path: Path) -> None:
    """Explicit live-looking credentials and no token file: no client.

    ED_CI_OFFLINE does not block explicit ones. The reason names the missing file.
    """
    state = schwab_client.build_client_from_token(
        str(tmp_path / "missing_token.json"),
        api_key="not-a-key",
        app_secret="not-secret",
    )
    assert state.ok is False
    assert state.client is None
    assert "not found" in state.message.lower()


def test_build_config_fail_closed_without_secrets(tmp_path: Path) -> None:
    """With no Schwab credentials the configuration builds, and the one gate builds no client.

    The one gate is `schwab_credentials`, whose None `build_client_from_token` refuses on: no live
    Schwab without credentials (docs/ARCHITECTURE.md "Failure domains"). Run in a fresh
    interpreter whose environment has no Schwab credential.
    """
    code = (
        "import config\nfrom feed import schwab_client\n"
        "cfg = config.build_config()\n"
        "assert cfg.api_key is None and cfg.app_secret is None, cfg\n"
        "assert config.schwab_credentials(cfg.api_key, cfg.app_secret) is None\n"
        "state = schwab_client.build_client_from_token("
        f"{str(tmp_path / 'token.json')!r}, cfg.api_key, cfg.app_secret)\n"
        "assert state.ok is False and state.client is None "
        "and 'UNAVAILABLE' in state.message, state\n"
    )
    env = {k: v for k, v in os.environ.items() if k not in ("SCHWAB_API_KEY", "SCHWAB_APP_SECRET")}
    r = subprocess.run(
        [sys.executable, "-c", code], cwd=REPO, env=env, capture_output=True, text=True, timeout=300
    )
    assert r.returncode == 0, r.stdout + r.stderr


def test_server_import_does_not_build_client_or_run_login_flow() -> None:
    """`import server` in a fresh interpreter builds no client and runs no login flow.

    Neither leaves a client in memory: no schwab-py client and no authlib OAuth2 session (the
    login flow's) is among the objects the interpreter holds once the import is done.
    """
    code = (
        "import gc\n"
        "import server\n"
        "assert server.app is not None\n"
        "CLIENTS = {'Client', 'AsyncClient', 'OAuth2Client', 'AsyncOAuth2Client'}\n"
        "held = [type(o).__module__ + '.' + type(o).__name__ for o in gc.get_objects()\n"
        "        if type(o).__module__.split('.')[0] in ('schwab', 'authlib')\n"
        "        and type(o).__name__ in CLIENTS]\n"
        "assert held == [], held\n"
    )
    r = subprocess.run(
        [sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True, timeout=300
    )
    assert r.returncode == 0, r.stdout + r.stderr


_CONSOLE_WALK = (
    """
import json, sys
from pathlib import Path
import server
import time_et
from app.market_data.schwab.streaming.live_ui import Asked
from app.options.order_flow import streaming as ofs
from feed.chain_sweep import chain_messages
from fastapi.testclient import TestClient
from starlette.routing import Route
from state import level_store
fx =json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
with TestClient(server.app, base_url="http://127.0.0.1") as client:
    ofs.FEED.on_chain = server._on_chain
    for topic, msg in chain_messages("SPY", fx["chain"], fx["capture_ts_utc"], """
    """fx["spot"], fx["capture_ts_utc"], False):
        ofs._ingest_pushed(topic, msg)
    server.chain_pricing.submit(lambda: None).result(timeout=120)   # the chain is priced
    for route in server.app.routes:  # each HTTP route a GET reaches with no parameter
        if not isinstance(route, Route) or route.methods is None:  # a mount, a socket, an app
            continue
        if "GET" in route.methods and "{" not in route.path:
            client.get(route.path)
    asked = {"scope": "auto", "centre": None, "shift": 0, "cols": None, "expirationDate": None}
    asked.update(tf="1", limit=1500, minutes=60, venue="NYSE_BOOK")
    asked["contract"] = "SPY   261120C00875000"
    for panel in server.PAGE_PANELS.values():
        panel(Asked("SPY", time_et.now(), asked))
assert level_store.published_levels("SPY") is not None, """
    """"the daemon's chain was priced"
"""
)


def test_the_console_makes_no_schwab_call(tmp_path: Path) -> None:
    """The capture daemon is the only Schwab client (DATA_FLOW decision 1).

    The console started in a fresh interpreter with what a live client would use (a token file and
    credentials that are not placeholders), every one of its GET routes and page panels asked, and a
    chain the daemon fetched priced through it: nothing leaves for Schwab. Its only way out is
    HTTPS_PROXY, a local socket that records every connection. Before 2026-10-01 the console
    fetched every board ticker's chain itself (the 429s of that day came from it and the daemon
    asking at once).
    """
    proxy = socket.socket()
    proxy.bind(("127.0.0.1", 0))
    proxy.listen()
    reached: list = []
    done = threading.Event()

    def record():
        while not done.is_set():
            ready, _w, _x = select.select([proxy], [], [], 0.2)
            if ready:
                conn, _addr = proxy.accept()
                reached.append(conn.recv(200))
                conn.close()

    recorder = threading.Thread(target=record, daemon=True)
    recorder.start()
    (tmp_path / "schwab_token.json").write_text(
        json.dumps(
            {
                "creation_timestamp": int(time_et.now()),
                "token": {
                    "access_token": "a",
                    "refresh_token": "r",
                    "token_type": "Bearer",
                    "expires_in": 1800,
                    "expires_at": int(time_et.now() + 3600),
                },
            }
        )
    )
    env = {
        k: v for k, v in os.environ.items() if k not in ("ED_CI_OFFLINE", "NO_PROXY", "no_proxy")
    }
    env.update(
        {
            "ED_RUNTIME_ROOT": str(tmp_path),
            "HTTPS_PROXY": f"http://127.0.0.1:{proxy.getsockname()[1]}",
            "NO_PROXY": "127.0.0.1",  # the console's own link to the daemon
            "SCHWAB_API_KEY": "fake-key-not-ci-placeholder",
            "SCHWAB_APP_SECRET": "fake-secret-not-ci-placeholder",
        }
    )
    fx = Path(__file__).resolve().parent / "fixtures" / "real_spy_2026_11_20_chain_and_quotes.json"
    try:
        r = subprocess.run(
            [sys.executable, "-c", _CONSOLE_WALK, str(fx)],
            cwd=REPO,
            env=env,
            capture_output=True,
            text=True,
            timeout=600,
        )
    finally:
        done.set()
        recorder.join()
        proxy.close()
    assert r.returncode == 0, r.stdout + r.stderr
    assert reached == [], f"the console reached out: {reached}"


def test_adversarial_tests_can_import_server() -> None:
    assert hasattr(server, "app")
