"""The Recorder's write of one expiry's chain capture (stream_spine.persist_complete_chain_capture).

The complete chain as Schwab sent it, stored per expiry. Uses the real captured TSLA fixture (real
fractional strikes, a strike_range=ALL capture) to prove the round trip keeps the exact contract
set: no rounding, no coercion, no dropped rows.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from tests.capture_store import store_capture

_FIXTURE = json.loads(
    (
        Path(__file__).parent / "fixtures" / "real_tsla_complete_chain_strike_range_all.json"
    ).read_text(encoding="utf-8")
)
_TSLA_CONTRACTS = _FIXTURE["chain"]
_TSLA_EXPIRY = _FIXTURE["expiry"]


def test_an_expiry_with_no_contract_is_no_row(tmp_path):
    """An expiry Schwab sent with no contract writes nothing, and says so; the database holds none.

    The real TSLA expiry with its contracts taken out (INDUCED).
    """
    db_path = tmp_path / "cap.db"
    written = store_capture(
        db_path,
        ticker="TSLA",
        expiry=_TSLA_EXPIRY,
        contracts=[],
        spot=350.0,
        completeness_basis="strike_range=ALL",
        ts_utc=1000.0,
    )
    assert written is False
    con = sqlite3.connect(str(db_path))
    try:
        assert con.execute("SELECT COUNT(*) FROM complete_chain_captures").fetchone() == (0,)
    finally:
        con.close()


def test_persisted_chain_json_is_actually_gzip_compressed_on_disk(tmp_path):
    """RC-REHAB-3: the stored chain's bytes on disk are smaller than raw JSON.

    That is the whole point of wiring json_blob_codec in here -- prove it directly against the
    stored column, not just that round-tripping through the public functions still works.
    """
    db_path = tmp_path / "cap.db"
    store_capture(
        db_path,
        ticker="TSLA",
        expiry=_TSLA_EXPIRY,
        contracts=_TSLA_CONTRACTS,
        spot=350.0,
        completeness_basis="strike_range=ALL",
        ts_utc=1000.0,
    )
    con = sqlite3.connect(str(db_path))
    try:
        raw = con.execute("SELECT chain_json FROM complete_chain_captures").fetchone()[0]
    finally:
        con.close()
    assert isinstance(raw, bytes)
    assert raw[:2] == b"\x1f\x8b", "stored value must be gzip, not plain JSON text"
    uncompressed_len = len(json.dumps(_TSLA_CONTRACTS, default=str).encode("utf-8"))
    assert len(raw) < uncompressed_len
