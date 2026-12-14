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

Running: :func:`run` is LOCAL or CLIENT (one script, ends by itself),
:func:`serve` is the SERVER half that waits for a CLIENT until closed.
A failing script is a result of ``wait()``, never an exception.
"""
from __future__ import annotations

import enum
import re
import signal
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass

from pyte.errors import PacketdrillError, TeError
from pyte.errors import TimeoutError as TeTimeoutError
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


# ---------------------------------------------------------------------------
# running
# ---------------------------------------------------------------------------

#: The wire server's control port.
WIRE_PORT = 8081
_LISTENER = re.compile(rf":{WIRE_PORT}\b")


def _command(program: str, argv: list[str], cwd: str | None,
             path: str | None) -> tuple[str, list[str]]:
    """The job's program and arguments.

    Job.create has no working directory and a given environment
    replaces the whole one, so *cwd* and *path* go through a shell:
    ``sh -c 'cd "$1" && shift && exec "$@"' sh CWD PROGRAM ARGS...``,
    with ``PATH="$1:$PATH"`` ahead of the ``cd`` for *path*.
    """
    path = path or None         # "" would put the current directory on PATH
    cwd = cwd or None           # and `cd ""` is an error
    if cwd is None and path is None:
        return program, argv
    script = ""
    lead: list[str] = []
    if path is not None:
        script += 'PATH="$1:$PATH"; export PATH; shift; '
        lead.append(path)
    if cwd is not None:
        script += 'cd "$1" && shift && '
        lead.append(cwd)
    script += 'exec "$@"'
    return "sh", ["-c", script, "sh", *lead, program, *argv]


class Packetdrill(_tool.ToolHandle):
    """A running packetdrill (LOCAL or CLIENT) of one script.

    Made by :func:`run`.  Both stdout and stderr are read (packetdrill
    prints its errors on stderr) and logged at RING; ``wait()`` returns
    a :class:`Result` whatever the exit status.
    """

    tool = "packetdrill"
    error_cls = PacketdrillError
    default_timeout = 120.0

    def __init__(self, job, stdout_filter, stderr_filter):
        super().__init__(job, stdout_filter)
        self._stderr_filter = stderr_filter
        self._timed_out = False
        self._limit: float | None = None

    def wait(self, timeout=_tool._USE_DEFAULT) -> Result:
        """Wait for the script to end and classify what it printed.

        A script still running at *timeout* is stopped and gives
        ``ErrorKind.TIMEOUT`` with the output read so far, not an
        exception.  ``Result.raw`` is stdout then stderr.
        """
        if self._report is not None:
            return self._report
        timeout = self._resolve_timeout(timeout)
        self._limit = timeout
        start = time.monotonic()
        status = None
        try:
            status = self._job.wait(timeout=timeout)
        except TeTimeoutError:
            self._timed_out = True
            with suppress(TeError):
                self._job.stop()
                self._stopped = True
        try:
            raw = self._read_output(self._remaining(timeout, start))
        except TeTimeoutError:
            # A stopped script whose output did not end: nothing to show.
            if not self._timed_out:
                raise
            raw = ""
        if self._timed_out:
            self._report = Result(
                False, ErrorKind.TIMEOUT, None,
                f"The script did not end within {timeout:g} s", None, None,
                raw)
        else:
            self._report = parse_result(status.ok, raw)
        return self._report

    def _read_output(self, timeout) -> str:
        from pyte import log
        out = self._stdout_filter.read_all(timeout=timeout)
        err = self._stderr_filter.read_all(timeout=timeout)
        if out:
            log.ring(f"packetdrill stdout:\n{out}")
        if err:
            log.ring(f"packetdrill stderr:\n{err}")
        sep = "" if out.endswith("\n") or not out else "\n"
        return f"{out}{sep}{err}"

    def _parse(self, raw):
        return parse_result(True, raw)

    def _check_status(self, status, raw) -> None:
        """A failing script is a reading, not an error."""

    def _fail_status(self, status, raw) -> None:
        """No exit status is an error here (wait_silent() uses this)."""


#: How long close() gives the server to end on SIGTERM, seconds.
_TERM_WAIT = 5.0


class Server:
    """A running wire server (the SERVER half); made by :func:`serve`."""

    def __init__(self, pco, job, stdout_filter, stderr_filter):
        self._pco = pco
        self._job = job
        self._filters = (stdout_filter, stderr_filter)
        self._text = ["", ""]
        self._closed = False
        self._exited = False
        self._stopped = False
        self._destroyed = False

    def alive(self) -> bool:
        """True while the server's job has not exited; never blocks."""
        if self._closed or self._destroyed:
            return False
        if self._exited:
            return False
        try:
            self._job.wait(timeout=0)
        except TeTimeoutError:
            return True
        self._exited = True
        return False

    def listening(self) -> bool:
        """Whether this server listens on TCP 8081 now.

        True only while the server's own job runs and a listener on the
        port exists, so a server half left by an earlier run does not
        count.  Asks ``ss -ltn`` on the agent in a job that logs nothing, and never waits for the server.
        """
        if not self.alive():
            return False
        # Not a quiet job (that says "Running on ..." per poll): a job
        # made under silent_pass logs nothing, its RPCs included, and
        # still warns when one of its calls fails.
        with self._pco.silent_pass():
            done = self._pco.run("ss", ["-ltn"], log_level=None)
        return bool(_LISTENER.search(done.stdout))

    def _drain(self) -> None:
        from pyte import log
        for i, (name, flt) in enumerate(zip(
                ("stdout", "stderr"), self._filters)):
            new = "".join(m.data for m in flt.drain())
            if new:
                log.ring(f"packetdrill server {name}:\n{new}")
                self._text[i] += new

    def output(self) -> str:
        """What the server has printed so far, stdout then stderr.

        After close() the last text is returned as it is.
        """
        if not self._closed:
            self._drain()
        out, err = self._text
        sep = "" if out.endswith("\n") or not out else "\n"
        return f"{out}{sep}{err}"

    def _terminate(self) -> None:
        """SIGTERM, wait for the exit, kill only what does not end."""
        with suppress(TeError):     # a job that ended needs no stopping
            self._job.stop(timeout=_TERM_WAIT, signal=signal.SIGTERM)
        try:
            self._job.wait(timeout=_TERM_WAIT)
        except TeTimeoutError:
            self._job.stop(timeout=_TERM_WAIT, signal=signal.SIGKILL)
        except TeError:
            pass

    def close(self) -> None:
        """Stop the server, read what it said, destroy its job.

        The server is asked to end with SIGTERM (it removes its firewall
        rules then) and given a few seconds; only a server that does not
        end is killed.  The output is read before and after the stop.
        A failed step is repeated by the next call, the done ones are
        not.
        """
        if self._closed:
            return
        with suppress(TeError):
            self._drain()
        if not self._stopped:
            self._terminate()
            self._stopped = True
        with suppress(TeError):
            self._drain()
        if not self._destroyed:
            self._job.destroy()
            self._destroyed = True
        self._closed = True


def _launch(pco, program, argv, cwd, path):
    def _setup(job):
        return (job.stdout.attach_filter(name="packetdrill_stdout",
                                         readable=True),
                job.stderr.attach_filter(name="packetdrill_stderr",
                                         readable=True))

    prog, args = _command(program, argv, cwd, path)
    return _tool.launch(pco, prog, args, setup=_setup, quiet=True)


@contextmanager
def run(pco, opts: Opts, *, program: str = "packetdrill",
        cwd: str | None = None, path: str | None = None):
    """Run one script (LOCAL or CLIENT); yield a :class:`Packetdrill`.

    *cwd* is the directory the scripts' relative paths (``./defaults.sh``)
    are read in; *path* is put in front of the job's ``PATH``.

    Example::

        with packetdrill.run(pco, opts, cwd="/srv/pkt") as p:
            res = p.wait()
            assert res.passed, res.message
    """
    if opts.mode is Mode.SERVER:
        raise ValueError("run() runs a script: use serve() for SERVER")
    job, (out, err) = _launch(pco, program, opts.to_argv(), cwd, path)
    with _tool.running(Packetdrill(job, out, err)) as p:
        yield p


@contextmanager
def serve(pco, *, wire_server_dev: str, program: str = "packetdrill",
          path: str | None = None):
    """Run the wire server (SERVER); yield a :class:`Server`.

    Wait for ``Server.listening()`` before starting the CLIENT half.

    The server half removes its firewall rules only when its client
    ends (or when it gets SIGTERM), so it is closed after the client
    has ended: nest :func:`run` inside ``serve()``::

        with packetdrill.serve(srv, wire_server_dev="eth1") as s:
            wait_for(s.listening)
            with packetdrill.run(pco, opts) as p:
                res = p.wait()
    """
    argv = Opts(Mode.SERVER, wire_server_dev=wire_server_dev).to_argv()
    job, (out, err) = _launch(pco, program, argv, None, path)
    with _tool.running(Server(pco, job, out, err)) as s:
        yield s
