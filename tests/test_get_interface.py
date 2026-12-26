"""Opening the radio that the configuration names."""

import socket
from types import SimpleNamespace

import pytest

import config_init


@pytest.fixture
def radios(monkeypatch):
    """Fake Meshtastic interfaces that report how they were opened."""
    ports = []
    sock = socket.socket()
    monkeypatch.setattr(config_init.serial.tools.list_ports, "comports", lambda: ports)
    monkeypatch.setattr(
        config_init.meshtastic.serial_interface, "SerialInterface", lambda port: ("serial", port), raising=False
    )
    monkeypatch.setattr(
        config_init.meshtastic.tcp_interface,
        "TCPInterface",
        lambda hostname: SimpleNamespace(hostname=hostname, socket=sock),
        raising=False,
    )
    yield SimpleNamespace(ports=ports, sock=sock)
    sock.close()


def test_serial_uses_the_configured_port(radios):
    radios.ports += [SimpleNamespace(device="/dev/ttyUSB0"), SimpleNamespace(device="/dev/ttyUSB1")]

    opened = config_init.get_interface({"interface_type": "serial", "port": "/dev/ttyACM0"})

    assert opened == ("serial", "/dev/ttyACM0")


def test_serial_finds_the_only_port(radios):
    radios.ports.append(SimpleNamespace(device="/dev/ttyUSB0"))

    assert config_init.get_interface({"interface_type": "serial", "port": None}) == ("serial", "/dev/ttyUSB0")


@pytest.mark.parametrize(
    ("devices", "error"),
    [
        ([], "No serial ports detected."),
        (["/dev/ttyUSB0", "/dev/ttyUSB1"], "Multiple serial ports detected: /dev/ttyUSB0, /dev/ttyUSB1."),
    ],
)
def test_serial_needs_a_port_when_it_cannot_choose_one(radios, devices, error):
    radios.ports += [SimpleNamespace(device=device) for device in devices]

    with pytest.raises(ValueError, match=error):
        config_init.get_interface({"interface_type": "serial", "port": None})


def test_tcp_turns_on_keepalive(radios):
    interface = config_init.get_interface({"interface_type": "tcp", "hostname": "radio.local"})

    assert interface.hostname == "radio.local"
    assert radios.sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)
    if hasattr(socket, "TCP_KEEPIDLE"):
        assert radios.sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE) == 60


def test_tcp_radio_opens_when_keepalive_cannot_be_set(radios):
    radios.sock.close()

    assert config_init.get_interface({"interface_type": "tcp", "hostname": "radio.local"}).hostname == "radio.local"


@pytest.mark.parametrize(
    ("system_config", "error"),
    [
        ({"interface_type": "tcp", "hostname": None}, "Hostname must be specified"),
        ({"interface_type": "ble"}, "Invalid interface type"),
    ],
)
def test_incomplete_configuration_is_refused(radios, system_config, error):
    with pytest.raises(ValueError, match=error):
        config_init.get_interface(system_config)
