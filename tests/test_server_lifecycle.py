"""BBSApp startup, configuration, and shutdown."""

import contextlib
import importlib
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
from unittest.mock import Mock

import pytest
from conftest import ROOT, needs_unix_signals
from pubsub.core import Publisher

import database_core

MENU_CONFIG = (
    "[menu]\n"
    "main_menu_items = Q,B,U,X\n"
    "bbs_menu_items = M,B,C,J,X\n"
    "utilities_menu_items = S,F,W,X\n"
)


def write_config(path, extra="", interface=""):
    path.write_text(
        "[interface]\ndriver = meshcore_stub\n" + interface + "\n" + MENU_CONFIG + "\n" + extra,
        encoding="utf-8",
    )


@pytest.fixture
def server(monkeypatch, tmp_path):
    # server imports command_handlers, which reads menu items from ./config.ini.
    write_config(tmp_path / "config.ini")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BBS_KEEPALIVE_INTERVAL", raising=False)
    for name in ("mesh_integration", "command_handlers", "js8call_integration", "message_processing", "server"):
        sys.modules.pop(name, None)
    yield importlib.import_module("server")
    database_core.close_db_connection()
    database_core.set_db_path(None)


def test_meshtastic_receive_accepts_the_radio_interface(server, monkeypatch):
    app = server.BBSApp()
    app.driver = object()
    app.last_rx_time = 0
    on_receive = Mock()
    monkeypatch.setattr(server, "on_receive", on_receive)

    # Meshtastic publishes undecoded packets directly on the parent topic.
    publisher = Publisher()
    publisher.subscribe(app._handle_packet, "meshtastic.receive")
    packet = {"encrypted": b"payload"}
    publisher.sendMessage("meshtastic.receive", packet=packet, interface=object())

    assert app.last_rx_time > 0
    on_receive.assert_called_once_with(packet, app.driver)


def test_keepalive_interval_is_read_from_the_config_file(server, monkeypatch, tmp_path):
    config_file = tmp_path / "bbs.ini"
    write_config(
        config_file,
        f"[database]\ndb_path = {tmp_path / 'bbs.db'}\n\n[healthcheck]\nkeepalive_interval = 45\n",
    )
    monkeypatch.setattr(sys, "argv", ["server.py", "--config", str(config_file)])

    app = server.BBSApp()
    app._setup_config()

    assert app.keepalive_interval == 45


@pytest.mark.parametrize("value", ["0", "-1"])
def test_keepalive_interval_below_one_second_falls_back_to_the_default(server, monkeypatch, tmp_path, value):
    # A non-positive interval would send a radio probe on every monitoring cycle.
    config_file = tmp_path / "bbs.ini"
    write_config(
        config_file,
        f"[database]\ndb_path = {tmp_path / 'bbs.db'}\n\n[healthcheck]\nkeepalive_interval = {value}\n",
    )
    monkeypatch.setattr(sys, "argv", ["server.py", "--config", str(config_file)])

    app = server.BBSApp()
    app._setup_config()

    assert app.keepalive_interval == 120


@pytest.mark.parametrize(
    ("config_value", "cli_args"),
    [("0", []), ("-1", []), ("10", ["--heartbeat-interval", "0"])],
    ids=["config-zero", "config-negative", "cli-zero"],
)
def test_heartbeat_interval_below_one_second_falls_back_to_the_default(
    server, monkeypatch, tmp_path, config_value, cli_args
):
    # A zero interval makes the monitoring loop spin without sleeping.
    config_file = tmp_path / "bbs.ini"
    write_config(
        config_file,
        f"[database]\ndb_path = {tmp_path / 'bbs.db'}\n\n[healthcheck]\nheartbeat_interval = {config_value}\n",
    )
    monkeypatch.setattr(sys, "argv", ["server.py", "--config", str(config_file), *cli_args])

    app = server.BBSApp()
    app._setup_config()

    assert app.heartbeat_interval == 10


def copy_server(tmp_path):
    """Copies the code, so that a server process can't read or change the project folder's data."""
    folder = tmp_path / "project"
    folder.mkdir()
    for module in ROOT.glob("*.py"):
        shutil.copy(module, folder)
    return folder / "server.py"


def start_server(tmp_path, db_path=None, interface=""):
    db_path = db_path or tmp_path / "bbs.db"
    write_config(
        tmp_path / "config.ini",
        f"[database]\ndb_path = {db_path}\n\n[healthcheck]\nheartbeat_interval = 1\n",
        interface,
    )
    env = dict(os.environ, BBS_HEARTBEAT_PATH=str(tmp_path / "bbs_heartbeat"))
    return subprocess.Popen(
        [sys.executable, str(copy_server(tmp_path))],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def wait_for(condition, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.1)
    return False


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT], ids=["docker-stop", "ctrl-c"])
@needs_unix_signals
def test_stop_signal_shuts_the_server_down_cleanly(tmp_path, signum):
    heartbeat = tmp_path / "bbs_heartbeat"
    proc = start_server(tmp_path)
    try:
        assert wait_for(heartbeat.exists), "server never wrote a heartbeat"

        proc.send_signal(signum)
        # Docker sends SIGKILL 10 seconds after SIGTERM.
        output, _ = proc.communicate(timeout=8)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()

    assert proc.returncode == 0, output
    assert "BBS Application shutting down" in output
    assert not heartbeat.exists()


@pytest.fixture
def restore_signal_handlers():
    saved = {signum: signal.getsignal(signum) for signum in (signal.SIGTERM, signal.SIGINT)}
    yield
    for signum, handler in saved.items():
        signal.signal(signum, handler)


@needs_unix_signals
def test_second_stop_signal_does_not_interrupt_shutdown(server, monkeypatch, tmp_path, restore_signal_handlers):
    config_file = tmp_path / "bbs.ini"
    write_config(config_file, f"[database]\ndb_path = {tmp_path / 'bbs.db'}\n")
    heartbeat = tmp_path / "bbs_heartbeat"
    monkeypatch.setenv("BBS_HEARTBEAT_PATH", str(heartbeat))
    monkeypatch.setattr(sys, "argv", ["server.py", "--config", str(config_file)])

    # docker stop arrives while the monitoring loop sleeps.
    def sleep_then_stop(_seconds):
        os.kill(os.getpid(), signal.SIGTERM)

    monkeypatch.setattr("time.sleep", sleep_then_stop)

    # Shutdown waits for in-flight message handlers, which can take seconds.
    # The operator presses Ctrl-C again during that wait.
    drained = []
    real_shutdown_executor = server.shutdown_executor

    def impatient_shutdown_executor(wait=True, **kwargs):
        if wait:
            os.kill(os.getpid(), signal.SIGINT)
        real_shutdown_executor(wait=wait, **kwargs)
        if wait:
            drained.append(True)

    monkeypatch.setattr(server, "shutdown_executor", impatient_shutdown_executor)

    app = server.BBSApp()
    try:
        app.run()
    except KeyboardInterrupt:
        pytest.fail("the second signal escaped run() and cut shutdown short")

    assert drained == [True]
    assert not heartbeat.exists()


# Runs server.py with a radio library that gets stuck. Sleeps are 10 times
# shorter, to keep the test fast.
STUCK_SERVER = """
import logging, os, runpy, sys, threading, time

import config_init
from radio_drivers import MeshtasticDriver

real_sleep = time.sleep
time.sleep = lambda seconds: real_sleep(seconds / 10)
server_path, stuck_in = sys.argv[1:]
sys.argv = [server_path]


class Radio:
    nodes = {}
    queue = {}
    queueStatus = None
    isConnected = stuck_in != "cleanup"

    def close(self):
        open("closing", "w").close()
        threading.Event().wait()


def block_log_output():
    # A write to log output that nobody reads holds this lock until it finishes.
    while "CONNECTED" not in open(os.environ["BBS_HEARTBEAT_PATH"]).read():
        real_sleep(0.01)
    logging.getLogger().handlers[0].acquire()
    open("log_blocked", "w").close()
    threading.Event().wait()


def get_driver(config):
    if stuck_in == "logging":
        threading.Thread(target=block_log_output, daemon=True).start()
    if stuck_in == "timer":
        # The library's heartbeat timer. Python waits for it before it exits.
        Radio.close = lambda self: None
        threading.Timer(60, print).start()
    return MeshtasticDriver(Radio()), Radio()


config_init.get_driver = get_driver
runpy.run_path(server_path, run_name="__main__")
"""


@pytest.mark.parametrize(
    ("stuck_in", "stop_when"),
    [
        ("close", "bbs_heartbeat"),
        ("cleanup", "closing"),
        ("timer", "bbs_heartbeat"),
        ("logging", "log_blocked"),
    ],
)
@needs_unix_signals
def test_server_stops_while_something_is_stuck(tmp_path, stuck_in, stop_when):
    write_config(tmp_path / "config.ini", f"[database]\ndb_path = {tmp_path / 'bbs.db'}\n")
    heartbeat = tmp_path / "bbs_heartbeat"
    server_file = copy_server(tmp_path)
    proc = subprocess.Popen(
        [sys.executable, "-c", STUCK_SERVER, str(server_file), stuck_in],
        cwd=tmp_path,
        env=dict(os.environ, BBS_HEARTBEAT_PATH=str(heartbeat), PYTHONPATH=str(server_file.parent)),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        assert wait_for((tmp_path / stop_when).exists), "the server never got to that point"
        if stop_when == "bbs_heartbeat":
            assert wait_for(lambda: "CONNECTED" in heartbeat.read_text())
        proc.send_signal(signal.SIGTERM)
        output, _ = proc.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        output, _ = proc.communicate()
        pytest.fail(f"the server kept running:\n{output}")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()

    assert proc.returncode == 1, output
    # Blocked log output can't take the message.
    assert ("Exiting without" in output) == (stuck_in != "logging")
    assert not heartbeat.exists()


def test_server_exits_with_an_error_when_the_database_cannot_open(tmp_path):
    # A directory can't be opened as a SQLite file.
    unopenable = tmp_path / "not-a-file"
    unopenable.mkdir()

    proc = start_server(tmp_path, db_path=unopenable)
    try:
        output, _ = proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        output, _ = proc.communicate()
        pytest.fail(f"server kept running without a database:\n{output}")

    assert proc.returncode != 0, output
    assert str(unopenable) in output


def test_startup_needs_no_run_folder_when_the_heartbeat_goes_elsewhere(server, monkeypatch, tmp_path):
    monkeypatch.setenv("BBS_HEARTBEAT_PATH", str(tmp_path / "bbs_heartbeat"))
    monkeypatch.setattr(sys, "argv", ["server.py", "--config", str(tmp_path / "config.ini")])
    # A file with that name blocks the folder, as a read-only folder would.
    (tmp_path / "run").touch()

    app = server.BBSApp()
    app._setup_config()

    assert (tmp_path / "bbs_heartbeat").exists()


def test_server_starts_when_the_run_folder_cannot_be_created(server, monkeypatch, tmp_path, caplog):
    monkeypatch.delenv("BBS_HEARTBEAT_PATH", raising=False)
    monkeypatch.setattr(sys, "argv", ["server.py"])
    # A file with that name blocks the folder, as a read-only folder would.
    (tmp_path / "run").touch()

    app = server.BBSApp()
    app._setup_config()

    assert "Set BBS_HEARTBEAT_PATH" in caplog.text


def test_failed_heartbeats_leave_no_files_behind(server, tmp_path):
    app = server.BBSApp()
    # A folder at the heartbeat path can't be replaced with a file.
    heartbeat = tmp_path / "health" / "bbs_heartbeat"
    heartbeat.mkdir(parents=True)
    app.heartbeat_path = str(heartbeat)

    app._write_heartbeat("CONNECTED")

    assert list(heartbeat.parent.iterdir()) == [heartbeat]


def test_heartbeat_cut_short_by_a_stop_signal_leaves_no_file_behind(server, monkeypatch, tmp_path):
    app = server.BBSApp()
    health = tmp_path / "health"
    health.mkdir()
    app.heartbeat_path = str(health / "bbs_heartbeat")

    def stop_signal(*_args):
        raise KeyboardInterrupt

    monkeypatch.setattr(server.os, "replace", stop_signal)
    with pytest.raises(KeyboardInterrupt):
        app._write_heartbeat("CONNECTED")

    assert list(health.iterdir()) == []


@needs_unix_signals
def test_stop_signal_during_cleanup_still_closes_the_radio(server, monkeypatch, tmp_path, restore_signal_handlers):
    config_file = tmp_path / "bbs.ini"
    write_config(config_file, f"[database]\ndb_path = {tmp_path / 'bbs.db'}\n")
    monkeypatch.setenv("BBS_HEARTBEAT_PATH", str(tmp_path / "bbs_heartbeat"))
    monkeypatch.setattr(sys, "argv", ["server.py", "--config", str(config_file)])
    events = []
    real_get_driver = server.get_driver

    def get_driver(config):
        driver, raw_interface = real_get_driver(config)
        driver.close = lambda: events.append("radio closed")
        return driver, raw_interface

    def shutdown_executor(wait=True, **_kwargs):
        if wait:
            events.append("waited for workers")
        else:
            # docker stop arrives while a finished session is cleaned up.
            os.kill(os.getpid(), signal.SIGTERM)

    monkeypatch.setattr(server, "get_driver", get_driver)
    monkeypatch.setattr(server, "shutdown_executor", shutdown_executor)
    app = server.BBSApp()
    monkeypatch.setattr(app, "_run_monitoring_cycle", lambda _raw_interface: None)

    app.run()

    # Workers may be waiting on the radio, and closing it releases them.
    assert events == ["radio closed", "waited for workers"]


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
@needs_unix_signals
def test_stop_signal_during_startup_shuts_down_cleanly(server, monkeypatch, tmp_path, restore_signal_handlers, signum):
    heartbeat = tmp_path / "bbs_heartbeat"
    monkeypatch.setenv("BBS_HEARTBEAT_PATH", str(heartbeat))
    monkeypatch.setattr(sys, "argv", ["server.py", "--config", str(tmp_path / "config.ini")])
    monkeypatch.setattr(server, "initialize_database", lambda: os.kill(os.getpid(), signum))
    # A signal nobody handles would end the test run, so fail instead.
    signal.signal(signal.SIGTERM, lambda *_: pytest.fail("SIGTERM was not handled"))

    server.BBSApp().run()

    assert not heartbeat.exists()


@pytest.mark.parametrize("waiting", ["for the next heartbeat", "to reconnect"])
@needs_unix_signals
def test_stop_signal_that_python_swallows_still_stops(server, monkeypatch, tmp_path, restore_signal_handlers, waiting):
    heartbeat = tmp_path / "bbs_heartbeat"
    monkeypatch.setenv("BBS_HEARTBEAT_PATH", str(heartbeat))
    monkeypatch.setattr(sys, "argv", ["server.py", "--config", str(tmp_path / "config.ini")])
    app = server.BBSApp()
    real_sleep = time.sleep
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 1:
            # Python drops an exception raised in a destructor, so the handler's
            # KeyboardInterrupt never reaches run().
            with contextlib.suppress(KeyboardInterrupt):
                os.kill(os.getpid(), signal.SIGTERM)
        real_sleep(0.001)

    monkeypatch.setattr("time.sleep", sleep)
    if waiting == "to reconnect":
        monkeypatch.setattr(app, "_run_monitoring_cycle", lambda _raw_interface: None)

    app.run()

    assert sum(waits) <= 1, "the BBS kept waiting after the signal"
    assert not heartbeat.exists(), "the BBS didn't shut down"


@needs_unix_signals
def test_stop_signal_while_a_log_line_is_written_still_stops(server, monkeypatch, tmp_path, restore_signal_handlers):
    class Terminal:
        """Refuses a write that starts during another one, as stderr does."""

        writing = False

        def write(self, _text):
            if self.writing:
                raise RuntimeError("reentrant call")
            self.writing = True
            try:
                if signal.getsignal(signal.SIGTERM) == app._handle_stop_signal:
                    signals_sent.append(signal.SIGTERM)
                    os.kill(os.getpid(), signal.SIGTERM)
            finally:
                self.writing = False

        def flush(self):
            pass

    signals_sent = []
    heartbeat = tmp_path / "bbs_heartbeat"
    monkeypatch.setenv("BBS_HEARTBEAT_PATH", str(heartbeat))
    monkeypatch.setattr(sys, "argv", ["server.py", "--config", str(tmp_path / "config.ini")])
    server.logger.setLevel(logging.INFO)
    app = server.BBSApp()

    def keep_running(_raw_interface):
        app.running = False  # skips the reconnect delay
        pytest.fail("the BBS kept running")

    monkeypatch.setattr(app, "_run_monitoring_cycle", keep_running)
    terminal = Terminal()
    monkeypatch.setattr(sys, "stderr", terminal)
    log_handler = logging.StreamHandler(terminal)
    server.logger.addHandler(log_handler)
    try:
        app.run()
    finally:
        server.logger.removeHandler(log_handler)
        server.logger.setLevel(logging.NOTSET)

    assert signals_sent == [signal.SIGTERM]
    assert not heartbeat.exists()
