from __future__ import annotations

import sqlite3

from storage.sqlite import SQLiteStorageProvider


def test_issued_column_is_added_to_existing_opencode_wakes_as_unknown(tmp_path):
    db = tmp_path / "relay.db"
    url = f"sqlite:///{db}"
    SQLiteStorageProvider(url, url).close()
    with sqlite3.connect(db) as connection:
        connection.execute("ALTER TABLE relay_opencode_wakes DROP COLUMN issued")
        connection.execute(
            "INSERT INTO relay_opencode_wakes (endpoint_id, scope_generation, native_location, owner_expires_at,"
            " generation, delivery_id, admitted, terminal, failures)"
            " VALUES ('relay-session-old', 0, 'C:/w', '2026-01-01 00:00:00', 3, 'relay-delivery-old', 0, 0, 0)")
    for _ in range(2):  # idempotent on reopen
        SQLiteStorageProvider(url, url).close()
    with sqlite3.connect(db) as connection:
        issued, = connection.execute("SELECT issued FROM relay_opencode_wakes WHERE endpoint_id='relay-session-old'").fetchone()
    assert issued is None  # an in-flight row from before the column is never assumed unissued
