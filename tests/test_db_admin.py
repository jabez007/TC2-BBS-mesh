"""The database administrator's menu, driven through its prompts."""

import re
from pathlib import Path

import pytest

import database_core
import db_admin


@pytest.fixture
def admin(monkeypatch, tmp_path, capsys):
    """Runs db_admin with the given answers and returns what it printed."""
    database_core.set_db_path(str(tmp_path / "bbs.db"))
    assert database_core.initialize_database()
    conn = database_core.get_db_connection()
    with conn:
        conn.execute(
            "INSERT INTO mesh_bulletins (board, sender_short_name, date, subject, content, unique_id) "
            "VALUES ('General', 'SNDR', 'today', 'bulletin subject', 'text', 'u1')"
        )
        conn.execute(
            "INSERT INTO mesh_mail (sender, sender_short_name, recipient, date, subject, content, unique_id) "
            "VALUES ('!00001234', 'SNDR', '!0000abcd', 'today', 'mail subject', 'text', 'u2')"
        )
        conn.execute("INSERT INTO mesh_channels (name, url) VALUES ('channel name', 'http://example.com')")
        conn.execute("INSERT INTO ham_messages (sender, receiver, message) VALUES ('K1ABC', 'W2XYZ', 'ham text')")
    monkeypatch.setattr(db_admin, "clear_screen", lambda: None)

    def run(*answers):
        remaining = iter(answers)
        monkeypatch.setattr("builtins.input", lambda _prompt: next(remaining))
        db_admin.main([])
        assert list(remaining) == []
        return capsys.readouterr().out

    yield run
    database_core.close_db_connection()
    database_core.set_db_path(None)


RECORDS = [
    ("1", "5", "Subject: bulletin subject", "No mesh bulletins found."),
    ("2", "6", "Subject: mail subject", "No mesh mail found."),
    ("3", "7", "Name: channel name", "No mesh channels found."),
    ("4", "8", "Msg: ham text", "No ham messages found."),
]


@pytest.mark.parametrize(("list_choice", "_delete", "record", "_none"), RECORDS)
def test_each_list_choice_shows_its_own_records(admin, list_choice, _delete, record, _none):
    output = admin(list_choice, "9")

    assert [r for _, _, r, _ in RECORDS if r in output] == [record]


@pytest.mark.parametrize(("list_choice", "delete", "_record", "none"), RECORDS)
def test_each_delete_choice_removes_only_its_own_records(admin, list_choice, delete, _record, none):
    admin(delete, "1", "9")

    output = admin("1", "2", "3", "4", "9")
    assert [n for _, _, _, n in RECORDS if n in output] == [none]


@pytest.mark.parametrize("ids", ["1,1", "1,01"])
def test_repeated_id_is_not_reported_as_missing(admin, ids):
    output = admin("7", ids, "9")

    assert "Successfully deleted 1 mesh channel(s)." in output
    assert "not found" not in output


def test_unknown_ids_are_reported_once_each(admin):
    output = admin("7", "1,8,9,9", "9")

    assert "Successfully deleted 1 mesh channel(s)." in output
    assert "2 ID(s) were not found" in output


def test_menu_lists_every_choice(admin):
    assert (
        "Menu:\n"
        "1. List Mesh Bulletins\n"
        "2. List Mesh Mail\n"
        "3. List Mesh Channels\n"
        "4. List Ham Messages\n"
        "5. Delete Mesh Bulletins\n"
        "6. Delete Mesh Mail\n"
        "7. Delete Mesh Channels\n"
        "8. Delete Ham Messages\n"
        "9. Exit\n"
    ) in admin("9")


def test_unknown_choice_asks_again(admin):
    output = admin("0", "", "9")

    assert output.count("Invalid choice. Please try again.") == 2


def write_config(path, db_path):
    path.write_text(f"[database]\ndb_path = {db_path}\n", encoding="utf-8")


def opened_database(monkeypatch, capsys, *args):
    """Starts db_admin, exits from its menu, and returns the database path it showed."""
    monkeypatch.setattr(db_admin, "clear_screen", lambda: None)
    monkeypatch.setattr("builtins.input", lambda _prompt: db_admin.EXIT_CHOICE)
    try:
        db_admin.main(list(args))
    finally:
        database_core.set_db_path(None)
    return re.search("^Database: (.*)$", capsys.readouterr().out, re.MULTILINE)[1]


def test_config_option_opens_the_database_that_file_names(monkeypatch, tmp_path, capsys):
    write_config(tmp_path / "site.ini", tmp_path / "site.db")

    assert opened_database(monkeypatch, capsys, "--config", str(tmp_path / "site.ini")) == str(tmp_path / "site.db")
    assert (tmp_path / "site.db").exists()


def test_config_in_the_working_directory_is_used_like_in_the_server(monkeypatch, tmp_path, capsys):
    write_config(tmp_path / "config.ini", tmp_path / "local.db")
    monkeypatch.chdir(tmp_path)

    assert opened_database(monkeypatch, capsys) == str(tmp_path / "local.db")


def test_menu_keeps_showing_the_open_database_when_the_config_changes(monkeypatch, capsys):
    monkeypatch.setattr(db_admin, "clear_screen", lambda: None)
    project = Path(database_core.__file__).parent

    def answers():
        write_config(project / "config.ini", project / "other.db")
        yield "1"
        yield db_admin.EXIT_CHOICE

    remaining = answers()
    monkeypatch.setattr("builtins.input", lambda _prompt: next(remaining))
    db_admin.main([])

    shown = re.findall("^Database: (.*)$", capsys.readouterr().out, re.MULTILINE)
    assert shown == [str(project / "bbs.db")] * 2


def test_missing_config_file_opens_no_database(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(db_admin, "initialize_database", lambda: pytest.fail("opened a database"))

    with pytest.raises(SystemExit) as stopped:
        db_admin.main(["--config", str(tmp_path / "typo.ini")])

    assert stopped.value.code != 0
    assert "typo.ini" in capsys.readouterr().err


def test_admin_exits_with_an_error_when_the_database_cannot_open(monkeypatch):
    monkeypatch.setattr(db_admin, "initialize_database", lambda: False)

    with pytest.raises(SystemExit) as stopped:
        db_admin.main([])

    assert stopped.value.code == 1
