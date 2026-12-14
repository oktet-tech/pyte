# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Konstantin Ushakov
"""pyte.tools.packetdrill unit tests (offline: argv build + output parse).

Fixtures under tests/data/packetdrill/ are real packetdrill output.
"""
from pathlib import Path

import pytest

from pyte.errors import PacketdrillError, ToolError
from pyte.tools.packetdrill import ErrorKind, Mode, Opts, parse_result

DATA = Path(__file__).parent / "data" / "packetdrill"


def _text(name: str) -> str:
    return (DATA / name).read_text()


# -- argv building ----------------------------------------------------------

def test_to_argv_local():
    o = Opts(Mode.LOCAL, script="a.pkt", local_ip="192.0.2.1",
             remote_ip="192.0.2.2", gateway_ip="192.0.2.254",
             netmask_ip="255.255.255.0", tolerance_usecs=10000,
             defines=(("A", "1"), ("B", "x")))
    assert o.to_argv() == [
        "--ip_version=ipv4", "--local_ip=192.0.2.1",
        "--gateway_ip=192.0.2.254", "--netmask_ip=255.255.255.0",
        "--remote_ip=192.0.2.2", "--tolerance_usecs=10000",
        "-D", "A=1", "-D", "B=x", "a.pkt"]


def test_to_argv_local_minimal():
    assert Opts(Mode.LOCAL, script="a.pkt").to_argv() == [
        "--ip_version=ipv4", "a.pkt"]


def test_to_argv_client_order():
    o = Opts(Mode.CLIENT, script="a.pkt", local_ip="10.0.0.1",
             wire_gateway_mac="aa:bb:cc:dd:ee:ff", wire_server_dev="eth1",
             wire_client_dev="eth0", wire_server_at="10.99.0.2",
             defines=(("X", "1"),))
    assert o.to_argv() == [
        "--ip_version=ipv4", "--local_ip=10.0.0.1", "-D", "X=1",
        "--wire_server_at=10.99.0.2", "--wire_client_dev=eth0",
        "--wire_server_dev=eth1", "--wire_gateway_mac=aa:bb:cc:dd:ee:ff",
        "a.pkt"]


def test_to_argv_server():
    o = Opts(Mode.SERVER, wire_server_dev="eth1")
    assert o.to_argv() == [
        "--ip_version=ipv4", "--wire_server", "--wire_server_dev=eth1"]


def test_opts_rejects_missing_script():
    with pytest.raises(ValueError, match="script"):
        Opts(Mode.LOCAL)
    with pytest.raises(ValueError, match="script"):
        Opts(Mode.CLIENT)


def test_opts_rejects_script_in_server():
    with pytest.raises(ValueError, match="SERVER"):
        Opts(Mode.SERVER, script="a.pkt")


def test_opts_rejects_wire_options_in_local():
    with pytest.raises(ValueError, match="LOCAL"):
        Opts(Mode.LOCAL, script="a.pkt", wire_client_dev="eth0")


def test_error_class():
    assert issubclass(PacketdrillError, ToolError)


# -- result parsing ---------------------------------------------------------

def test_parse_timing():
    r = parse_result(False, _text("timing.txt"))
    assert (r.passed, r.kind, r.line) == (False, ErrorKind.TIMING, 52)
    assert r.message.startswith("tcp_tcp_info_tcp-info-rwnd-limited.pkt:52:")


def test_parse_syscall_skips_noise_before_error():
    r = parse_result(False, _text("syscall.txt"))
    assert (r.passed, r.kind, r.line) == (False, ErrorKind.SYSCALL, 28)
    assert r.message.startswith("tcp_md5_md5-only-on-client-ack.pkt:28:")


def test_parse_packet():
    r = parse_result(False, _text("packet.txt"))
    assert (r.passed, r.kind, r.line) == (False, ErrorKind.PACKET, 16)
    assert r.script_packet == (
        "0.000289 S. 0:0(0) ack 11 <mss 1460,nop,nop,sackOK>")
    assert r.actual_packet.startswith("0.000523 S. 0:0(0) ack 1 win 65535")


def test_parse_packet_with_numbered_actual_packets():
    r = parse_result(False, _text("packet_multi.txt"))
    assert (r.kind, r.line) == (ErrorKind.PACKET, 24)
    assert r.script_packet == "0.000894 P. 1:4001(4000) ack 1"
    assert r.actual_packet == "0.000960 . 1:1001(1000) ack 1 win 256"


def test_parse_inject():
    r = parse_result(False, _text("inject.txt"), _text("inject.server.txt"))
    assert (r.passed, r.kind, r.line) == (False, ErrorKind.INJECT, 21)


def test_parse_null_packet_without_server_evidence_is_packet():
    r = parse_result(False, _text("inject.txt"))
    assert r.kind is ErrorKind.PACKET


def test_parse_control():
    r = parse_result(False, _text("control.txt"))
    assert (r.passed, r.kind, r.line) == (False, ErrorKind.CONTROL, None)
    assert "wire server" in r.message


def test_parse_init():
    r = parse_result(False, _text("init.txt"))
    assert (r.passed, r.kind, r.line) == (False, ErrorKind.INIT, None)
    assert "error executing init command" in r.message


@pytest.mark.parametrize("text, kind", [
    ("a.pkt:3: Timed out waiting for packet\n", ErrorKind.MISSING),
    ("a.pkt:3: error executing code: boom\n", ErrorKind.CODE),
    ("a.pkt:3: error in Python code\n", ErrorKind.CODE),
    ("remote side closed connection\n", ErrorKind.CONTROL),
])
def test_parse_other_classes(text, kind):
    r = parse_result(False, text)
    assert r.kind is kind
    assert r.line == (3 if text.startswith("a.pkt:3") else None)


def test_parse_other():
    r = parse_result(False, "\nsomething odd\nmore\n")
    assert (r.passed, r.kind, r.line) == (False, ErrorKind.OTHER, None)
    assert r.message == "something odd"
    assert r.script_packet is None and r.actual_packet is None


def test_parse_passed_ignores_text():
    r = parse_result(True, _text("timing.txt"))
    assert (r.passed, r.kind, r.line, r.message) == (True, None, None, "")
    assert r.raw == _text("timing.txt")


def test_parse_passed_empty_fixture():
    assert parse_result(True, _text("passed.txt")).passed
