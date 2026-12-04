"""Two connections migrating an old database at the same time both succeed.

The column check and the ALTER are separate statements, so both connections
could see a column missing; the second ALTER failed with "duplicate column
name" and killed the supervisor thread that was opening the database.
"""

from __future__ import annotations

import threading

from middle_manager.state import db, init_db


def test_two_threads_opening_an_old_database_both_migrate_it(mm_home, monkeypatch):
    conn = init_db()
    conn.execute("ALTER TABLE reviews DROP COLUMN delivered_at")
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()

    # Hold both threads after they have read the reviews columns, so each one
    # sees `delivered_at` missing before either adds it: the race, every time.
    seen_missing = threading.Barrier(2, timeout=10)
    real_column_names = db._column_names

    def column_names(conn, table):
        names = real_column_names(conn, table)
        if table == "reviews" and "delivered_at" not in names:
            seen_missing.wait()
        return names

    monkeypatch.setattr(db, "_column_names", column_names)
    errors: list[BaseException] = []

    def open_db():
        try:
            init_db().close()
        except BaseException as exc:  # noqa: BLE001 - the test reports it
            errors.append(exc)

    threads = [threading.Thread(target=open_db) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    assert "delivered_at" in real_column_names(init_db(), "reviews")


def test_a_migration_error_that_is_not_a_duplicate_column_still_raises(mm_home):
    import sqlite3

    import pytest

    conn = init_db()
    with pytest.raises(sqlite3.OperationalError):
        db._add_column(conn, "ALTER TABLE no_such_table ADD COLUMN x TEXT")
