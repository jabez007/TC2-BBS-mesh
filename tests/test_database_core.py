import sqlite3
import threading
import unittest
from unittest.mock import patch

import pytest

import database_core


def get_table_names(conn):
    return {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }


class InitializeDatabaseSavepointTests(unittest.TestCase):
    def test_initialize_database_rolls_back_nested_changes_and_releases_savepoint(self):
        conn = sqlite3.connect(":memory:")
        statements = []
        conn.set_trace_callback(statements.append)

        try:
            conn.execute("BEGIN")
            conn.execute("CREATE TABLE outer_table (id INTEGER)")

            with patch.object(database_core, "get_db_connection", return_value=conn), patch.object(
                database_core,
                "_migrate_legacy_data",
                side_effect=sqlite3.Error("boom"),
            ):
                self.assertFalse(database_core.initialize_database())

            self.assertTrue(
                any(statement.startswith("SAVEPOINT ") for statement in statements),
                statements,
            )
            self.assertTrue(
                any(statement.startswith("ROLLBACK TO SAVEPOINT ") for statement in statements),
                statements,
            )
            self.assertTrue(
                any(statement.startswith("RELEASE SAVEPOINT ") for statement in statements),
                statements,
            )
            self.assertEqual(get_table_names(conn), {"outer_table"})
            self.assertTrue(conn.in_transaction)

            conn.execute("CREATE TABLE outer_after_failure (id INTEGER)")
            conn.commit()

            self.assertEqual(
                get_table_names(conn),
                {"outer_after_failure", "outer_table"},
            )
        finally:
            conn.close()


@pytest.fixture
def database_path(tmp_path):
    path = tmp_path / "bbs.db"
    database_core.set_db_path(str(path))
    yield path
    database_core.set_db_path(None)


def test_connection_is_reused_within_a_thread_and_not_shared_between_threads(database_path):
    from_other_thread = []

    def connect():
        from_other_thread.append(database_core.get_db_connection())
        database_core.close_db_connection()

    thread = threading.Thread(target=connect)
    thread.start()
    thread.join()

    conn = database_core.get_db_connection()
    assert database_core.get_db_connection() is conn
    assert from_other_thread[0] is not conn


def test_changing_the_path_switches_to_the_new_database(database_path, tmp_path):
    database_core.get_db_connection().execute("CREATE TABLE in_the_first (id INTEGER)")

    database_core.set_db_path(str(tmp_path / "other.db"))

    assert get_table_names(database_core.get_db_connection()) == set()


def test_unusable_database_gives_no_connection_until_it_is_fixed(database_path):
    database_path.write_text("this is not a SQLite database, " * 40)
    assert database_core.get_db_connection() is None

    database_path.unlink()
    assert database_core.get_db_connection() is not None


if __name__ == "__main__":
    unittest.main()
