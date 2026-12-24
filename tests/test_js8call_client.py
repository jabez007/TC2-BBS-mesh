"""The JS8Call client, talking to a real socket in place of JS8Call."""

import json
import socket
import threading

import pytest
from conftest import BROADCAST

import database_core


@pytest.fixture
def reading(bbs, monkeypatch):
    """A semaphore released each time the client goes to read more data."""
    import js8call_integration

    semaphore = threading.Semaphore(0)

    class ReportingSocket(socket.socket):
        def recv(self, size):
            semaphore.release()
            return super().recv(size)

    monkeypatch.setattr(js8call_integration, "socket", ReportingSocket)
    return semaphore


@pytest.fixture
def js8call(bbs, reading):
    """Sends chunks to a connected client, hangs up, and returns the client."""
    import js8call_integration

    listener = socket.create_server(("127.0.0.1", 0))
    listener.settimeout(5)
    received = []

    def run(*chunks):
        client = js8call_integration.JS8CallClient(bbs.driver)
        client.server = listener.getsockname()
        client.js8groups = ["@GROUP"]
        client.js8urgent = ["@URGENT"]

        def serve():
            conn, _ = listener.accept()
            with conn:
                conn.settimeout(5)
                received.append(conn.recv(65500))
                for chunk in chunks:
                    # Only once the client has dealt with the last chunk, so it
                    # never receives two together.
                    if not reading.acquire(timeout=5):
                        return
                    conn.sendall(chunk)

        server = threading.Thread(target=serve)
        server.start()
        client.connect()
        server.join(timeout=5)
        assert not server.is_alive()
        client.received = received
        return client

    yield run
    listener.close()


def directed(text):
    return json.dumps({"type": "RX.DIRECTED", "value": text}).encode() + b"\n"


def stored(table):
    who = "receiver" if table == "ham_messages" else "groupname"
    return database_core.get_db_connection().execute(f"SELECT sender, {who}, message FROM {table}").fetchall()


def test_client_asks_for_the_station_status_when_it_connects(js8call):
    client = js8call()

    assert json.loads(client.received[0])["type"] == "STATION.GET_STATUS"


def test_messages_are_stored_by_who_they_are_for(js8call, bbs):
    js8call(directed("K1ABC W2XYZ hello there") + directed("K1ABC @GROUP net tonight") + directed("K1ABC @URGENT help"))

    assert stored("ham_messages") == [("K1ABC", "W2XYZ", "hello there")]
    assert stored("ham_groups") == [("K1ABC", "@GROUP", "net tonight")]
    assert stored("ham_urgent") == [("K1ABC", "@URGENT", "help")]
    [(destination, notice)] = bbs.interface.sent
    assert destination == BROADCAST
    assert "URGENT JS8Call Message Received" in notice


def test_message_split_inside_a_character_is_read_whole(js8call):
    line = json.dumps({"type": "RX.DIRECTED", "value": "K1ABC W2XYZ café"}, ensure_ascii=False).encode() + b"\n"
    middle = line.index("é".encode()) + 1

    js8call(line[:middle], line[middle:])

    assert stored("ham_messages") == [("K1ABC", "W2XYZ", "café")]


@pytest.mark.parametrize("junk", [b"not json\n", b"\n", b"null\n", b"\xff\xfe\n"], ids=["not-json", "blank", "null", "not-utf-8"])
def test_junk_does_not_stop_later_messages(js8call, junk):
    js8call(junk, directed("K1ABC W2XYZ still here"))

    assert stored("ham_messages") == [("K1ABC", "W2XYZ", "still here")]


def test_line_that_never_ends_is_dropped(js8call, monkeypatch):
    import js8call_integration

    monkeypatch.setattr(js8call_integration, "MAX_RECV_BUFFER", 100)

    js8call(b"x" * 90, directed("K1ABC W2XYZ short"))

    assert stored("ham_messages") == [("K1ABC", "W2XYZ", "short")]


def test_client_is_disconnected_after_js8call_hangs_up(js8call):
    client = js8call()

    assert client.connected is False
    assert client.sock is None


def test_client_is_disconnected_when_js8call_is_not_running(bbs):
    import js8call_integration

    with socket.create_server(("127.0.0.1", 0)) as listener:
        address = listener.getsockname()
    client = js8call_integration.JS8CallClient(bbs.driver)
    client.server = address

    client.connect()

    assert client.connected is False
    assert client.sock is None


def test_close_ends_a_waiting_connection(bbs, reading):
    import js8call_integration

    client = js8call_integration.JS8CallClient(bbs.driver)
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(5)
        client.server = listener.getsockname()
        reader = threading.Thread(target=client.connect, daemon=True)
        reader.start()
        conn, _ = listener.accept()
        with conn:
            assert reading.acquire(timeout=5), "the client never started reading"
            client.close()
            reader.join(timeout=5)
            # Checked before JS8Call's end closes, which would end it too.
            assert not reader.is_alive()

    assert client.connected is False
