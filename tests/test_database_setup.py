"""Creating the database, on its own and inside a caller's transaction."""

import sqlite3

import pytest

import database_core


@pytest.fixture
def conn(tmp_path):
    database_core.set_db_path(str(tmp_path / "bbs.db"))
    yield database_core.get_db_connection()
    database_core.close_db_connection()
    database_core.set_db_path(None)


def tables(conn):
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def fail_migration(_conn):
    raise sqlite3.OperationalError("migration failed")


def test_setup_commits(conn):
    assert database_core.initialize_database()

    assert not conn.in_transaction
    assert "mesh_mail" in tables(conn)


def test_failed_setup_leaves_nothing_behind(conn, monkeypatch):
    monkeypatch.setattr(database_core, "_migrate_legacy_data", fail_migration)

    assert not database_core.initialize_database()

    assert not conn.in_transaction
    assert tables(conn) == set()


def test_setup_inside_a_transaction_leaves_it_open(conn):
    conn.execute("BEGIN")
    conn.execute("CREATE TABLE callers_table (id INTEGER)")

    assert database_core.initialize_database()

    assert conn.in_transaction
    conn.rollback()
    assert tables(conn) == set()


def test_failed_setup_inside_a_transaction_keeps_the_callers_work(conn, monkeypatch):
    monkeypatch.setattr(database_core, "_migrate_legacy_data", fail_migration)
    conn.execute("BEGIN")
    conn.execute("CREATE TABLE callers_table (id INTEGER)")

    assert not database_core.initialize_database()

    assert conn.in_transaction
    conn.commit()
    assert tables(conn) == {"callers_table"}
