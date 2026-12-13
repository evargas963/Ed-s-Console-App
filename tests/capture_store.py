"""One expiry stored for a test, on the Recorder's own connection, in one transaction."""

from __future__ import annotations

from contextlib import closing

from stream_spine import CaptureWriter, persist_complete_chain_capture, writer_connection


def store_capture(db, **row) -> bool:
    writer = CaptureWriter(db)  # the database as the Recorder makes it at its start
    with closing(writer_connection(writer.db_path)) as conn, conn:  # commits, or rolls back
        return persist_complete_chain_capture(conn, **row)


def store_captures(db, ticker, captures) -> None:
    """Store each expiry of a real set's `captures` for `ticker`, as the Recorder wrote them."""
    for capture in captures:
        for row in capture["rows"]:
            store_capture(
                db,
                ticker=ticker,
                expiry=row["expiry"],
                contracts=row["contracts"],
                spot=row["spot"],
                completeness_basis=capture["completeness_basis"],
                ts_utc=capture["ts_utc"],
                chain_spot=capture["chain_spot"],
                chain_spot_ts=capture["chain_spot_ts"],
            )
