import signal
import sys
import threading
import time
import unittest

import pytest
from meshtastic.mesh_interface import MeshInterface
from meshtastic.protobuf import mesh_pb2

from radio_drivers import DriverClosedError, MeshtasticDriver


class FakeMyInfo:
    my_node_id = "!local"
    my_node_num = 123


class BlockingInterface:
    def __init__(self):
        self.myInfo = FakeMyInfo()
        self.nodes = {
            "!local": {"num": 123, "user": {"shortName": "Local"}},
            "!peer": {"num": 456, "user": {"shortName": "Peer"}},
        }
        self.started_send = threading.Event()
        self.allow_send_to_finish = threading.Event()
        self.closed = threading.Event()
        self.close_calls = 0
        self.queueStatus = None
        self.queue = {}

    def sendText(self, text, destinationId, wantAck, wantResponse):
        self.started_send.set()
        self.allow_send_to_finish.wait(timeout=2)
        return {"text": text, "destinationId": destinationId}

    def close(self):
        self.close_calls += 1
        self.closed.set()
        return True


class MeshtasticDriverLifecycleTests(unittest.TestCase):
    def test_close_waits_for_active_call_and_fences_new_calls(self):
        interface = BlockingInterface()
        driver = MeshtasticDriver(interface)
        send_finished = threading.Event()

        def do_send():
            try:
                driver.send_text("hello", "!peer")
            finally:
                send_finished.set()

        send_thread = threading.Thread(target=do_send)
        send_thread.start()
        self.assertTrue(interface.started_send.wait(timeout=1), "send never started")

        close_thread = threading.Thread(target=driver.close)
        close_thread.start()

        deadline = time.time() + 1
        while time.time() < deadline:
            if self._driver_is_closing(driver):
                break
            time.sleep(0.01)
        self.assertTrue(self._driver_is_closing(driver), "driver never entered closing state")
        self.assertFalse(interface.closed.is_set(), "driver closed before in-flight call finished")

        with self.assertRaises(DriverClosedError):
            driver.get_nodes()

        interface.allow_send_to_finish.set()
        send_thread.join(timeout=1)
        close_thread.join(timeout=1)

        self.assertTrue(send_finished.is_set(), "send thread did not finish")
        self.assertTrue(interface.closed.is_set(), "interface.close() was not called")
        self.assertEqual(interface.close_calls, 1)

        with self.assertRaises(DriverClosedError):
            driver.send_text("after close", "!peer")

    @staticmethod
    def _driver_is_closing(driver):
        with driver._lifecycle:
            return driver._closing


@pytest.fixture
def stopped_radio():
    """A radio that stopped taking messages, with a full transmit queue.

    This is meshtastic's own interface, because its queue is what waits without
    a limit.
    """
    interface = MeshInterface()
    interface.myInfo = mesh_pb2.MyNodeInfo(my_node_num=123)
    interface.nodesByNum = {}
    interface.isConnected.set()
    interface._sendToRadioImpl = lambda _to_radio: None
    interface.queueStatus = mesh_pb2.QueueStatus(free=0, maxlen=16)
    return interface


def test_keepalive_returns_when_a_reply_takes_the_last_free_slot(stopped_radio):
    stopped_radio.queueStatus.free = 1
    send_data = stopped_radio.sendData
    sending = threading.Event()

    def send_data_after_a_reply(*args, **kwargs):
        # A worker's reply gets in just before the keepalive is queued.
        stopped_radio.queueStatus.free = 0
        sending.set()
        return send_data(*args, **kwargs)

    stopped_radio.sendData = send_data_after_a_reply
    driver = MeshtasticDriver(stopped_radio)

    keepalive = threading.Thread(target=driver.send_keepalive, daemon=True)
    keepalive.start()
    assert sending.wait(timeout=2)
    keepalive.join(timeout=2)
    returned = not keepalive.is_alive()
    driver.close()

    assert returned, "send_keepalive() waited for the radio"


def test_close_releases_a_sender_waiting_for_the_radio(stopped_radio):
    driver = MeshtasticDriver(stopped_radio)
    sender = threading.Thread(target=driver.send_text, args=("hello", 456), daemon=True)
    sender.start()
    deadline = time.monotonic() + 2
    while not stopped_radio.queue and time.monotonic() < deadline:
        time.sleep(0.01)
    assert stopped_radio.queue, "the message never reached the library's queue"

    closer = threading.Thread(target=driver.close, daemon=True)
    closer.start()
    closer.join(timeout=5)
    assert not closer.is_alive(), "close() is still waiting"
    sender.join(timeout=5)
    assert not sender.is_alive(), "the sender is still waiting"


needs_pthread_kill = pytest.mark.skipif(
    not hasattr(signal, "pthread_kill"), reason="Windows has no signal.pthread_kill"
)


def send_stop_signal_soon():
    # _thread.interrupt_main() wouldn't wake a main thread that is waiting.
    main_thread = threading.main_thread().ident
    threading.Timer(0.2, signal.pthread_kill, (main_thread, signal.SIGINT)).start()


@needs_pthread_kill
def test_radio_closes_after_an_interrupted_close():
    # A stop signal can interrupt the close that ends a session. shutdown() then
    # closes the driver again.
    interface = BlockingInterface()
    driver = MeshtasticDriver(interface)
    sender = threading.Thread(target=driver.send_text, args=("hello", "!peer"), daemon=True)
    sender.start()
    assert interface.started_send.wait(timeout=1)
    send_stop_signal_soon()
    with pytest.raises(KeyboardInterrupt):
        driver.close()

    with pytest.raises(DriverClosedError):
        driver.get_nodes()
    closer = threading.Thread(target=driver.close, daemon=True)
    closer.start()
    interface.allow_send_to_finish.set()
    closer.join(timeout=5)

    assert not closer.is_alive(), "the second close() is still waiting"
    assert interface.close_calls == 1


def interrupt_close(driver, line_number):
    """
    Calls close() and interrupts it at the given line, counting the lines this
    thread runs in radio_drivers.py. Returns False if close() finished first.
    """
    lines_left = line_number

    def trace(frame, event, _arg):
        nonlocal lines_left
        if frame.f_globals.get("__name__") != "radio_drivers":
            return None
        if event == "line":
            lines_left -= 1
            if lines_left == 0:
                raise KeyboardInterrupt
        return trace

    previous_trace = sys.gettrace()
    sys.settrace(trace)
    try:
        driver.close()
    except KeyboardInterrupt:
        return True
    finally:
        sys.settrace(previous_trace)
    return False


def test_radio_closes_once_wherever_a_stop_signal_lands():
    line_number = 1
    while True:
        interface = BlockingInterface()
        driver = MeshtasticDriver(interface)
        interrupted = interrupt_close(driver, line_number)
        closer = threading.Thread(target=driver.close, daemon=True)
        closer.start()
        closer.join(timeout=2)

        assert not closer.is_alive(), f"interrupted at line {line_number}: the next close() is stuck"
        assert interface.close_calls == 1, f"interrupted at line {line_number}"
        with pytest.raises(DriverClosedError):
            driver.get_nodes()
        if not interrupted:
            break
        line_number += 1
    assert line_number > 1, "close() was never interrupted"


@needs_pthread_kill
def test_bbs_can_stop_while_the_radio_library_hangs(monkeypatch):
    monkeypatch.setattr(MeshtasticDriver, "REPEAT_CLOSE_TIMEOUT", 0.2)
    interface = BlockingInterface()
    library_returns = threading.Event()
    closing = threading.Event()

    def hang():
        closing.set()
        library_returns.wait(timeout=10)

    interface.close = hang
    driver = MeshtasticDriver(interface)
    send_stop_signal_soon()
    with pytest.raises(KeyboardInterrupt):
        driver.close()
    assert closing.is_set()

    closer = threading.Thread(target=driver.close, daemon=True)
    closer.start()
    closer.join(timeout=2)
    stuck = closer.is_alive()
    library_returns.set()

    assert not stuck, "the second close() waited for the library"


if __name__ == "__main__":
    unittest.main()
