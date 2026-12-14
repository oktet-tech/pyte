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


# -- running ----------------------------------------------------------------

import contextlib  # noqa: E402
import signal as signal_mod  # noqa: E402

from pyte.errors import TeError  # noqa: E402
from pyte.errors import TimeoutError as TeTimeoutError  # noqa: E402
from pyte.job import JobStatus, StatusKind  # noqa: E402
from pyte.testing import fake_shim  # noqa: E402,F401
from pyte.tools import packetdrill  # noqa: E402


class _Msg:
    def __init__(self, data):
        self.data = data


class _Filter:
    def __init__(self, text=""):
        self.text = text

    def read_all(self, timeout=None):
        return self.text

    def drain(self, timeout=0):
        text, self.text = self.text, ""
        return [_Msg(text)] if text else []


class _Chan:
    def __init__(self, text=""):
        self.text = text
        self.flt = None

    def attach_filter(self, name=None, readable=False, **kw):
        self.flt = _Filter(self.text)
        return self.flt


class _Job:
    """A fake job.  hang: runs until stopped.  ignore_term: SIGTERM does
    not end it (only SIGKILL).  exit_out: printed while exiting."""

    def __init__(self, status=JobStatus(StatusKind.EXITED, 0), out="",
                 err="", hang=False, ignore_term=False, exit_out="",
                 stop_fails=0, destroy_fails=0):
        self.status, self.hang = status, hang
        self.ignore_term, self.exit_out = ignore_term, exit_out
        self.stop_fails, self.destroy_fails = stop_fails, destroy_fails
        self.stdout, self.stderr = _Chan(out), _Chan(err)
        self.events = []
        self.signals = []
        self.waits = []

    def start(self):
        self.events.append("start")

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if self.hang:
            raise TeTimeoutError(1, "wait")
        return self.status

    def stop(self, timeout=None, signal=signal_mod.SIGTERM):
        self.events.append("stop")
        self.signals.append(signal)
        if self.stop_fails:
            self.stop_fails -= 1
            raise TeError(1, "stop")
        if signal == signal_mod.SIGKILL or not self.ignore_term:
            self.hang = False
            if self.exit_out and self.stdout.flt is not None:
                self.stdout.flt.text += self.exit_out

    def destroy(self, *a, **k):
        self.events.append("destroy")
        if self.destroy_fails:
            self.destroy_fails -= 1
            raise TeError(1, "destroy")


class _Done:
    def __init__(self, stdout):
        self.stdout = stdout


class _Pco:
    def __init__(self, job, ss=""):
        self.job_ = job
        self.calls = []
        self.ran = []
        self.ran_kw = []
        self.ran_silent = []
        self.silent = 0
        self.ss = ss

    @contextlib.contextmanager
    def silent_pass(self):
        self.silent += 1
        try:
            yield
        finally:
            self.silent -= 1

    def job(self, program, args=None, env=None, stdin=False, quiet=False):
        self.calls.append((program, args, env, quiet))
        return self.job_

    def run(self, program, args=None, **kw):
        self.ran.append((program, args))
        self.ran_kw.append(kw)
        self.ran_silent.append(self.silent)
        return _Done(self.ss)


_LOCAL = Opts(Mode.LOCAL, script="a.pkt", local_ip="192.0.2.1")


def test_run_plain_has_no_shell(fake_shim):  # noqa: F811
    pco = _Pco(_Job())
    with packetdrill.run(pco, _LOCAL) as p:
        assert p.wait().passed
    assert pco.calls == [("packetdrill", _LOCAL.to_argv(), None, True)]
    assert pco.job_.events[0] == "start" and pco.job_.events[-1] == "destroy"


def test_run_wraps_cwd(fake_shim):  # noqa: F811
    pco = _Pco(_Job())
    with packetdrill.run(pco, _LOCAL, cwd="/srv/pkt", program="/o/pd"):
        pass
    prog, args, env, _ = pco.calls[0]
    assert (prog, env) == ("sh", None)
    assert args == ["-c", 'cd "$1" && shift && exec "$@"', "sh",
                    "/srv/pkt", "/o/pd", *_LOCAL.to_argv()]


def test_run_wraps_path_in_the_shell_not_the_environment(
        fake_shim):  # noqa: F811
    pco = _Pco(_Job())
    with packetdrill.run(pco, _LOCAL, path="/opt/bin", cwd="/srv"):
        pass
    prog, args, env, _ = pco.calls[0]
    assert env is None and prog == "sh"
    assert args[:2] == ["-c", 'PATH="$1:$PATH"; export PATH; shift; '
                        'cd "$1" && shift && exec "$@"']
    assert args[3:6] == ["/opt/bin", "/srv", "packetdrill"]


def test_run_rejects_server_mode(fake_shim):  # noqa: F811
    with pytest.raises(ValueError, match="serve"):
        with packetdrill.run(_Pco(_Job()), Opts(Mode.SERVER)):
            pass


def test_wait_nonzero_exit_is_result(fake_shim):  # noqa: F811
    err = ("a.pkt:12: error handling packet: timing error\n"
           "script packet:  0.1 . 1:1(0) ack 1\n"
           "actual packet:  0.9 . 1:1(0) ack 1\n")
    job = _Job(JobStatus(StatusKind.EXITED, 1), out="hello\n", err=err)
    with packetdrill.run(_Pco(job), _LOCAL) as p:
        res = p.wait()
    assert not res.passed and res.kind is ErrorKind.TIMING
    assert res.line == 12 and res.actual_packet == "0.9 . 1:1(0) ack 1"
    assert res.raw == "hello\n" + err      # both channels, stdout first


def test_wait_signal_is_a_failure(fake_shim):  # noqa: F811
    job = _Job(JobStatus(StatusKind.SIGNALED, 11), err="Segmentation\n")
    with packetdrill.run(_Pco(job), _LOCAL) as p:
        assert not p.wait().passed


def test_wait_timeout_gives_timeout_kind(fake_shim):  # noqa: F811
    job = _Job(hang=True, out="partial\n")
    with packetdrill.run(_Pco(job), _LOCAL) as p:
        res = p.wait(timeout=5)
    assert (res.passed, res.kind, res.line) == (False, ErrorKind.TIMEOUT,
                                                None)
    assert "did not end within 5 s" in res.message
    assert res.raw == "partial\n"
    assert "stop" in job.events


def test_serve_argv(fake_shim):  # noqa: F811
    job = _Job()
    pco = _Pco(job)
    with packetdrill.serve(pco, wire_server_dev="eth1", path="/o/bin"):
        pass
    prog, args, env, quiet = pco.calls[0]
    assert (prog, env, quiet) == ("sh", None, True)
    assert args == ["-c", 'PATH="$1:$PATH"; export PATH; shift; exec "$@"',
                    "sh", "/o/bin", "packetdrill", "--ip_version=ipv4",
                    "--wire_server", "--wire_server_dev=eth1"]
    assert job.events[-2:] == ["stop", "destroy"]


def test_serve_listening_looks_at_ss(fake_shim):  # noqa: F811
    ss = ("State  Recv-Q Send-Q Local Address:Port\n"
          "LISTEN 0      5      0.0.0.0:8081  0.0.0.0:*\n")
    with packetdrill.serve(_Pco(_Job(hang=True), ss=ss),
                           wire_server_dev="eth1") as s:
        assert s.listening()
    pco = _Pco(_Job(hang=True), ss="LISTEN 0 5 0.0.0.0:80801 0.0.0.0:*\n")
    with packetdrill.serve(pco, wire_server_dev="eth1") as s:
        assert not s.listening()
    assert pco.ran == [("ss", ["-ltn"])]


def test_serve_output_collects_so_far(fake_shim):  # noqa: F811
    job = _Job(out="up\n", err="oops\n")
    with packetdrill.serve(_Pco(job), wire_server_dev="eth1") as s:
        assert s.output() == "up\noops\n"
        assert s.output() == "up\noops\n"     # kept, not lost on re-read
    assert s.output() == "up\noops\n"


def test_listening_is_quiet(fake_shim, monkeypatch):  # noqa: F811
    from pyte import log
    seen = []
    for name in ("ring", "info", "warn", "error", "verb"):
        if hasattr(log, name):
            monkeypatch.setattr(log, name, lambda m, *a, **k: seen.append(m))
    ss = "LISTEN 0 5 0.0.0.0:8081 0.0.0.0:*\n"
    for text in (ss, ""):
        pco = _Pco(_Job(hang=True), ss=text)
        with packetdrill.serve(pco, wire_server_dev="eth1") as s:
            seen.clear()
            assert s.listening() == bool(text)
            assert seen == []
        # An ordinary job under silent_pass: no "Running on" line, no
        # RPC rows; a call that fails is still warned by the job itself.
        assert pco.ran_kw == [{"log_level": None}]
        assert pco.ran_silent == [1]


def test_listening_false_when_job_exited(fake_shim):  # noqa: F811
    ss = "LISTEN 0 5 0.0.0.0:8081 0.0.0.0:*\n"
    pco = _Pco(_Job(JobStatus(StatusKind.EXITED, 1)), ss=ss)
    with packetdrill.serve(pco, wire_server_dev="eth1") as s:
        assert not s.alive()
        assert not s.listening()     # a stale listener is not ours
    pco = _Pco(_Job(hang=True), ss=ss)
    with packetdrill.serve(pco, wire_server_dev="eth1") as s:
        assert s.alive() and s.listening()


def test_empty_channel_not_logged(fake_shim, monkeypatch):  # noqa: F811
    from pyte import log
    seen = []
    monkeypatch.setattr(log, "ring", lambda msg: seen.append(msg))
    job = _Job(err="oops\n")
    with packetdrill.run(_Pco(job), _LOCAL) as p:
        p.wait()
    assert seen == ["packetdrill stderr:\noops\n"]
    seen.clear()
    with packetdrill.serve(_Pco(_Job(hang=True, out="up\n")),
                           wire_server_dev="eth1") as s:
        s.output()
    assert seen == ["packetdrill server stdout:\nup\n"]


def test_empty_path_is_no_path(fake_shim):  # noqa: F811
    pco = _Pco(_Job())
    with packetdrill.run(pco, _LOCAL, path=""):
        pass
    assert pco.calls[0][:2] == ("packetdrill", _LOCAL.to_argv())
    pco = _Pco(_Job())
    with packetdrill.run(pco, _LOCAL, path="", cwd="/srv"):
        pass
    assert "PATH" not in pco.calls[0][1][1]


def test_server_close_terminates_then_drains(fake_shim):  # noqa: F811
    job = _Job(hang=True, out="up\n", exit_out="Removing rules\n")
    with packetdrill.serve(_Pco(job), wire_server_dev="eth1") as s:
        pass
    assert job.signals == [signal_mod.SIGTERM]
    assert job.events[-2:] == ["stop", "destroy"]
    assert s.output() == "up\nRemoving rules\n"


def test_server_close_kills_what_ignores_term(fake_shim):  # noqa: F811
    job = _Job(hang=True, ignore_term=True, exit_out="bye\n")
    with packetdrill.serve(_Pco(job), wire_server_dev="eth1") as s:
        pass
    assert job.signals == [signal_mod.SIGTERM, signal_mod.SIGKILL]
    assert s.output() == "bye\n"
    assert all(t is not None and t <= 10 for t in job.waits if t != 0)


def test_server_close_is_retryable(fake_shim):  # noqa: F811
    job = _Job(hang=True, destroy_fails=1, exit_out="bye\n")
    cm = packetdrill.serve(_Pco(job), wire_server_dev="eth1")
    s = cm.__enter__()
    with pytest.raises(TeError):
        s.close()
    s.close()           # the second call finishes the destroy
    assert job.events.count("destroy") == 2
    assert job.signals == [signal_mod.SIGTERM]     # not stopped twice
    assert s.output() == "bye\n"
    s.close()           # and now it is a no-op
    assert job.events.count("destroy") == 2
    cm.__exit__(None, None, None)


def test_empty_cwd_is_no_cwd(fake_shim):  # noqa: F811
    pco = _Pco(_Job())
    with packetdrill.run(pco, _LOCAL, cwd=""):
        pass
    assert pco.calls[0][:2] == ("packetdrill", _LOCAL.to_argv())
