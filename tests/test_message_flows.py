"""End-to-end message flows through process_message with a real database."""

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
