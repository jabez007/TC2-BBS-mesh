import threading
import time
import unittest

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
            driver.send_keepalive()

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


def test_close_releases_a_sender_waiting_for_the_radio():
    # meshtastic's own interface, because its queue is what waits without a limit.
    stopped_radio = MeshInterface()
    stopped_radio.myInfo = mesh_pb2.MyNodeInfo(my_node_num=123)
    stopped_radio.nodesByNum = {}
    stopped_radio.isConnected.set()
    stopped_radio._sendToRadioImpl = lambda _to_radio: None
    stopped_radio.queueStatus = mesh_pb2.QueueStatus(free=0, maxlen=16)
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


if __name__ == "__main__":
    unittest.main()
