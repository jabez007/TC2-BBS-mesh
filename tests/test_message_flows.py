"""End-to-end message flows through process_message with a real database."""

import pytest
from conftest import BROADCAST, RECIPIENT_ID, RECIPIENT_NUM, SENDER_NUM


def test_mail_sent_by_short_name_reaches_the_recipient(bbs):
    bbs(SENDER_NUM, "SM,,RCPT,,hello,,body text")

    replies = bbs(RECIPIENT_NUM, "CM")

    assert replies[0][0] == "!0000abcd"
    assert "From: SNDR, Subject: hello" in replies[0][1]


def test_mail_confirmation_names_the_recipient(bbs):
    replies = bbs(SENDER_NUM, "SM,,RCPT,,hello,,body text")

    assert ("!00001234", "Mail has been sent to Recipient Node.") in replies


def test_urgent_bulletin_alert_is_broadcast(bbs):
    sends = bbs(SENDER_NUM, "PB,,Urgent,,Road closed,,Bridge is out")

    assert any(
        dest == BROADCAST and text.startswith("💥NEW URGENT BULLETIN💥")
        for dest, text in sends
    )


def test_node_missing_from_node_db_still_gets_a_reply(bbs):
    # Meshtastic adds a node to interface.nodes only after its NODEINFO
    # arrives, so a brand-new user can message the BBS before that.
    unknown_num = 0x9999

    replies = bbs(unknown_num, "hi")

    assert replies
    assert all(dest == unknown_num for dest, _text in replies)


def test_menu_letter_typed_as_mail_subject_is_used_as_the_subject(bbs):
    for step in ("b", "m", "s", "RCPT"):
        bbs(SENDER_NUM, step)

    # "b" is also a main-menu key, but here the user is answering the subject prompt.
    replies = bbs(SENDER_NUM, "b")

    assert replies
    assert replies[0][1].startswith("Send your message.")


# A node is unknown until its NODEINFO arrives. Its ID is still certain, because
# Meshtastic derives it from the node number.
UNKNOWN_NUM = 0x9999
UNKNOWN_ID = "!00009999"


def test_mail_from_a_node_the_radio_does_not_know_is_delivered(bbs):
    bbs(UNKNOWN_NUM, "SM,,RCPT,,hello,,quick one")
    for step in ("b", "m", "s", "RCPT", "hi", "menu one"):
        bbs(UNKNOWN_NUM, step)
    bbs(UNKNOWN_NUM, "END")

    assert [row[1:3] for row in bbs.mesh.get_mail(RECIPIENT_ID)] == [("9999", "hello"), ("9999", "hi")]


def test_node_the_radio_does_not_know_reads_the_reply_to_its_mail(bbs):
    bbs(UNKNOWN_NUM, "SM,,RCPT,,hello,,quick one")
    for step in ("CM", "1", "r", "answer"):
        bbs(RECIPIENT_NUM, step)
    bbs(RECIPIENT_NUM, "END")

    [(_, listing)] = bbs(UNKNOWN_NUM, "CM")
    assert "From: RCPT, Subject: Re: hello" in listing
    [(_, mail), _prompt] = bbs(UNKNOWN_NUM, "1")
    assert mail.endswith("answer\n")


def test_bulletin_from_a_node_the_radio_does_not_know_is_posted(bbs):
    bbs(UNKNOWN_NUM, "PB,,General,,quick,,text")
    for step in ("b", "b", "g", "p", "menu", "text"):
        bbs(UNKNOWN_NUM, step)
    bbs(UNKNOWN_NUM, "END")

    assert [row[1:3] for row in bbs.mesh.get_bulletins("General")] == [("quick", "9999"), ("menu", "9999")]


# The Meshtastic web client couldn't send a single character, so "rx" means "r"
# in a menu. Typed text has to stay as it is.


def add_node(bbs, monkeypatch, num, short_name):
    node_id = f"!{num:08x}"
    node = {"num": num, "user": {"id": node_id, "shortName": short_name, "longName": f"Node {short_name}"}}
    monkeypatch.setitem(bbs.interface.nodes, node_id, node)
    return node_id


def test_mail_keeps_text_that_ends_in_x(bbs):
    for step in ("b", "m", "s", "RCPT", "ox", "ax", "end"):
        bbs(SENDER_NUM, step)

    [mail] = bbs.mesh.get_mail(RECIPIENT_ID)
    assert mail[2] == "ox"
    assert bbs.mesh.get_mail_content(mail[0], RECIPIENT_ID)[3] == "ax\n"


def test_channel_keeps_a_name_and_url_that_end_in_x(bbs):
    for step in ("b", "c", "p", "ox", "ax"):
        bbs(SENDER_NUM, step)

    assert bbs.mesh.get_channels() == [("ox", "ax")]


def test_mail_reaches_a_two_letter_name_that_ends_in_x(bbs, monkeypatch):
    add_node(bbs, monkeypatch, 0xA1, "A")
    ax_id = add_node(bbs, monkeypatch, 0xA2, "AX")

    for step in ("b", "m", "s", "ax", "hello", "text", "end"):
        bbs(SENDER_NUM, step)

    assert [mail[2] for mail in bbs.mesh.get_mail(ax_id)] == ["hello"]


@pytest.mark.parametrize("name, typed", [("A", "ax"), ("\u0130", "\u0130x"), ("\u0130", "\u0130X")])
def test_web_client_reaches_a_one_letter_name(bbs, monkeypatch, name, typed):
    # The Turkish letter İ becomes two characters in lower case.
    node_id = add_node(bbs, monkeypatch, 0xA1, name)

    for step in ("b", "m", "s", typed, "hello", "text", "end"):
        bbs(SENDER_NUM, step)

    assert [mail[2] for mail in bbs.mesh.get_mail(node_id)] == ["hello"]


@pytest.mark.parametrize("x", ["x", "X"])
def test_web_client_can_use_every_mail_and_channel_menu(bbs, monkeypatch, x):
    add_node(bbs, monkeypatch, 0xA1, "DUP")
    second_id = add_node(bbs, monkeypatch, 0xA2, "DUP")
    bbs(SENDER_NUM, "CHP,,Hiking,,http://example.com")

    # Choose the second node called DUP, then read and delete the mail there.
    for step in (f"b{x}", f"m{x}", f"s{x}", "dup", f"1{x}", "hello", "text", "end"):
        bbs(SENDER_NUM, step)
    assert len(bbs.mesh.get_mail(second_id)) == 1
    for step in (f"b{x}", f"m{x}", f"r{x}", f"1{x}", f"d{x}"):
        bbs(0xA2, step)
    assert bbs.mesh.get_mail(second_id) == []

    for step in (f"b{x}", f"c{x}", f"v{x}"):
        bbs(SENDER_NUM, step)
    assert "Channel Name: Hiking" in bbs(SENDER_NUM, f"0{x}")[0][1]
