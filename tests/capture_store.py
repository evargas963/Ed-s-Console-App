"""One expiry stored for a test, on the Recorder's own connection, in one transaction."""

from __future__ import annotations

from contextlib import closing

from stream_spine import CaptureWriter, Persisted, persist_complete_chain_capture, writer_connection


def store_capture(db, **row) -> Persisted:
    writer = CaptureWriter(db)  # the database as the Recorder makes it at its start
    with closing(writer_connection(writer.db_path)) as conn, conn:  # commits, or rolls back
        return persist_complete_chain_capture(conn, **row)
