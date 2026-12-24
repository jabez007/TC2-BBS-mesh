"""The BBS says so when it can't save or delete something."""

import pytest
from conftest import RECIPIENT_ID, RECIPIENT_NUM, SENDER_ID, SENDER_NUM

import database_core


def break_storage(bbs, monkeypatch, how):
    """Breaks the database, and returns a function that repairs it."""
    if how == "cannot-open":
        monkeypatch.setattr(bbs.mesh, "get_db_connection", lambda: None)
        return monkeypatch.undo
    conn = database_core.get_db_connection()
    conn.executescript("DROP TABLE mesh_mail; DROP TABLE mesh_bulletins; DROP TABLE mesh_channels")
    return database_core.initialize_database


@pytest.fixture(params=["cannot-open", "write-fails"])
def broken(request, bbs):
    # A MonkeyPatch of its own, so the repair undoes nothing else.
    with pytest.MonkeyPatch.context() as patch:
        yield lambda: break_storage(bbs, patch, request.param)


@pytest.mark.parametrize(
    ("command", "reply"),
    [
        ("SM,,RCPT,,hello,,text", "Your mail couldn't be saved. Please try again later."),
        ("PB,,General,,hello,,text", "Your bulletin couldn't be saved. Please try again later."),
        ("CHP,,Hiking,,http://example.com", "Your channel couldn't be saved. Please try again later."),
    ],
)
def test_quick_command_reports_a_failed_save(bbs, broken, command, reply):
    broken()

    # One message to the sender, and no notice to a recipient.
    assert bbs(SENDER_NUM, command) == [(SENDER_ID, reply)]


def test_mail_draft_survives_a_failed_save(bbs, broken):
    for step in ("b", "m", "s", "RCPT", "hello", "text"):
        bbs(SENDER_NUM, step)
    repair = broken()
    assert bbs(SENDER_NUM, "END") == [(SENDER_ID, "Your mail couldn't be saved. Send END to try again.")]

    repair()
    bbs(SENDER_NUM, "END")

    assert [row[1:3] for row in bbs.mesh.get_mail(RECIPIENT_ID)] == [("SNDR", "hello")]


REPLY_STEPS = pytest.mark.parametrize(
    "steps", [("CM", "1"), ("b", "m", "r", "1")], ids=["check-mail", "mail-menu"]
)


@REPLY_STEPS
def test_reply_draft_survives_a_failed_save(bbs, monkeypatch, steps):
    bbs(SENDER_NUM, "SM,,RCPT,,hello,,text")
    for step in (*steps, "r", "answer"):
        bbs(RECIPIENT_NUM, step)
    with monkeypatch.context() as patch:
        patch.setattr(bbs.mesh, "get_db_connection", lambda: None)
        assert bbs(RECIPIENT_NUM, "END") == [
            (RECIPIENT_ID, "Your mail couldn't be saved. Send END to try again.")
        ]

    bbs(RECIPIENT_NUM, "END")

    assert [row[1:3] for row in bbs.mesh.get_mail(SENDER_ID)] == [("RCPT", "Re: hello")]


@REPLY_STEPS
def test_reply_can_be_started_again_after_a_failed_lookup(bbs, monkeypatch, steps):
    bbs(SENDER_NUM, "SM,,RCPT,,hello,,text")
    for step in steps:
        bbs(RECIPIENT_NUM, step)
    with monkeypatch.context() as patch:
        patch.setattr(bbs.mesh, "get_db_connection", lambda: None)
        assert bbs(RECIPIENT_NUM, "r") == [
            (RECIPIENT_ID, "The sender couldn't be looked up. Send R to try again, or K to keep the message.")
        ]

    for step in ("r", "answer", "END"):
        bbs(RECIPIENT_NUM, step)

    assert len(bbs.mesh.get_mail(SENDER_ID)) == 1


def test_bulletin_draft_survives_a_failed_save(bbs, broken):
    for step in ("b", "b", "g", "p", "hello", "text"):
        bbs(SENDER_NUM, step)
    repair = broken()
    assert bbs(SENDER_NUM, "END") == [(SENDER_ID, "Your bulletin couldn't be saved. Send END to try again.")]

    repair()
    bbs(SENDER_NUM, "END")

    assert [row[1:3] for row in bbs.mesh.get_bulletins("General")] == [("hello", "SNDR")]


def test_channel_menu_reports_a_failed_save(bbs, broken):
    for step in ("b", "c", "p", "Hiking"):
        bbs(SENDER_NUM, step)
    broken()

    sent = bbs(SENDER_NUM, "http://example.com")

    assert sent[0] == (SENDER_ID, "Your channel couldn't be saved. Please try again later.")


@pytest.mark.parametrize("steps", [("CM", "1"), ("b", "m", "r", "1")], ids=["check-mail", "mail-menu"])
def test_failed_deletion_is_reported(bbs, broken, steps):
    bbs(SENDER_NUM, "SM,,RCPT,,hello,,text")
    for step in steps:
        bbs(RECIPIENT_NUM, step)
    broken()

    assert bbs(RECIPIENT_NUM, "d") == [(RECIPIENT_ID, "The message couldn't be deleted.")]


def test_failed_save_does_not_lock_the_database(bbs):
    # add_mail needs a sender. The refused row must not leave a transaction open.
    assert bbs.mesh.add_mail(None, "SNDR", RECIPIENT_ID, "s", "c", [], bbs.driver) is None

    assert not database_core.get_db_connection().in_transaction
