"""The BBS on a quiet mesh, over meshtastic's real MeshInterface.

Only the wire is faked. The keepalive depends on how the library itself behaves
(which fields myInfo has, which calls wait, which calls exit the process), so a
hand-written interface would hide the failures these tests are for.
"""

import importlib
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from conftest import BBS_NUM, PEER_ID, _write_menu_config
from meshtastic.mesh_interface import MeshInterface
from meshtastic.protobuf import mesh_pb2

import database_core
from radio_drivers import MeshtasticDriver

healthcheck = importlib.import_module("docker.healthcheck")

HOUR = 3600


class QuietRadio(MeshInterface):
    """A working radio on a mesh where no other node ever transmits."""

    def __init__(self):
        super().__init__()
        self.myInfo = mesh_pb2.MyNodeInfo(my_node_num=BBS_NUM)
        self.localNode.nodeNum = BBS_NUM
        self.nodes = {}
        self.nodesByNum = {}
        self.isConnected.set()
        self.asked = []
        self.on_reply = lambda: None

    def is_stuck(self):
        return self.queueStatus is not None and self.queueStatus.free <= 0

    def _sendToRadioImpl(self, toRadio):
        self.asked.append(toRadio.packet.to)
        # The radio answers for itself. No other node is there to answer.
        if toRadio.packet.to == BBS_NUM:
            self.on_reply()


@pytest.fixture
def quiet_mesh(monkeypatch, tmp_path):
    """Runs the monitoring loop for a simulated hour of silence.

    Returns (app, radio, run). run() returns how many seconds the session
    lasted: a full hour, or less if the BBS dropped the radio.
    """
    _write_menu_config(tmp_path)
    monkeypatch.chdir(tmp_path)
    for name in ("mesh_integration", "command_handlers", "js8call_integration", "message_processing", "server"):
        sys.modules.pop(name, None)
    server = importlib.import_module("server")

    clock = SimpleNamespace(now=1_000_000.0)
    start = clock.now
    monkeypatch.setattr("time.time", lambda: clock.now)
    monkeypatch.setattr("time.monotonic", lambda: clock.now)

    radio = QuietRadio()
    app = server.BBSApp()
    app.config = {"interface_type": "serial"}
    app.heartbeat_path = str(tmp_path / "bbs_heartbeat")
    app.driver = MeshtasticDriver(radio)
    radio.on_reply = lambda: app._handle_packet({})

    real_sleep = time.sleep

    def sleep(seconds):
        if threading.current_thread() is not threading.main_thread():
            real_sleep(0.01)  # a keepalive waiting for the radio
            return
        # Simulated time passes faster than threads start, so let a keepalive
        # finish first, unless the radio never takes it. threading.enumerate()
        # can't find it: a thread leaves that list just before it has stopped.
        keepalive = app.driver._keepalive_thread
        if keepalive and not radio.is_stuck():
            keepalive.join(timeout=5)
        clock.now += seconds
        # The heartbeat has to stay valid until the loop writes the next one.
        healthy, reason = healthcheck.check_heartbeat(app.heartbeat_path)
        if not healthy:
            # Not an assert: the loop catches Exception, which would hide it.
            pytest.fail(f"unhealthy after {clock.now - start:.0f}s: {reason}")
        if clock.now - start >= HOUR:
            app.running = False

    monkeypatch.setattr("time.sleep", sleep)

    def run():
        app._run_monitoring_cycle(radio)
        return clock.now - start

    yield app, radio, run
    app.driver.close()
    server.shutdown_executor()
    database_core.close_db_connection()
    database_core.set_db_path(None)


def test_silent_peer_does_not_stop_the_bbs(quiet_mesh):
    app, radio, run = quiet_mesh
    app.driver = MeshtasticDriver(radio, bbs_nodes=[PEER_ID])

    assert run() >= HOUR
    # The peer may be off or refuse admin requests, and asking it costs airtime.
    assert set(radio.asked) == {BBS_NUM}


def test_quiet_mesh_without_peers_keeps_the_session(quiet_mesh):
    _app, radio, run = quiet_mesh

    assert run() >= HOUR
    assert set(radio.asked) == {BBS_NUM}


def test_radio_that_stops_answering_is_dropped(quiet_mesh):
    _app, radio, run = quiet_mesh
    radio.on_reply = lambda: None

    # The default watchdog is 300 seconds, checked every 10.
    assert run() == pytest.approx(300, abs=20)


def test_radio_with_a_full_transmit_queue_is_dropped(quiet_mesh):
    # Sending a keepalive would wait for space, and the watchdog would never run.
    _app, radio, run = quiet_mesh
    radio.on_reply = lambda: None
    radio.queueStatus = mesh_pb2.QueueStatus(free=0, maxlen=16)

    assert run() == pytest.approx(300, abs=20)


@pytest.mark.parametrize("setting", ["low_power = True", "keepalive_interval = 300", "heartbeat_interval = 600"])
def test_long_intervals_keep_the_session(quiet_mesh, monkeypatch, tmp_path, setting):
    app, radio, run = quiet_mesh
    config_file = tmp_path / "bbs.ini"
    config_file.write_text(
        "[interface]\ntype = serial\n\n"
        f"[database]\ndb_path = {tmp_path / 'bbs.db'}\n\n"
        f"[healthcheck]\n{setting}\n",
        encoding="utf-8",
    )
    for name in ("BBS_KEEPALIVE_INTERVAL", "BBS_WATCHDOG_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sys, "argv", ["server.py", "--config", str(config_file)])
    app._setup_config()

    assert run() >= HOUR
    assert set(radio.asked) == {BBS_NUM}
