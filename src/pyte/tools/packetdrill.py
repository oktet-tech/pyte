# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Konstantin Ushakov
"""pyte.tools.packetdrill: options and result parser for packetdrill.

Offline half of the wrapper: building the argument list and turning the
captured output of one script run into a :class:`Result`. Nothing here
talks to an agent.

argv order (each option omitted when unset)::

    --ip_version=ipv4 --local_ip= --gateway_ip= --netmask_ip=
    --remote_ip= --tolerance_usecs= (-D NAME=VALUE)... <wire options>
    <script>

wire options: SERVER gives ``--wire_server --wire_server_dev=``; CLIENT
gives ``--wire_server_at= --wire_client_dev= --wire_server_dev=
--wire_gateway_mac=``; LOCAL gives none.

Result classification looks at the first error line (the first line that
matches one of the patterns below, in this order)::

    timing error                           TIMING
    Timed out waiting for packet           MISSING
    error handling packet: (null) and
      "Message too long" in the server log INJECT
    error handling packet                  PACKET
    runtime error in                       SYSCALL
    error executing init command           INIT
    wire server / remote side closed       CONTROL
    error executing code / in Python code  CODE
    anything else, non-zero exit           OTHER
"""
from __future__ import annotations

import enum
import re
from dataclasses import dataclass

from pyte.tools import _tool


class Mode(enum.Enum):
    """How packetdrill is run: on its own or as one side of a wire pair."""
    LOCAL = "local"
    CLIENT = "client"
    SERVER = "server"


class ErrorKind(enum.Enum):
    """Why a script failed, from the first error line of its output."""
    TIMING = "timing"
    PACKET = "packet"
    MISSING = "missing"
    SYSCALL = "syscall"
    INIT = "init"
    CONTROL = "control"
    CODE = "code"
    INJECT = "inject"
    TIMEOUT = "timeout"
    OTHER = "other"


@dataclass(frozen=True)
class Opts:
    """packetdrill command-line options.

    Parameters
    ----------
    mode:
        LOCAL runs the script on one host; CLIENT drives a remote wire
        server; SERVER is that wire server (no script).
    script:
        Path of the .pkt script; required unless SERVER, forbidden in it.
    local_ip, remote_ip, gateway_ip, netmask_ip:
        Addresses of the test topology.
    tolerance_usecs:
        Timing tolerance of the script, microseconds.
    defines:
        ``-D NAME=VALUE`` pairs, passed in the given order.
    wire_server_at:
        CLIENT: address of the wire server.
    wire_client_dev, wire_server_dev, wire_gateway_mac:
        Wire-mode devices and gateway MAC (see the module docstring for
        which mode takes which).
    """
    mode: Mode
    script: str | None = None
    local_ip: str | None = None
    remote_ip: str | None = None
    gateway_ip: str | None = None
    netmask_ip: str | None = None
    tolerance_usecs: int | None = None
    defines: tuple[tuple[str, str], ...] = ()
    wire_server_at: str | None = None
    wire_client_dev: str | None = None
    wire_server_dev: str | None = None
    wire_gateway_mac: str | None = None

    def __post_init__(self) -> None:
        if self.mode is Mode.SERVER:
            if self.script is not None:
                raise ValueError("Opts.script is not allowed in SERVER mode")
        elif not self.script:
            raise ValueError("Opts.script is required outside SERVER mode")
        if self.mode is Mode.LOCAL and any(
                v is not None for v in (
                    self.wire_server_at, self.wire_client_dev,
                    self.wire_server_dev, self.wire_gateway_mac)):
            raise ValueError("wire options are not allowed in LOCAL mode")

    def to_argv(self) -> list[str]:
        """Build the packetdrill argument list (without argv[0])."""
        argv = ["--ip_version=ipv4"]
        argv += _tool.opt_eq("--local_ip=", self.local_ip)
        argv += _tool.opt_eq("--gateway_ip=", self.gateway_ip)
        argv += _tool.opt_eq("--netmask_ip=", self.netmask_ip)
        argv += _tool.opt_eq("--remote_ip=", self.remote_ip)
        argv += _tool.opt_eq("--tolerance_usecs=", self.tolerance_usecs)
        for name, value in self.defines:
            argv += ["-D", f"{name}={value}"]
        if self.mode is Mode.SERVER:
            argv += ["--wire_server"]
            argv += _tool.opt_eq("--wire_server_dev=", self.wire_server_dev)
        elif self.mode is Mode.CLIENT:
            argv += _tool.opt_eq("--wire_server_at=", self.wire_server_at)
            argv += _tool.opt_eq("--wire_client_dev=", self.wire_client_dev)
            argv += _tool.opt_eq("--wire_server_dev=", self.wire_server_dev)
            argv += _tool.opt_eq("--wire_gateway_mac=",
                                 self.wire_gateway_mac)
        if self.script is not None:
            argv.append(self.script)
        return argv


@dataclass(frozen=True)
class Result:
    """Outcome of one script run.

    ``message`` is the first error line as printed; ``script_packet`` and
    ``actual_packet`` are the text after the ``script packet:`` and
    ``actual packet:`` labels (the first actual packet when several are
    listed), None when the output has no such line.
    """
    passed: bool
    kind: ErrorKind | None
    line: int | None
    message: str
    script_packet: str | None
    actual_packet: str | None
    raw: str


# First match wins; each entry is (kind, pattern for one output line).
_LINE_KINDS = (
    (ErrorKind.TIMING, re.compile(r"timing error")),
    (ErrorKind.MISSING, re.compile(r"Timed out waiting for packet")),
    (ErrorKind.PACKET, re.compile(r"error handling packet")),
    (ErrorKind.SYSCALL, re.compile(r"runtime error in ")),
    (ErrorKind.INIT, re.compile(r"error executing init command")),
    (ErrorKind.CONTROL,
     re.compile(r"wire server|remote side closed connection")),
    (ErrorKind.CODE,
     re.compile(r"error executing code|error in Python code")),
)
_NULL_PACKET = "error handling packet: (null)"
_LINE_NO = re.compile(r"^\S+\.pkt:(\d+):")
_SCRIPT_PKT = re.compile(r"^\s*script packet:\s*(.*?)\s*$")
_ACTUAL_PKT = re.compile(r"^\s*actual(?: #\d+)? packet:\s*(.*?)\s*$")


def _classify(line: str, server_text: str) -> ErrorKind | None:
    if _NULL_PACKET in line and "Message too long" in server_text:
        return ErrorKind.INJECT
    for kind, pattern in _LINE_KINDS:
        if pattern.search(line):
            return kind
    return None


def parse_result(exited_ok: bool, text: str, server_text: str = "") -> Result:
    """Interpret the output of one packetdrill run.

    A run that exited cleanly passed whatever it printed. Otherwise the
    first line that matches a known error decides the kind; output with
    no such line is OTHER, its first non-empty line the message.
    """
    if exited_ok:
        return Result(True, None, None, "", None, None, text)
    lines = text.splitlines()
    kind = None
    message = ""
    for line in lines:
        kind = _classify(line, server_text)
        if kind is not None:
            message = line
            break
    else:
        kind = ErrorKind.OTHER
        message = next((ln for ln in lines if ln.strip()), "")
    m = _LINE_NO.match(message)
    script_packet = actual_packet = None
    for line in lines:
        m_s = _SCRIPT_PKT.match(line)
        if m_s and script_packet is None:
            script_packet = m_s.group(1)
        m_a = _ACTUAL_PKT.match(line)
        if m_a and actual_packet is None:
            actual_packet = m_a.group(1)
    return Result(False, kind, int(m.group(1)) if m else None, message,
                  script_packet, actual_packet, text)
