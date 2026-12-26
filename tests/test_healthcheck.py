"""docker/healthcheck.py, run as Docker runs it: a script with an exit code."""

import importlib
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from test_server_lifecycle import start_server, wait_for

HEALTHCHECK = Path(__file__).resolve().parents[1] / "docker" / "healthcheck.py"


def healthcheck(cwd, **env):
    result = subprocess.run(
        [sys.executable, str(HEALTHCHECK)],
        cwd=cwd,
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    return result.returncode, result.stdout


def test_healthcheck_never_connects_to_the_radio(tmp_path):
    # Meshtastic keeps one TCP client. A second connection closes the BBS's.
    with socket.create_server(("127.0.0.1", 0)) as radio:
        radio.setblocking(False)
        heartbeat = tmp_path / "bbs_heartbeat"
        proc = start_server(
            tmp_path,
            interface=f"type = tcp\nhostname = 127.0.0.1\nport = {radio.getsockname()[1]}\n",
        )
        try:
            healthy = wait_for(lambda: healthcheck(tmp_path, BBS_HEARTBEAT_PATH=str(heartbeat))[0] == 0)
        finally:
            proc.kill()
            proc.communicate()

        assert healthy, "the server never became healthy"
        with pytest.raises(BlockingIOError):
            radio.accept()


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("{later}|CONNECTED", 0),
        ("{later}|DISCONNECTED", 1),
        ("{later}|STARTING", 1),
        ("{earlier}|CONNECTED", 1),
        ("nan|CONNECTED", 1),
        ("", 1),
        ("CONNECTED", 1),
    ],
)
def test_only_a_current_connected_heartbeat_is_healthy(tmp_path, content, expected):
    # Docker runs the healthcheck in the application folder.
    (tmp_path / "run").mkdir()
    now = time.monotonic()
    (tmp_path / "run" / "bbs_heartbeat").write_text(content.format(later=now + 30, earlier=now - 30))

    code, output = healthcheck(tmp_path)

    assert code == expected, output


def test_missing_heartbeat_is_unhealthy(tmp_path):
    code, _output = healthcheck(tmp_path)

    assert code == 1


def test_hung_server_becomes_unhealthy(monkeypatch, tmp_path):
    # Write a real heartbeat, then let time pass without another one.
    heartbeat = tmp_path / "bbs_heartbeat"
    proc = start_server(tmp_path)
    try:
        assert wait_for(heartbeat.exists), "server never wrote a heartbeat"
        assert wait_for(lambda: healthcheck(tmp_path, BBS_HEARTBEAT_PATH=str(heartbeat))[0] == 0)
    finally:
        proc.kill()
        proc.communicate()

    check_heartbeat = importlib.import_module("docker.healthcheck").check_heartbeat
    real = time.monotonic
    assert check_heartbeat(heartbeat)[0] is True
    monkeypatch.setattr("time.monotonic", lambda: real() + 61)
    assert check_heartbeat(heartbeat)[0] is False


def test_heartbeat_from_before_a_reboot_is_replaced_when_startup_fails(tmp_path):
    # The clock behind the expiry restarts at boot, so an old one can be far ahead.
    heartbeat = tmp_path / "bbs_heartbeat"
    heartbeat.write_text(f"{time.monotonic() + 86400}|CONNECTED")
    unopenable = tmp_path / "not-a-file"
    unopenable.mkdir()

    start_server(tmp_path, db_path=unopenable).communicate(timeout=10)

    code, output = healthcheck(tmp_path, BBS_HEARTBEAT_PATH=str(heartbeat))
    assert code == 1, output
