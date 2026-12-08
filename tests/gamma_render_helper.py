"""Test helper: the gamma heatmap from Schwab's chain to the drawn cell.

A chain capture published
by the levels producer (server._publish_levels, as at startup and on a closed market), served by
the heatmap's answer at the capture's time (push.surface.gamma_surface_payload) and drawn by the
page's own render (static/js/ed-gamma.js, through tests/ed_gamma_cells_node.mjs).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

import server
from calibration.complete_chain_capture import StoredCapture
from push import surface as push_surface
from push.surface import SurfacePanel
from state import level_store


def drawn(
    tk: str, contracts: list, spot: float, now: datetime, tmp_path: Path
) -> tuple[SurfacePanel, dict]:
    """Publish, serve and draw `contracts` captured at `now` with Schwab's underlying `spot`.

    `spot` is Schwab's underlying price; served for every strike and column and drawn:
    (surface, {(strike, expiry): text}).
    """
    node = shutil.which("node")
    assert node, "Node.js is required on PATH (the same prerequisite as Playwright E2E)"
    with level_store._lock:
        level_store._levels.pop(tk, None)
    try:
        server._publish_levels(
            tk,
            captures=[
                StoredCapture(
                    capture_contracts=contracts,
                    chain_began_ts=now.timestamp(),
                    chain_spot=spot,
                    chain_spot_ts=None,
                    et_date=now.date().isoformat(),
                    completeness_basis=server.CAPTURE_BASIS,
                )
            ],
            now=now,
        )
        surface = push_surface.gamma_surface_payload(
            tk, "all", None, 0, None, None, now, requested=False
        )
    finally:
        with level_store._lock:
            level_store._levels.pop(tk, None)
    assert "cells" in surface, surface
    path = tmp_path / "surface.json"
    path.write_text(json.dumps(surface), encoding="utf-8")
    r = subprocess.run(
        [node, str(Path(__file__).parent / "ed_gamma_cells_node.mjs"), str(path)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    return surface, {
        (c["strike"], c["expiry"]): c["text"] for c in map(json.loads, r.stdout.splitlines())
    }
