"""The BBS on a quiet mesh, over meshtastic's real MeshInterface.

Only the wire is faked. The keepalive depends on how the library itself behaves
(which fields myInfo has, which calls wait, which calls exit the process), so a
hand-written interface would hide the failures these tests are for.
"""

import importlib
import sys
from types import SimpleNamespace

import pytest
from conftest import BBS_NUM, PEER_ID, _write_menu_config
from meshtastic.mesh_interface import MeshInterface
from meshtastic.protobuf import mesh_pb2

from radio_drivers import MeshtasticDriver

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

    radio = QuietRadio()
    app = server.BBSApp()
    app.config = {"interface_type": "serial"}
    app.heartbeat_path = str(tmp_path / "bbs_heartbeat")
    app.driver = MeshtasticDriver(radio)
    radio.on_reply = lambda: app._handle_packet({})

    def sleep(seconds):
        clock.now += seconds
        if clock.now - start >= HOUR:
            app.running = False

    monkeypatch.setattr("time.sleep", sleep)

    def run():
        app._run_monitoring_cycle(radio)
        return clock.now - start

    yield app, radio, run
    server.shutdown_executor()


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
