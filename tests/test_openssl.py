# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Konstantin Ushakov
"""pyte.tools.openssl unit tests (offline: argv build, output parse)."""
import subprocess
import sys
from pathlib import Path

import pytest

from pyte.errors import OpensslError
from pyte.errors import TimeoutError as TeTimeoutError
from pyte.job import JobStatus, StatusKind
from pyte.testing import fake_shim  # noqa: F401
from pyte.tools import openssl
from pyte.tools._tlsresult import ClientResult
from pyte.tools.openssl import ClientOpts, ServerOpts

DATA = Path(__file__).parent / "data"


def _fixture(name: str) -> str:
    return (DATA / name).read_text()


def test_client_argv_default():
    assert ClientOpts(host="192.0.2.1").argv() == [
        "s_client", "-connect", "192.0.2.1:443", "-noservername"]


def test_client_argv_full():
    argv = ClientOpts(host="192.0.2.1", port=8443, bind="192.0.2.9",
                      servername="a.example", alpn=("h2", "http/1.1"),
                      version="1.2", ciphers="ECDHE-RSA-AES128-SHA",
                      groups="P-384", sigalgs="rsa_pss_rsae_sha256",
                      seclevel=0).argv()
    assert argv == ["s_client", "-connect", "192.0.2.1:8443",
                    "-bind", "192.0.2.9", "-servername", "a.example",
                    "-alpn", "h2,http/1.1", "-tls1_2",
                    "-cipher", "ECDHE-RSA-AES128-SHA:@SECLEVEL=0",
                    "-groups", "P-384", "-sigalgs", "rsa_pss_rsae_sha256"]


def test_client_argv_seclevel_alone():
    assert ClientOpts(host="h", version="1.0", seclevel=0).argv()[-3:] == [
        "-tls1", "-cipher", "DEFAULT:@SECLEVEL=0"]


def test_client_argv_ciphersuites():
    argv = ClientOpts(host="h", ciphersuites="TLS_AES_128_GCM_SHA256").argv()
    assert argv[-2:] == ["-ciphersuites", "TLS_AES_128_GCM_SHA256"]


def test_client_argv_own_certificate():
    argv = ClientOpts(host="h", cert="/t/c.crt", key="/t/c.key",
                      version="1.3").argv()
    assert argv[-5:] == ["-cert", "/t/c.crt", "-key", "/t/c.key", "-tls1_3"]


@pytest.mark.parametrize("half", [{"cert": "/t/c.crt"}, {"key": "/t/c.key"}])
def test_client_argv_rejects_a_certificate_without_its_key(half):
    with pytest.raises(ValueError, match="together"):
        ClientOpts(host="h", **half).argv()


def test_client_argv_rejects_unknown_version():
    with pytest.raises(ValueError, match="version"):
        ClientOpts(host="h", version="1.4").argv()


def test_server_argv():
    assert ServerOpts(host="0.0.0.0", cert="/t/c.pem", key="/t/k.pem",
                      max_version="1.2", groups="P-384").argv() == [
        "s_server", "-accept", "0.0.0.0:443", "-cert", "/t/c.pem",
        "-key", "/t/k.pem", "-www", "-no_tls1_3", "-groups", "P-384"]


def test_server_argv_demands_a_client_certificate():
    argv = ServerOpts(host="h", cert="c", key="k", client_ca="/t/c.crt",
                      version="1.3").argv()
    assert argv[argv.index("-www") + 1:] == [
        "-Verify", "1", "-CAfile", "/t/c.crt", "-tls1_3"]


def test_server_argv_rejects_unknown_max_version():
    with pytest.raises(ValueError, match="max_version"):
        ServerOpts(host="h", cert="c", key="k", max_version="1.1").argv()


@pytest.mark.parametrize(("key_type", "newkey"), [
    ("ecdsa-p256", ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256"]),
    ("ecdsa-p384", ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-384"]),
    ("rsa2048", ["-newkey", "rsa:2048"]),
    ("rsa4096", ["-newkey", "rsa:4096"]),
    ("rsa-pss", ["-newkey", "rsa-pss", "-pkeyopt", "rsa_keygen_bits:2048"]),
    ("ed25519", ["-newkey", "ed25519"])])
def test_selfsigned_argv(key_type, newkey):
    argv = openssl._selfsigned_argv("/t", key_type, "a.example")
    # No -quiet: it is OpenSSL 3.5's option alone -- 3.0 refuses it
    # ("Unknown option or message digest: quiet") -- and the job that
    # runs req is quiet already, so the key's progress dots (a thousand
    # lines of the log for an RSA key, host test) are not logged.
    assert argv[:2] == ["req", "-x509"]
    assert "-quiet" not in argv
    assert argv[2:2 + len(newkey)] == newkey
    assert argv[-9:] == ["-subj", "/CN=a.example", "-days", "2", "-nodes",
                         "-keyout", f"/t/{key_type}.key",
                         "-out", f"/t/{key_type}.crt"]


def test_selfsigned_argv_names_the_files():
    argv = openssl._selfsigned_argv("/t", "rsa2048", "a.example", "client")
    assert argv[-4:] == ["-keyout", "/t/client.key", "-out", "/t/client.crt"]


def test_selfsigned_argv_rejects_unknown_key_type():
    with pytest.raises(ValueError, match="key type"):
        openssl._selfsigned_argv("/t", "dsa", "a.example")


def test_parse_tls13_fixture():
    res = openssl._parse(_fixture("openssl_sclient_tls13.txt"), rc=0)
    assert res.completed and res.version == "TLSv1.3"
    assert res.cipher == "TLS_AES_256_GCM_SHA384"  # the fixture's own
    assert res.peer_cert[:1] == b"\x30" and res.response.startswith(b"HTTP/1.0 200")


def test_parse_tls12_fixture():
    res = openssl._parse(_fixture("openssl_sclient_tls12.txt"), rc=0)
    assert res.completed and res.version == "TLSv1.2"
    assert res.cipher == "ECDHE-ECDSA-AES256-GCM-SHA384"


def test_parse_response_is_the_page_only():
    res = openssl._parse(_fixture("openssl_sclient_tls12.txt"), rc=0)
    assert res.response.rstrip().endswith(b"</HTML>")


def test_parse_tls13_response_is_the_servers_bytes_only():
    res = openssl._parse(_fixture("openssl_sclient_tls13.txt"), rc=0)
    assert res.response.startswith(b"HTTP/1.0 200")
    assert res.response.rstrip().endswith(b"</HTML>")
    assert b"Post-Handshake" not in res.response
    assert b"read R BLOCK" not in res.response
    assert b"closed" not in res.response.rsplit(b"</HTML>", 1)[1]


def test_parse_keeps_body_lines_that_only_start_like_chatter():
    text = ("New, TLSv1.3, Cipher is TLS_AES_256_GCM_SHA384\n---\n"
            "HTTP/1.0 200 ok\n\na\nclosed connection\n"
            "read R BLOCK x\nb\n"
            "read R BLOCK\nclosed\n"
            "--- stderr ---\n")
    res = openssl._parse(text, rc=0)
    assert res.response == (b"HTTP/1.0 200 ok\n\na\nclosed connection\n"
                            b"read R BLOCK x\nb\n")


def test_wait_failed_handshake_is_a_result():
    res = openssl._parse(_fixture("openssl_sclient_refused.txt"), rc=1)
    assert not res.completed and res.peer_cert is None and res.rc == 1
    assert res.stderr_tail


def test_parse_tolerates_missing_fields():
    res = openssl._parse("garbage\nmore garbage\n", rc=0)
    assert res == ClientResult(completed=False, peer_cert=None, version=None,
                               cipher=None, response=b"", rc=0,
                               stderr_tail="")


# -- handle and run() -------------------------------------------------------

class _Raw:
    def __init__(self, raw):
        self.raw = raw


class _Filter:
    """A readable filter: all its text at once (``read_all``), or what
    is ``queued`` now (``drain``, counted in ``drains``)."""

    def __init__(self, text=""):
        self.text = text
        self.queued = [text.encode()] if text else []
        self.drains = 0

    def read_all(self, timeout=None):
        return self.text

    def drain(self, timeout=0):
        self.drains += 1
        out, self.queued = self.queued, []
        return [_Raw(raw) for raw in out]


class _Stdin:
    def __init__(self, events=None):
        self.sent = []
        self.closed = False
        self.events = [] if events is None else events
        #: A job whose input must not be closed while it lives (a
        #: server's: TE's job manager frees a closed input channel and
        #: writes into it when the job is destroyed).
        self.job = None

    def send(self, data):
        self.sent.append(data)
        self.events.append(("send", data))

    def close(self):
        if self.job is not None and not self.job.destroyed:
            raise AssertionError("The input of a live job was closed")
        self.closed = True
        self.events.append(("close",))


class _Message:
    def __init__(self, eos):
        self.eos = eos


class _Ready:
    """A filter of a line the tool prints: the one once its handshake
    is over (``job.ready``), or the end of the server's answer
    (``job.answered``).  It passes the line (``"over"``), the output
    ends first (``"ended"``), or nothing comes in time (``"never"``)."""

    def __init__(self, job, regex, name):
        self.job, self.regex, self.name = job, regex, name

    def receive(self, timeout=None):
        answer = self.name.endswith("_answered")
        mode = self.job.answered if answer else self.job.ready
        self.job.events.append(("answered" if answer else "ready", timeout))
        if mode == "never":
            raise TeTimeoutError(1, "nothing came")
        return _Message(eos=mode == "ended")


class _Job:
    def __init__(self, status=None, text="", ready="over", answered="over"):
        self.status = status or JobStatus(StatusKind.EXITED, 0)
        self.events = []
        self.ready = ready
        self.answered = answered
        self.waits = []
        self.stdin = _Stdin(self.events)
        self.stdout = _Chan(text, self)
        self.stderr = _Chan("")
        self.started = False
        self.destroyed = False

    def start(self):
        self.started = True

    def wait(self, timeout=None):
        self.waits.append(timeout)
        self.events.append(("wait", timeout))
        return self.status

    def stop(self, timeout=10.0, signal="SIGTERM"):
        pass

    def destroy(self, timeout=10.0):
        self.destroyed = True


class _Chan(_Filter):
    def __init__(self, text="", job=None):
        super().__init__(text)
        self.job = job
        self.ready = []
        self.plain = []

    def attach_filter(self, name=None, readable=False, regex=None, **kw):
        if regex is None:
            self.plain.append(_Filter(self.text))
            return self.plain[-1]
        self.ready.append(_Ready(self.job, regex, name))
        return self.ready[-1]


def _no_waits(events):
    return [e for e in events if e[0] != "wait"]


class _Pco:
    def __init__(self, job):
        self.the_job = job
        self.calls = []

    def job(self, program, args=None, env=None, quiet=False):
        self.calls.append((program, args, quiet))
        if "s_server" in (args or []):
            # A server's input is never closed while its job lives.
            self.the_job.stdin.job = self.the_job
        return self.the_job


def test_run_sends_the_request_and_waits(fake_shim):  # noqa: F811
    job = _Job(text=_fixture("openssl_sclient_tls13.txt").split(
        "--- stderr ---")[0])
    pco = _Pco(job)
    with openssl.run(pco, ClientOpts(host="h", port=4433)) as c:
        res = c.wait()
    # A quiet job of its own, no shell around it, its stdout
    # line-buffered: its own lines are never split by the server's
    # bytes, which it writes unbuffered.
    assert pco.calls == [("stdbuf", ["-oL", "openssl",
                                     *ClientOpts(host="h", port=4433).argv()],
                          True)]
    assert job.started and job.destroyed
    assert job.stdin.sent == [b"GET / HTTP/1.0\r\n\r\n"]
    assert res.completed and res.rc == 0 and res.version == "TLSv1.3"


def test_run_refused_exit_is_a_result(fake_shim):  # noqa: F811
    job = _Job(JobStatus(StatusKind.EXITED, 1))
    job.stderr = _Chan("connect:errno=111\n")
    with openssl.run(_Pco(job), ClientOpts(host="h")) as c:
        res = c.wait()
    assert not res.completed and res.rc == 1
    assert res.stderr_tail == "connect:errno=111"


def test_run_client_killed_by_a_signal_gives_its_number(fake_shim):  # noqa: F811
    """No shell maps the status: a client a signal killed (not our own
    stop at the time limit) reads 128 and the signal's number."""
    job = _Job(JobStatus(StatusKind.SIGNALED, 9))
    with openssl.run(_Pco(job), ClientOpts(host="h")) as c:
        assert c.wait().rc == 137
    said = " ".join(fake_shim.texts(fake_shim.TE_LL_RING))
    assert "openssl s_client was killed by signal 9" in said


def test_run_says_a_status_that_is_not_zero(fake_shim):  # noqa: F811
    job = _Job(JobStatus(StatusKind.EXITED, 1))
    with openssl.run(_Pco(job), ClientOpts(host="h")) as c:
        c.wait()
    said = fake_shim.texts(fake_shim.TE_LL_RING)
    assert "openssl s_client exited with status 1" in said
    job = _Job()
    fake_shim.logs.clear()
    with openssl.run(_Pco(job), ClientOpts(host="h")) as c:
        c.wait()
    assert not [t for t in fake_shim.texts(fake_shim.TE_LL_RING)
                if "exited" in t]


_END = r"^</pre></BODY></HTML>"


def test_run_ends_the_session_once_the_answer_is_in(fake_shim):  # noqa: F811
    """A far end that keeps the session open after its answer (an
    inspecting box) no longer holds the client to its time limit: once
    the answer's end is in the output, the client's input is closed and
    it ends the session itself."""
    job = _Job(text=_fixture("openssl_sclient_tls13.txt").split(
        "--- stderr ---")[0])
    opts = ClientOpts(host="h", end=_END)
    with openssl.run(_Pco(job), opts) as c:
        res = c.wait()
    assert job.events[:4] == [("send", b"GET / HTTP/1.0\r\n\r\n"),
                              ("answered", 15.0), ("close",),
                              ("wait", pytest.approx(15.0, abs=1.0))]
    assert job.stdout.ready[0].regex == _END and job.stdin.closed
    assert res.completed and res.rc == 0


@pytest.mark.parametrize("answered", ["never", "ended"])
def test_run_with_no_answer_end_keeps_the_input_open(answered,
                                                     fake_shim):  # noqa: F811
    """No end of an answer in the time limit (the job is then stopped
    as before), or an output that ended first: the input stays."""
    job = _Job(JobStatus(StatusKind.EXITED, 1), answered=answered)
    with openssl.run(_Pco(job), ClientOpts(host="h", end=_END)) as c:
        c.wait()
    assert not job.stdin.closed


def test_run_without_an_answer_end_attaches_no_filter_for_it(
        fake_shim):  # noqa: F811
    job = _Job()
    with openssl.run(_Pco(job), ClientOpts(host="h")) as c:
        c.wait()
    assert job.stdout.ready == [] and not job.stdin.closed


class _RunResult:
    def __init__(self, ok, stderr="", stdout=""):
        self.ok = ok
        self.status = JobStatus(StatusKind.EXITED, 0 if ok else 1)
        self.stderr = stderr
        self.stdout = stdout


def test_selfsigned_returns_the_paths(monkeypatch, fake_shim):  # noqa: F811
    """A quiet job: its command line said once, nothing logged of its
    RPCs or, while it succeeds, of its output."""
    seen = []
    monkeypatch.setattr("pyte.job.run", lambda pco, prog, argv, **kw: (
        seen.append((prog, argv, kw)) or _RunResult(True, "-----\n")))
    assert openssl.selfsigned(object(), "/t", "ed25519", "a.example") == (
        "/t/ed25519.crt", "/t/ed25519.key")
    assert seen[0][0] == "openssl"
    assert seen[0][2] == {"quiet": True, "log_level": None}
    assert fake_shim.texts(fake_shim.TE_LL_RING) == []


def test_selfsigned_returns_the_named_paths(monkeypatch, fake_shim):  # noqa: F811
    monkeypatch.setattr("pyte.job.run",
                        lambda pco, prog, argv, **kw: _RunResult(True))
    assert openssl.selfsigned(object(), "/t", "rsa2048", "a.example",
                              "client") == ("/t/client.crt", "/t/client.key")


def test_selfsigned_failure_raises(monkeypatch, fake_shim):  # noqa: F811
    """A failure is worth reading: each stream that is not empty is
    logged whole, in one message."""
    monkeypatch.setattr("pyte.job.run", lambda pco, prog, argv, **kw:
                        _RunResult(False, "no such directory\nreq failed\n"))
    with pytest.raises(OpensslError, match="no such directory"):
        openssl.selfsigned(object(), "/nope", "rsa2048", "a.example")
    assert fake_shim.texts(fake_shim.TE_LL_RING) == [
        "openssl req stderr:\nno such directory\nreq failed\n"]


def test_wait_silent_on_a_refused_run_does_not_raise(fake_shim):  # noqa: F811
    job = _Job(JobStatus(StatusKind.EXITED, 1))
    with openssl.run(_Pco(job), ClientOpts(host="h")) as c:
        c.wait_silent()


class _HungJob(_Job):
    """A client that never exits on its own."""

    def __init__(self, text):
        super().__init__(text=text)
        self.stopped = False
        self.stop_calls = 0

    def wait(self, timeout=None):
        if timeout == 0 and self.stopped:
            return JobStatus(StatusKind.SIGNALED, 15)
        raise TeTimeoutError(1, "still running")

    def stop(self, timeout=10.0, signal="SIGTERM"):
        self.stopped = True
        self.stop_calls += 1


def test_run_client_outliving_the_timeout_is_a_result(fake_shim):  # noqa: F811
    job = _HungJob(_fixture("openssl_sclient_tls13.txt").split("--- stderr ---")[0])
    with openssl.run(_Pco(job), ClientOpts(host="h")) as c:
        res = c.wait(timeout=0.1)
    assert job.stopped
    assert res.completed and res.rc is None and res.version == "TLSv1.3"
    assert res.response.startswith(b"HTTP/1.0 200")


class _HungRecordingJob(_HungJob):
    """A hung client whose waits are recorded."""

    def wait(self, timeout=None):
        self.waits.append(timeout)
        return super().wait(timeout)


def test_run_with_no_answer_end_in_its_time_limit_is_stopped_at_once(
        fake_shim):  # noqa: F811
    """The wait for the answer's end took the whole time limit: the
    client is looked at once, not given another second, and stopped --
    a session nobody ends takes its time limit, not one more second."""
    job = _HungRecordingJob("")
    job.answered = "never"
    with openssl.run(_Pco(job), ClientOpts(host="h", end=_END)) as c:
        res = c.wait(timeout=5.0)
    assert job.waits[0] == 0 and job.stopped and res.rc is None
    assert not job.stdin.closed


def test_wait_silent_ends_the_session_once_the_answer_is_in(
        fake_shim):  # noqa: F811
    """wait_silent() closes the input once the answer's end is in, as
    wait() does."""
    job = _Job()
    with openssl.run(_Pco(job), ClientOpts(host="h", end=_END)) as c:
        c.wait_silent()
    assert job.stdin.closed
    assert job.events.index(("close",)) < len(job.events) - 1


def test_wait_silent_on_a_client_outliving_the_timeout(fake_shim):  # noqa: F811
    job = _HungJob("")
    with openssl.run(_Pco(job), ClientOpts(host="h")) as c:
        c.wait_silent(timeout=0.1)
    assert job.stopped and job.stop_calls == 1


def test_server_runs_quietly_and_is_ready_once_it_listens(monkeypatch):
    """No shell around it: stopped with SIGTERM it dies of it, which the
    agent says in one line (no warning).  No fixed delay: it is ready
    once it prints the line it prints when it listens."""
    import re
    import signal
    seen = {}

    @openssl.contextmanager
    def fake_serve(pco, program, argv, **kw):
        seen.update(program=program, argv=argv, kw=kw)
        yield openssl.Endpoint(kw["host"], kw["port"])

    monkeypatch.setattr(openssl, "serve", fake_serve)
    opts = ServerOpts(host="0.0.0.0", cert="/t/c.pem", key="/t/k.pem")
    with openssl.server(None, opts) as ep:
        assert ep.port == 443
    assert seen["program"] == "openssl"
    assert seen["argv"] == opts.argv()
    assert seen["kw"]["term"] == signal.SIGTERM
    assert seen["kw"]["quiet"] is True
    # Its stderr is a warning by default; it is checked for having
    # started, an ended one raising OpensslError.
    assert seen["kw"]["log_level"] == "WARN"
    assert seen["kw"]["ended_error"] is OpensslError
    # s_server's own line once it listens (stdout, host test).
    assert re.search(seen["kw"]["ready"], "Using default temp DH "
                     "parameters\nACCEPT\n", re.MULTILINE)
    with openssl.server(None, opts, log_level="RING", ready_timeout=2.0):
        pass
    assert (seen["kw"]["log_level"], seen["kw"]["ready_timeout"]) == (
        "RING", 2.0)


def test_server_error_carries_the_stderr_tail():
    assert OpensslError("boom").stderr_tail == ""


# -- options for TLS feature coverage ---------------------------------------

@pytest.mark.parametrize(("opts", "tail"), [
    ({"fallback_scsv": True}, ["-fallback_scsv"]),
    ({"status": True}, ["-status"]),
    ({"no_ems": True}, ["-no_ems"]),
    ({"sess_out": "/t/s"}, ["-sess_out", "/t/s"]),
    ({"sess_in": "/t/s"}, ["-sess_in", "/t/s"]),
    ({"sess_in": "/t/s", "early_data": "/t/e"},
     ["-sess_in", "/t/s", "-early_data", "/t/e"])])
def test_client_argv_feature_options(opts, tail):
    argv = ClientOpts(host="h", **opts).argv()
    assert argv[-len(tail):] == tail and "-ign_eof" not in argv


@pytest.mark.parametrize(("opts", "tail"), [
    ({"alpn": ("h2", "http/1.1")}, ["-alpn", "h2,http/1.1"]),
    ({"early_data": True}, ["-early_data"]),
    ({"client_renegotiation": True}, ["-client_renegotiation"]),
    ({"status_file": "/t/r.der"}, ["-status_file", "/t/r.der"])])
def test_server_argv_feature_options(opts, tail):
    argv = ServerOpts(host="h", cert="c", key="k", **opts).argv()
    assert argv[-len(tail):] == tail


def test_client_commands_run_without_ign_eof():
    opts = ClientOpts(host="h", commands=("key_update",))
    assert "-ign_eof" not in opts.argv()
    assert opts.command_writes() == (b"K\n",)
    assert ClientOpts(host="h", commands=("renegotiate",)
                      ).command_writes() == (b"R\n",)


def test_an_unknown_command_is_refused():
    with pytest.raises(ValueError, match="rekey"):
        ClientOpts(host="h", commands=("rekey",)).argv()


def test_run_writes_each_command_then_the_request(monkeypatch,
                                                  fake_shim):  # noqa: F811
    """s_client reads its input once its handshake is over, and a command
    and the request in one read lose the request (seen on host test with
    a handshake held two seconds): the first command waits for the line
    s_client prints then, each goes a pause before what follows."""
    job = _Job(text=_fixture("openssl_sclient_tls13.txt").split(
        "--- stderr ---")[0])
    monkeypatch.setattr("pyte.tools._tlsresult.time.sleep",
                        lambda s: job.events.append(("pause", s)))
    opts = ClientOpts(host="h", commands=("key_update", "renegotiate"))
    with openssl.run(_Pco(job), opts) as c:
        c.wait()
    assert _no_waits(job.events) == [
        ("ready", 15.0), ("send", b"K\n"), ("pause", 1.0), ("send", b"R\n"),
        ("pause", 1.0), ("send", b"GET / HTTP/1.0\r\n\r\n")]


def test_run_waits_for_the_summary_line_of_the_handshake(fake_shim):  # noqa: F811
    """The line waited for is the summary's first, which s_client prints
    once its handshake is over and before it reads its input: nothing of
    the real output before it matches."""
    import re
    text = _fixture("openssl_sclient_tls13.txt")
    job = _Job(text=text.split("--- stderr ---")[0])
    with openssl.run(_Pco(job), ClientOpts(host="h", commands=("key_update",))):
        pass
    ready, = job.stdout.ready
    first = re.search(ready.regex, text, re.MULTILINE)
    assert text[first.start():].startswith("New, TLSv1.3, Cipher is ")


@pytest.mark.parametrize("ready", ["never", "ended"])
def test_run_writes_nothing_to_a_client_not_past_its_handshake(
        ready, monkeypatch, fake_shim):  # noqa: F811
    """No line in the time limit, or an output that ended first: nothing
    more is written, and the run keeps the time limit it started with."""
    clock = [100.0, 114.5]
    monkeypatch.setattr("pyte.tools._tlsresult.time.monotonic",
                        lambda: clock.pop(0) if len(clock) > 1 else clock[0])
    job = _Job(JobStatus(StatusKind.EXITED, 1), ready=ready)
    opts = ClientOpts(host="h", commands=("key_update",))
    with openssl.run(_Pco(job), opts) as c:
        res = c.wait()
    assert _no_waits(job.events) == [("ready", 15.0)]
    assert job.stdin.sent == []
    assert job.waits[0] == 1.0
    assert not res.completed
    said = " ".join(fake_shim.texts(fake_shim.TE_LL_RING))
    assert "No command was sent to openssl s_client" in said


def test_run_without_commands_writes_the_request_at_once(fake_shim):  # noqa: F811
    job = _Job(text=_fixture("openssl_sclient_tls13.txt").split(
        "--- stderr ---")[0], ready="never")
    with openssl.run(_Pco(job), ClientOpts(host="h")) as c:
        c.wait()
    assert _no_waits(job.events) == [("send", b"GET / HTTP/1.0\r\n\r\n")]
    assert job.stdout.ready == [] and job.waits[0] == 15.0


_RULE = "---\n"
_PAGE = ("HTTP/1.0 200 ok\n\n<pre>\nNew, TLSv1.2, Cipher is X\n"
         "Reused, TLSv1.3, Cipher is Y\nALPN protocol: nope\n")


def _summary(first, *lines):
    return ("CONNECTED(00000003)\n" + _RULE + first + "\n"
            "Protocol: TLSv1.3\n" + "".join(f"{x}\n" for x in lines)
            + "Verify return code: 21 (unable to verify)\n" + _RULE)


def _out(summary, err=""):
    return summary + _PAGE + "--- stderr ---\n" + err


def test_parse_alpn_chosen():
    res = openssl._parse(_out(_summary(
        "New, TLSv1.2, Cipher is ECDHE-RSA-AES256-GCM-SHA384",
        "ALPN protocol: h2")), rc=0)
    assert res.alpn == "h2" and res.reused is False


def test_parse_no_alpn_negotiated():
    res = openssl._parse(_out(_summary(
        "New, TLSv1.2, Cipher is ECDHE-RSA-AES256-GCM-SHA384",
        "No ALPN negotiated")), rc=0)
    assert res.alpn is None


def test_parse_reused_session_and_the_page_repeating_the_line():
    res = openssl._parse(_out(_summary(
        "Reused, TLSv1.3, Cipher is TLS_AES_256_GCM_SHA384")), rc=0)
    assert res.reused is True
    assert res.version == "TLSv1.3" and res.cipher == "TLS_AES_256_GCM_SHA384"


@pytest.mark.parametrize("word", ["accepted", "rejected"])
def test_parse_early_data(word):
    res = openssl._parse(_out(_summary(
        "Reused, TLSv1.3, Cipher is TLS_AES_256_GCM_SHA384",
        f"Early data was {word}")), rc=0)
    assert res.early_data == word


def test_parse_early_data_not_sent_is_none():
    res = openssl._parse(_out(_summary(
        "New, TLSv1.3, Cipher is TLS_AES_256_GCM_SHA384",
        "Early data was not sent")), rc=0)
    assert res.early_data is None


def test_parse_ignores_a_long_ticket_dump_before_the_lines():
    dump = ("Post-Handshake New Session Ticket arrived:\nSSL-Session:\n"
            + "".join(f"    Key {i}: {'ab' * 40}\n" for i in range(60)))
    summary = _summary("Reused, TLSv1.3, Cipher is TLS_AES_256_GCM_SHA384",
                       "ALPN protocol: h2", "Early data was accepted")
    res = openssl._parse(_out(
        "CONNECTED(00000003)\n" + dump.replace("SSL-Session:", "x:")
        + summary[len("CONNECTED(00000003)\n"):]), rc=0)
    assert (res.alpn, res.reused, res.early_data) == ("h2", True, "accepted")


def test_parse_takes_the_server_s_certificate_past_a_stapled_status():
    """With -status, s_client prints the stapled response first, and the
    responder's certificate in it (host test): the leaf is still the
    server's."""
    res = openssl._parse(_fixture("openssl_sclient_stapled.txt"), rc=0)
    assert b"ssl-insp.napts.tests.local" in res.peer_cert
    assert res.stapled is True and res.completed


def test_parse_a_session_with_a_client_certificate_line_buffered():
    """Line-buffered, as it is run, s_client prints each ticket whole
    and before the page (host test, an RSA client certificate): the
    response is the page alone."""
    res = openssl._parse(_fixture("openssl_sclient_client_cert.txt"), rc=0)
    assert res.completed
    assert res.response.startswith(b"HTTP/1.0 200 ok")
    assert res.response.rstrip().endswith(b"</HTML>")
    assert b"Post-Handshake" not in res.response
    assert b"read R BLOCK" not in res.response


def test_parse_ends_on_a_ticket_the_page_split():
    """Fully buffered, s_client's stdout splits a ticket's dump with the
    page when the tickets outgrow its buffer (host test, an RSA client
    certificate): the parse still ends."""
    code = ("import sys\nfrom pyte.tools import openssl\n"
            "openssl._parse(open(sys.argv[1]).read(), 0)\n")
    src = Path(openssl.__file__).parents[2]
    subprocess.run([sys.executable, "-c", code,
                    str(DATA / "openssl_sclient_ticket_split.txt")],
                   env={"PYTHONPATH": str(src)}, check=True, timeout=20)


def test_parse_stapled_response():
    ocsp = ("OCSP response: \n======\nOCSP Response Data:\n"
            "    OCSP Response Status: successful (0x0)\n"
            "    Cert Status: good\n======\n")
    res = openssl._parse(_out(ocsp + _summary(
        "New, TLSv1.2, Cipher is ECDHE-RSA-AES256-GCM-SHA384")), rc=0)
    assert res.stapled is True


def test_parse_no_staple_sent():
    res = openssl._parse(_out("OCSP response: no response sent\n" + _summary(
        "New, TLSv1.2, Cipher is ECDHE-RSA-AES256-GCM-SHA384")), rc=0)
    assert res.stapled is False


def test_parse_status_not_asked_is_none():
    res = openssl._parse(_out(_summary(
        "New, TLSv1.2, Cipher is ECDHE-RSA-AES256-GCM-SHA384")), rc=0)
    assert res.stapled is None and res.acted == ()


def test_parse_acted_from_stderr():
    res = openssl._parse(_out(_summary(
        "New, TLSv1.3, Cipher is TLS_AES_256_GCM_SHA384"),
        "Connecting to 127.0.0.1\nKEYUPDATE\n"), rc=0)
    assert res.acted == ("key_update",)
    res = openssl._parse(_out(_summary(
        "New, TLSv1.2, Cipher is X"), "RENEGOTIATING\nverify error:x\n"),
        rc=0)
    assert res.acted == ("renegotiate",)


def test_parse_a_refused_session_has_no_reused():
    res = openssl._parse(_out(_summary("New, (NONE), Cipher is (NONE)")),
                         rc=1)
    assert res.reused is None and res.alpn is None


def test_stapled_steps():
    steps = openssl._stapled_steps("/t", "rsa2048", "a.example")
    assert [s[0] for s in steps] == ["openssl"] * 4
    assert [s[1][0] for s in steps] == ["req", "req", "x509", "ocsp"]
    # No -quiet in either req: OpenSSL 3.0 refuses it (3.5's alone).
    assert [s[1][1] for s in steps[:2]] == ["-x509", "-new"]
    csr = steps[1][1]
    assert csr[csr.index("-newkey") + 1] == "rsa:2048"
    assert "subjectAltName=DNS:a.example" in csr
    ocsp = steps[3][1]
    assert ocsp[ocsp.index("-index") + 1] == "/t/stapled-ca.index"
    assert ocsp[ocsp.index("-respout") + 1] == "/t/stapled-rsa2048.der"
    assert ocsp[ocsp.index("-cert") + 1] == "/t/stapled-rsa2048.crt"


def test_stapled_steps_an_address_makes_an_ip_name():
    steps = openssl._stapled_steps("/t", "ecdsa-p256", "192.0.2.1")
    assert "subjectAltName=IP:192.0.2.1" in steps[1][1]


def test_stapled_steps_reject_unknown_key_type():
    with pytest.raises(ValueError, match="dsa"):
        openssl._stapled_steps("/t", "dsa", "a.example")


def test_stapled_index_line():
    """The CA's index of the certificate it issued: written by a file
    RPC, never a shell job."""
    from datetime import UTC, datetime
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    assert openssl._stapled_index("/t", "a.example", now) == (
        "/t/stapled-ca.index",
        b"V\t261212120000Z\t\t1234\tunknown\t/CN=a.example\n")


class _FilePco:
    def __init__(self, events):
        self.events = events

    def file_put(self, path, data):
        self.events.append(("file_put", path))


def test_stapled_returns_the_paths(monkeypatch, fake_shim):  # noqa: F811
    seen = []
    monkeypatch.setattr("pyte.job.run", lambda pco, prog, argv, **kw: (
        seen.append((prog, kw)) or _RunResult(True)))
    assert openssl.stapled(_FilePco(seen), "/t", "rsa2048", "a.example") == (
        "/t/stapled-rsa2048.crt", "/t/stapled-rsa2048.key",
        "/t/stapled-rsa2048.der")
    quiet = ("openssl", {"quiet": True, "log_level": None})
    assert seen == [("file_put", "/t/stapled-ca.index"), *[quiet] * 4]


def test_stapled_failure_raises(monkeypatch, fake_shim):  # noqa: F811
    monkeypatch.setattr("pyte.job.run", lambda pco, prog, argv, **kw:
                        _RunResult(False, "boom"))
    with pytest.raises(OpensslError, match="boom"):
        openssl.stapled(_FilePco([]), "/t", "rsa2048", "a.example")


# -- hold: a client that keeps its request until told ------------------------


def test_hold_writes_nothing_at_launch(fake_shim):  # noqa: F811
    job = _Job(text=_fixture("openssl_sclient_tls13.txt").split("--- stderr ---")[0])
    with openssl.run(_Pco(job), ClientOpts(host="h", hold=True)):
        pass
    assert job.stdin.sent == []
    assert [e for e in job.events if e[0] == "send"] == []


def test_release_writes_the_request_once(fake_shim):  # noqa: F811
    job = _Job(text=_fixture("openssl_sclient_tls13.txt").split("--- stderr ---")[0])
    with openssl.run(_Pco(job), ClientOpts(host="h", hold=True)) as c:
        c.release()
        assert job.stdin.sent == [b"GET / HTTP/1.0\r\n\r\n"]
        with pytest.raises(RuntimeError, match="released"):
            c.release()
        assert c.wait().completed
    assert job.stdin.sent == [b"GET / HTTP/1.0\r\n\r\n"]


def test_release_writes_commands_then_the_request(monkeypatch,
                                                  fake_shim):  # noqa: F811
    job = _Job(text=_fixture("openssl_sclient_tls13.txt").split("--- stderr ---")[0])
    monkeypatch.setattr("pyte.tools._tlsresult.time.sleep",
                        lambda s: job.events.append(("pause", s)))
    opts = ClientOpts(host="h", hold=True,
                      commands=("key_update", "renegotiate"))
    with openssl.run(_Pco(job), opts) as c:
        assert c.handshake_over()
        assert [e for e in job.events if e[0] == "send"] == []
        c.release()
        c.wait()
    # The handshake line was waited for once, by handshake_over().
    assert [e for e in job.events if e[0] in ("ready", "send", "pause")] == [
        ("ready", 15.0), ("send", b'K\n'), ("pause", 1.0),
        ("send", b'R\n'), ("pause", 1.0),
        ("send", b"GET / HTTP/1.0\r\n\r\n")]


def test_wait_before_release_raises(fake_shim):  # noqa: F811
    job = _Job()
    with openssl.run(_Pco(job), ClientOpts(host="h", hold=True)) as c:
        with pytest.raises(RuntimeError, match="release"):
            c.wait()


def test_handshake_over_false_when_the_tool_ended(fake_shim):  # noqa: F811
    job = _Job(JobStatus(StatusKind.EXITED, 1), ready="ended")
    with openssl.run(_Pco(job), ClientOpts(host="h", hold=True)) as c:
        assert c.handshake_over(timeout=2.0) is False
        assert c.handshake_over() is False      # kept, not waited again
        c.release()
        assert not c.wait().completed
    assert [e for e in job.events if e[0] == "ready"] == [("ready", 2.0)]
    said = " ".join(fake_shim.texts(fake_shim.TE_LL_RING))
    assert "ended before its handshake was over" in said


def test_hold_refuses_early_data(fake_shim):  # noqa: F811
    job = _Job()
    opts = ClientOpts(host="h", hold=True, early_data="/tmp/e", sess_in='/tmp/s')
    with pytest.raises(ValueError, match="early data"), \
            openssl.run(_Pco(job), opts):
        pass
    assert not job.started


# -- record options ---------------------------------------------------------

@pytest.mark.parametrize(("opts", "tail"), [
    ({"max_send_frag": 512}, ["-max_send_frag", "512"]),
    ({"record_padding": 256}, ["-record_padding", "256"]),
    ({"maxfraglen": 1024}, ["-maxfraglen", "1024"]),
    ({"enable_pha": True}, ["-enable_pha"]),
    ({"ktls": True}, ["-ktls"])])
def test_client_argv_record_options(opts, tail):
    argv = ClientOpts(host="h", **opts).argv()
    assert argv[-len(tail):] == tail
    assert tail[0] not in ClientOpts(host="h").argv()


@pytest.mark.parametrize(("opts", "tail"), [
    ({"max_send_frag": 512}, ["-max_send_frag", "512"]),
    ({"record_padding": 256}, ["-record_padding", "256"]),
    ({"ktls": True}, ["-ktls"]),
    ({"ktls": True, "sendfile": True}, ["-ktls", "-sendfile"])])
def test_server_argv_record_options(opts, tail):
    argv = ServerOpts(host="h", cert="c", key="k", **opts).argv()
    assert argv[-len(tail):] == tail
    assert tail[-1] not in ServerOpts(host="h", cert="c", key="k").argv()


def test_server_argv_without_www_takes_commands_on_its_input():
    argv = ServerOpts(host="h", cert="c", key="k", www=False).argv()
    assert "-www" not in argv
    assert "-www" in ServerOpts(host="h", cert="c", key="k").argv()


def test_server_writes_default_to_none():
    assert ServerOpts(host="h", cert="c", key="k").writes == ()


def test_server_with_writes_sends_them_once_a_client_is_in(
        monkeypatch, fake_shim):  # noqa: F811
    """The input is open for a server with writes; they go one write
    each, after the line s_server prints when a client's handshake is
    done, a pause between them."""
    import re
    job = _Job()
    monkeypatch.setattr("pyte.tools._tlsresult.time.sleep",
                        lambda s: job.events.append(("pause", s)))
    opts = ServerOpts(host="h", cert="c", key="k", www=False,
                      writes=(b"K\n", b"1234 data\n"))
    with openssl.server(_Pco(job), opts) as ep:
        assert job.stdin.sent == []     # nothing before a client is in
        assert ep.send_writes() is True
    # The quit goes as the block ends.
    assert job.stdin.sent == [b"K\n", b"1234 data\n", b"Q\n"]
    assert [e[0] for e in job.events if e[0] in ("ready", "pause")][-2:] == [
        "ready", "pause"]
    assert re.search(openssl._CLIENT_IN, "CIPHER is TLS_AES_256_GCM_SHA384",
                     re.MULTILINE)


def test_server_with_writes_writes_nothing_when_no_client_comes(
        fake_shim):  # noqa: F811
    job = _Job()
    opts = ServerOpts(host="h", cert="c", key="k", www=False,
                      writes=(b"K\n",))
    with openssl.server(_Pco(job), opts) as ep:
        job.ready = "never"
        assert ep.send_writes(timeout=0.1) is False
    assert job.stdin.sent == [b"Q\n"]      # the quit, as the block ends


def test_server_without_input_yields_a_plain_endpoint(
        fake_shim):  # noqa: F811
    with openssl.server(_Pco(_Job()),
                        ServerOpts(host="h", cert="c", key="k")) as ep:
        assert type(ep) is openssl.Endpoint


# -- writes: data around key updates ----------------------------------------

def _pauses(monkeypatch, job):
    monkeypatch.setattr("pyte.tools._tlsresult.time.sleep",
                        lambda s: job.events.append(("pause", s)))


def _writing(events):
    return [e for e in events if e[0] in ("send", "pause")]


class _EndsAfter(_Stdin):
    """An input that takes *n* writes, then is closed: the tool ended."""

    def __init__(self, events, n):
        super().__init__(events)
        self.n = n

    def send(self, data):
        from pyte.errors import TeError
        from pyte.tools import _tlsresult
        if len(self.sent) >= self.n:
            raise TeError(_tlsresult.TE_EPIPE)
        super().send(data)


def test_client_writes_default_to_none():
    assert ClientOpts(host="h").writes == ()


@pytest.mark.parametrize(("extra", "word"), [
    ({"commands": ("key_update",)}, "commands"),
    ({"request": b"0x\n"}, "request")])
def test_client_writes_exclude_commands_and_a_request(extra, word,
                                                      fake_shim):  # noqa: F811
    """A key update is a write of its own, and the writes stand for the
    request: either beside them would be dropped, so it is refused."""
    opts = ClientOpts(host="h", writes=(b"0a\n",), **extra)
    with pytest.raises(ValueError, match=word):
        opts.argv()
    job = _Job()
    with pytest.raises(ValueError, match=word), openssl.run(_Pco(job), opts):
        pass
    assert not job.started


def test_client_writes_go_with_hold_and_end():
    argv = ClientOpts(host="h", writes=(b"0a\n", b"k\n"), hold=True,
                      end="^0z$").argv()
    assert argv == ClientOpts(host="h").argv()


_WRITES = (b"0a\n", b"k\n", b"0b\n", b"0c\n", b"K\n", b"K\n", b"0d\n")
_PAUSED = [("send", b"0a\n"), ("pause", 1.0), ("send", b"k\n"),
           ("pause", 1.0), ("send", b"0b\n"), ("send", b"0c\n"),
           ("pause", 1.0), ("send", b"K\n"), ("pause", 1.0),
           ("send", b"K\n"), ("pause", 1.0), ("send", b"0d\n")]


def test_run_writes_each_item_once_the_handshake_is_over(monkeypatch,
                                                         fake_shim):  # noqa: F811
    """Each item is one write, in order, once the handshake is over, and
    no request: s_client takes k or K as a key update only alone in a
    read, so each has a pause before and after it; data goes back to
    back (2 MiB of 64-byte lines is 32768 writes)."""
    job = _Job(text=_fixture("openssl_sclient_rekey.txt").split(
        "--- stderr ---")[0])
    _pauses(monkeypatch, job)
    with openssl.run(_Pco(job), ClientOpts(host="h", writes=_WRITES)) as c:
        res = c.wait()
    assert _no_waits(job.events) == [("ready", 15.0), *_PAUSED]
    assert res.response == b"0s1\n0s2\n0s3\n"


def test_run_holds_its_writes_until_release(monkeypatch,
                                            fake_shim):  # noqa: F811
    job = _Job()
    _pauses(monkeypatch, job)
    opts = ClientOpts(host="h", writes=_WRITES, hold=True)
    with openssl.run(_Pco(job), opts) as c:
        assert job.stdin.sent == []
        c.release()
        c.wait()
    assert _writing(job.events) == _PAUSED


@pytest.mark.parametrize("ready", ["never", "ended"])
def test_run_writes_nothing_to_a_client_not_past_its_handshake_either(
        ready, fake_shim):  # noqa: F811
    job = _Job(JobStatus(StatusKind.EXITED, 1), ready=ready)
    with openssl.run(_Pco(job), ClientOpts(host="h", writes=_WRITES)) as c:
        c.wait()
    assert job.stdin.sent == []
    said = " ".join(fake_shim.texts(fake_shim.TE_LL_RING))
    assert "Nothing was written to openssl s_client" in said


def test_run_stops_writing_to_a_client_that_ended(monkeypatch,
                                                  fake_shim):  # noqa: F811
    """A client that ended takes no more: the writes stop at the first
    one it refused, said once, not once for each of thousands."""
    job = _Job(JobStatus(StatusKind.EXITED, 1))
    job.stdin = _EndsAfter(job.events, 1)
    _pauses(monkeypatch, job)
    with openssl.run(_Pco(job), ClientOpts(host="h", writes=_WRITES)) as c:
        c.wait()
    assert job.stdin.sent == [b"0a\n"]
    said = fake_shim.texts(fake_shim.TE_LL_RING)
    assert len([t for t in said if "took no input" in t]) == 1


def test_parse_a_session_with_key_updates_both_ways():
    """s_client on host test: it wrote 0c1, k, 0c2, K, 0c3, the server
    0s1, k, 0s2, K, 0s3.  Its two KEYUPDATE lines say k and K alike;
    each update that came in is a "read R BLOCK" line, which is not
    the server's data."""
    res = openssl._parse(_fixture("openssl_sclient_rekey.txt"), rc=0)
    assert res.response == b"0s1\n0s2\n0s3\n"
    assert res.acted == ("key_update", "key_update")


def test_parse_two_mib_around_a_key_update_comes_back_whole():
    lines = [b"0" + f"{i:062x}".encode() + b"\n" for i in range(32768)]
    half = len(lines) // 2
    body = (b"".join(lines[:half]) + b"read R BLOCK\n"
            + b"".join(lines[half:]))
    text = (_summary("New, TLSv1.3, Cipher is TLS_AES_256_GCM_SHA384")
            + body.decode() + "--- stderr ---\n")
    assert openssl._parse(text, rc=0).response == b"".join(lines)


# -- the server: what it received, and its writes ---------------------------

def test_received_is_the_data_without_the_server_s_lines():
    """s_server on host test, the session above: what the client sent,
    without the server's lines amid it (``Read BLOCK`` for each update
    that came in, ``SSL_do_handshake -> 1`` for each it sent, late)."""
    raw = _fixture("openssl_sserver_rekey.txt").encode()
    assert openssl._received(raw) == b"0c1\n0c2\n0c3\n"


def test_received_of_each_session_in_turn():
    """A client that reconnected (s_client's C, host test): two
    sessions, the second resumed (its summary says so)."""
    raw = _fixture("openssl_sserver_two_sessions.txt").encode()
    assert openssl._received(raw) == b"0one\n0two\n0three\n0four\n"


_TLS13 = b"CIPHER is X\nThis TLS version forbids renegotiation.\n"


@pytest.mark.parametrize(("raw", "data"), [
    (b"Using default temp DH parameters\nACCEPT\n", b""),
    (b"ACCEPT\nShared ciphers:X\nCIPHER is X\n", b""),
    (_TLS13 + b"0a\nRead BLOCK\n0b\n", b"0a\n0b\n"),
    (b"CIPHER is X\nSecure Renegotiation IS supported\n0a\n", b"0a\n"),
    (b"CIPHER is X\nSecure Renegotiation IS NOT supported\n0a\n", b"0a\n"),
    (_TLS13 + b"0a\nERROR\nshutting down SSL\nCONNECTION CLOSED\n", b"0a\n"),
    (_TLS13 + b"0a\nDONE\n0z\n", b"0a\n"),
    (_TLS13 + b"0a\n0b", b"0a\n0b"),
    (_TLS13 + b"SSL_do_handshake -> 1\nFailed to initiate request\n"
     b"SSL_do_handshake -> -1\n0Read BLOCK\nRead BLOCKS\n"
     b"SSL_do_handshake -> 1x\n", b"0Read BLOCK\nRead BLOCKS\n"
     b"SSL_do_handshake -> 1x\n")])
def test_received(raw, data):
    assert openssl._received(raw) == data


@pytest.mark.parametrize(("line", "data"), [
    # A bare DONE (or ERROR) in the data ends the session there: what
    # the client sent after it is not returned.
    (b"DONE\n", b"0a\n"),
    (b"ERROR\n", b"0a\n"),
    # A bare line of the server's own in the data is dropped.
    (b"Read BLOCK\n", b"0a\n0b\n"),
    (b"SSL_do_handshake -> 1\n", b"0a\n0b\n"),
    (b"Failed to initiate request\n", b"0a\n0b\n")])
def test_received_is_exact_only_for_data_without_the_server_s_lines(
        line, data):
    """The client sent 0a, the line, 0b: the server's lines are told
    from data only as whole lines, so a data line that is one of them
    is read as the server's (as documented)."""
    assert openssl._received(_TLS13 + b"0a\n" + line + b"0b\n") == data


def test_server_received_reads_as_it_comes_and_after_the_block(
        fake_shim):  # noqa: F811
    job = _Job()
    opts = ServerOpts(host="h", cert="c", key="k", www=False)
    with openssl.server(_Pco(job), opts) as ep:
        out, = job.stdout.plain
        out.queued.append(b"ACCEPT\n" + _TLS13 + b"0a\n")
        assert ep.received() == b"0a\n"
        out.queued.append(b"Read BLOCK\n0b\n")
        assert ep.received() == b"0a\n0b\n"
        out.queued.append(b"0c\nDONE\n")    # printed as the block ends
    drains = out.drains
    assert ep.received() == b"0a\n0b\n0c\n"
    assert out.drains == drains             # the job is gone: no reads


def test_server_writes_go_back_to_back_with_a_pause_around_commands(
        monkeypatch, fake_shim):  # noqa: F811
    """s_server takes Kx as data: only a whole read of a letter it
    knows and a newline is a command (host test)."""
    job = _Job()
    _pauses(monkeypatch, job)
    writes = (b"0a\n", b"0b\n", b"k\n", b"0c\n", b"Kx\n", b"K\n", b"0d\n")
    opts = ServerOpts(host="h", cert="c", key="k", www=False, writes=writes)
    with openssl.server(_Pco(job), opts) as ep:
        assert ep.send_writes() is True
    assert _writing(job.events) == [
        ("send", b"0a\n"), ("send", b"0b\n"), ("pause", 1.0),
        ("send", b"k\n"), ("pause", 1.0), ("send", b"0c\n"),
        ("send", b"Kx\n"), ("pause", 1.0), ("send", b"K\n"),
        ("pause", 1.0), ("send", b"0d\n"), ("send", b"Q\n")]


@pytest.mark.parametrize("command", [b"k\n", b"K\n", b"c\n", b"r\n", b"R\n"])
def test_server_commands_each_go_alone(command, monkeypatch,
                                       fake_shim):  # noqa: F811
    job = _Job()
    _pauses(monkeypatch, job)
    opts = ServerOpts(host="h", cert="c", key="k", www=False,
                      writes=(b"0a\n", command, b"0b\n"))
    with openssl.server(_Pco(job), opts) as ep:
        ep.send_writes()
    assert _writing(job.events) == [
        ("send", b"0a\n"), ("pause", 1.0), ("send", command),
        ("pause", 1.0), ("send", b"0b\n"), ("send", b"Q\n")]


def test_server_writes_stop_at_a_server_that_ended(fake_shim):  # noqa: F811
    job = _Job()
    job.stdin = _EndsAfter(job.events, 1)
    opts = ServerOpts(host="h", cert="c", key="k", www=False,
                      writes=(b"0a\n", b"0b\n", b"0c\n"))
    with openssl.server(_Pco(job), opts) as ep:
        assert ep.send_writes() is False
    assert job.stdin.sent == [b"0a\n"]
    said = fake_shim.texts(fake_shim.TE_LL_RING)
    assert len([t for t in said if "took no input" in t]) == 1


# -- an input that is full ---------------------------------------------------

class _Busy(_Stdin):
    """An input the agent refuses a write to (TE_EAGAIN: not ready since
    the last write; the pipe is full while the tool reads nothing):
    *busy* times from the write numbered *at* on, or forever."""

    def __init__(self, events, at, busy=None):
        super().__init__(events)
        self.at, self.busy, self.refused = at, busy, 0

    def send(self, data):
        from pyte.errors import TeError
        from pyte.job import TE_EAGAIN
        if len(self.sent) >= self.at and (self.busy is None
                                          or self.refused < self.busy):
            self.refused += 1
            self.events.append(("full", data))
            raise TeError(TE_EAGAIN)
        super().send(data)


def _clock(monkeypatch, job):
    """Pauses recorded, and a clock they move on."""
    now = [100.0]

    def sleep(s):
        job.events.append(("pause", s))
        now[0] += s
    monkeypatch.setattr("pyte.tools._tlsresult.time.monotonic",
                        lambda: now[0])
    monkeypatch.setattr("pyte.tools._tlsresult.time.sleep", sleep)


_FULL = "stayed full"


def _full_said(shim):
    return [t for t in shim.texts(shim.TE_LL_RING) if _FULL in t]


def test_client_writes_wait_for_a_full_input_to_take_them(
        monkeypatch, fake_shim):  # noqa: F811
    """A tool stalled in its own write stops reading: its input fills
    and the agent refuses the next write until it drains.  The write is
    tried again, a short pause apart, and goes once it is taken."""
    from pyte.tools import _tlsresult
    job = _Job()
    job.stdin = _Busy(job.events, at=1, busy=3)
    _clock(monkeypatch, job)
    writes = (b"0a\n", b"0b\n", b"0c\n")
    with openssl.run(_Pco(job), ClientOpts(host="h", writes=writes)) as c:
        c.wait()
    assert job.stdin.sent == list(writes)
    assert _writing(job.events) == [
        ("send", b"0a\n"), *[("pause", _tlsresult.INPUT_RETRY)] * 3,
        ("send", b"0b\n"), ("send", b"0c\n")]
    assert _full_said(fake_shim) == []


def test_client_writes_stop_at_an_input_that_stays_full(
        monkeypatch, fake_shim):  # noqa: F811
    """An input still full after the run's time limit: the tool takes
    no more, the rest is not written, and that is said once."""
    job = _Job()
    job.stdin = _Busy(job.events, at=1)
    _clock(monkeypatch, job)
    writes = (b"0a\n", b"0b\n", b"0c\n")
    opts = ClientOpts(host="h", writes=writes, timeout=3.0)
    with openssl.run(_Pco(job), opts) as c:
        c.wait()
    assert job.stdin.sent == [b"0a\n"]
    assert {d for e, d in (x for x in job.events if x[0] == "full")} == {
        b"0b\n"}
    assert _full_said(fake_shim) == [
        "The input of openssl s_client stayed full for 3 s: nothing more "
        "was written to it"]


def test_run_retries_a_request_its_input_was_not_ready_for(
        monkeypatch, fake_shim):  # noqa: F811
    """The single request waits the same way (the agent marks a new
    job's input ready only once it has seen it writable)."""
    job = _Job()
    job.stdin = _Busy(job.events, at=0, busy=2)
    _clock(monkeypatch, job)
    with openssl.run(_Pco(job), ClientOpts(host="h")) as c:
        c.wait()
    assert job.stdin.sent == [b"GET / HTTP/1.0\r\n\r\n"]
    assert _full_said(fake_shim) == []


def test_server_writes_wait_for_a_full_input_to_take_them(
        monkeypatch, fake_shim):  # noqa: F811
    job = _Job()
    job.stdin = _Busy(job.events, at=1, busy=4)
    _clock(monkeypatch, job)
    writes = (b"0a\n", b"0b\n", b"0c\n")
    opts = ServerOpts(host="h", cert="c", key="k", www=False, writes=writes)
    with openssl.server(_Pco(job), opts) as ep:
        assert ep.send_writes() is True
    assert job.stdin.sent == [*writes, b"Q\n"]
    assert _full_said(fake_shim) == []


def test_server_writes_stop_at_an_input_that_stays_full(
        monkeypatch, fake_shim):  # noqa: F811
    """A server that stopped reading (stalled, or back at accept() after
    the box ended the session): False after *timeout*, the rest not
    written, said once; no error."""
    job = _Job()
    job.stdin = _Busy(job.events, at=1)
    _clock(monkeypatch, job)
    writes = (b"0a\n", b"0b\n", b"0c\n")
    opts = ServerOpts(host="h", cert="c", key="k", www=False, writes=writes)
    with openssl.server(_Pco(job), opts) as ep:
        assert ep.send_writes(timeout=2.0) is False
    assert job.stdin.sent == [b"0a\n"]
    assert _full_said(fake_shim) == [
        "The input of openssl s_server stayed full for 2 s: nothing more "
        "was written to it"]


# -- a server without -www: line-buffered, ended with its block --------------

def test_server_without_www_runs_line_buffered(monkeypatch):
    """Its own lines (Failed to initiate request, SSL_do_handshake -> 1)
    come out at once, not at its next flush (host test); the -www
    server, writes or not, runs as before."""
    seen = []

    @openssl.contextmanager
    def fake_serve(pco, program, argv, **kw):
        seen.append((program, argv))
        yield kw.get("endpoint_cls", openssl.Endpoint)(kw["host"], kw["port"])

    monkeypatch.setattr(openssl, "serve", fake_serve)
    monkeypatch.setattr(openssl, "_end_server", lambda *a: None)
    monkeypatch.setattr(openssl, "ServerEndpoint", _PlainEndpoint)
    for opts in (ServerOpts(host="h", cert="c", key="k", www=False),
                 ServerOpts(host="h", cert="c", key="k")):
        with openssl.server(None, opts):
            pass
    line_buffered, www = seen
    assert line_buffered == ("stdbuf", ["-oL", "openssl", *ServerOpts(
        host="h", cert="c", key="k", www=False).argv()])
    assert www == ("openssl", ServerOpts(host="h", cert="c", key="k").argv())


class _PlainEndpoint(openssl.Endpoint):
    """An endpoint whose output there is nothing to read of."""

    class output:
        @staticmethod
        def close():
            pass


def test_server_argv_refuses_writes_for_a_www_server(fake_shim):  # noqa: F811
    """s_server -www reads no input: writes to it would never go."""
    opts = ServerOpts(host="h", cert="c", key="k", writes=(b"0a\n",))
    with pytest.raises(ValueError, match="-www"):
        opts.argv()
    job = _Job()
    with pytest.raises(ValueError, match="-www"), \
            openssl.server(_Pco(job), opts):
        pass
    assert not job.started


class _Sock:
    def __init__(self, pco):
        self.pco = pco
        self.job = pco.the_job

    def close(self):
        self.pco.call(("sock_close",))

    def connect(self, addr):
        self.pco.call(("connect", addr))
        self.job.connected()


class _SockPco(_Pco):
    """An agent handle that makes sockets (recorded in the job's events)
    and keeps its calls out of the log: each RPC of the teardown's
    connection is to be made alone in a block of :meth:`silent_pass_once`
    (*silent* counts the blocks, *loud* the calls made outside one)."""

    def __init__(self, job):
        super().__init__(job)
        self.silent = 0
        self.loud = 0
        self.hushed = False

    def call(self, what):
        if self.hushed:
            self.hushed = False         # one call a block
        else:
            self.loud += 1
        self.the_job.events.append(what)

    def socket(self):
        self.call(("socket",))
        return _Sock(self)

    @openssl.contextmanager
    def silent_pass_once(self):
        self.silent += 1
        self.hushed = True
        yield
        self.hushed = False


class _ServerInput(_Stdin):
    """s_server's input, a pipe of 64 KiB.  s_server reads it up to 16
    KiB a read, and only with a connection in: in a *session* it reads
    whatever comes at once; back at its accept() it reads once for each
    connection made to it.  A read that starts with Q ends it; any other
    is data: sent to the client in a session, or on a plain connection
    the handshake fails and s_server is back at its accept().  *stuck*:
    stalled in its own write to a client that reads nothing, it reads
    no input and takes no connection."""

    PIPE = 64 * 1024
    READ = 16 * 1024

    def __init__(self, events, unread=b"", session=False, stuck=False):
        super().__init__(events)
        self.pipe = bytearray(unread)
        self.session, self.stuck = session, stuck
        self.ended = False

    def send(self, data):
        from pyte.errors import TeError
        from pyte.job import TE_EAGAIN
        if self.ended:
            raise TeError(openssl._tlsresult.TE_EPIPE)
        if len(self.pipe) + len(data) > self.PIPE:
            self.events.append(("full", data))
            raise TeError(TE_EAGAIN)
        super().send(data)
        self.pipe += data
        while self.session and self.pipe and not self.ended:
            self.read()

    def read(self):
        if self.ended or self.stuck:
            return
        chunk = bytes(self.pipe[:self.READ])
        del self.pipe[:self.READ]
        self.events.append(("read", len(chunk)))
        self.ended = chunk.startswith(b"Q")


class _AcceptingJob(_Job):
    """s_server without -www, its input a :class:`_ServerInput`; each
    wait that times out moves the clock (*now*, when given) on."""

    def __init__(self, unread=b"", session=False, stuck=False, now=None):
        super().__init__()
        self.stdin = _ServerInput(self.events, unread, session, stuck)
        self.now = now

    def connected(self):
        if not self.stdin.session:
            self.stdin.read()

    def wait(self, timeout=None):
        self.events.append(("wait", timeout))
        if self.stdin.ended:
            return self.status
        if self.now is not None:
            self.now[0] += timeout
        raise TeTimeoutError(1, "still running")


def _teardown(events):
    return [e for e in events
            if e[0] in ("send", "close", "wait", "connect", "sock_close")]


@pytest.mark.parametrize(("host", "addr"), [("192.0.2.1", "192.0.2.1"),
                                            ("0.0.0.0", "127.0.0.1")])
def test_server_without_www_is_ended_with_its_block(host, addr,
                                                    fake_shim):  # noqa: F811
    """Under stdbuf, which on host test runs s_server as its child, the
    job's stop reaches stdbuf alone and s_server lived on listening.
    s_server ends on a Q it reads, and it reads its input only with a
    client connected: Q is written, then a plain connection is made to
    it from its own agent.  Its input is never closed while it lives
    (the fake fails the test if it is)."""
    job = _AcceptingJob()
    pco = _SockPco(job)
    opts = ServerOpts(host=host, cert="c", key="k", www=False)
    with openssl.server(pco, opts) as ep:
        out, = job.stdout.plain
        drains = out.drains
    assert _teardown(job.events)[-5:] == [
        ("send", b"Q\n"), ("wait", 0.5), ("connect", (addr, 443)),
        ("sock_close",), ("wait", 1.0)]
    assert ("close",) not in job.events
    assert out.drains == drains + 1
    assert ep.received() == b""
    said = " ".join(fake_shim.texts(fake_shim.TE_LL_RING))
    assert "may still listen" not in said


def _lines(size):
    """*size* bytes of the lines nap-ts writes (each starts with 0)."""
    line = b"0" + b"5" * 62 + b"\n"
    return (line * (size // len(line) + 1))[:size]


def _connections(events):
    return len([e for e in events if e[0] == "connect"])


@pytest.mark.parametrize("session", [False, True],
                         ids=["no_client", "client_connected"])
@pytest.mark.parametrize(("unread", "connections"), [
    (0, 1), (4096, 2), (16 * 1024 - 2, 2), (16 * 1024, 2), (40960, 4),
    (64 * 1024 - 2, 5), (64 * 1024, 5)])
def test_server_teardown_reads_away_what_was_never_read(
        session, unread, connections, monkeypatch, fake_shim):  # noqa: F811
    """A session that ended or stalled before s_server read all of its
    writes leaves them in its input, ahead of the Q: a read that starts
    with them sends the Q as data.  Each connection has s_server read
    16 KiB once and fail the handshake, until a Q is read alone; a full
    input does not take the first Q at all.  In a session s_server reads
    its input at once and ends on the Q.  (No client ever and the client
    gone are one state here: s_server at its accept().)"""
    now = [100.0]
    monkeypatch.setattr("pyte.tools._tlsresult.time.monotonic",
                        lambda: now[0])
    monkeypatch.setattr("pyte.tools._tlsresult.time.sleep",
                        lambda s: now.__setitem__(0, now[0] + s))
    job = _AcceptingJob(unread=_lines(unread) if not session else b"",
                        session=session, now=now)
    pco = _SockPco(job)
    with openssl.server(pco, ServerOpts(host="192.0.2.1", cert="c", key="k",
                                        www=False)):
        if session:
            job.stdin.send(_lines(unread))      # read at once, as written
    assert job.stdin.ended
    assert _connections(job.events) == (0 if session else connections)
    assert _connections(job.events) <= openssl._END_ROUNDS
    assert ("close",) not in job.events
    assert now[0] - 100.0 <= openssl._END_BOUND
    said = " ".join(fake_shim.texts(fake_shim.TE_LL_RING))
    assert "may still listen" not in said


def test_server_teardown_is_bounded_for_a_server_that_reads_nothing(
        monkeypatch, fake_shim):  # noqa: F811
    """s_server stalled in its own write to a client that reads nothing
    reads no input and takes no connection: the teardown gives up after
    its rounds, within its time bound, and says so once."""
    now = [100.0]
    monkeypatch.setattr("pyte.tools._tlsresult.time.monotonic",
                        lambda: now[0])
    monkeypatch.setattr("pyte.tools._tlsresult.time.sleep",
                        lambda s: now.__setitem__(0, now[0] + s))
    job = _AcceptingJob(unread=_lines(64 * 1024), stuck=True, now=now)
    pco = _SockPco(job)
    with openssl.server(pco, ServerOpts(host="192.0.2.1", cert="c", key="k",
                                        www=False)):
        pass
    assert not job.stdin.ended
    assert 0 < _connections(job.events) <= openssl._END_ROUNDS
    assert now[0] - 100.0 <= openssl._END_BOUND + 0.1
    said = fake_shim.texts(fake_shim.TE_LL_RING)
    assert len([t for t in said if "may still listen" in t]) == 1


def test_server_teardown_connections_are_not_logged(fake_shim):  # noqa: F811
    """Each RPC of a teardown connection (socket, connect, close) is
    alone in a block that keeps it out of the log."""
    job = _AcceptingJob(unread=_lines(4096))
    pco = _SockPco(job)
    with openssl.server(pco, ServerOpts(host="192.0.2.1", cert="c", key="k",
                                        www=False)):
        pass
    assert _connections(job.events) == 2
    assert pco.loud == 0 and pco.silent == 3 * 2


def test_server_teardown_without_an_ipv4_address_writes_the_quit_alone(
        fake_shim):  # noqa: F811
    """pyte's RPC sockets are IPv4 alone: a server on a name or an IPv6
    address gets no connection, and one that did not end is said."""
    job = _AcceptingJob()
    pco = _SockPco(job)
    with openssl.server(pco, ServerOpts(host="srv.example", cert="c",
                                        key="k", www=False)):
        pass
    assert _connections(job.events) == 0
    assert job.stdin.sent == [b"Q\n"]
    said = " ".join(fake_shim.texts(fake_shim.TE_LL_RING))
    assert "may still listen" in said


class _DeadInput(_Stdin):
    """An input whose writes fail as the agent's RPC server died."""

    def send(self, data):
        from pyte.errors import TeError
        raise TeError(0x5)


def _serve_dead(job, error=None):
    """Run a server whose input fails as a dead RPC server's does; the
    block raises *error*.  The drains of its output before the end."""
    drains = []
    with openssl.server(_SockPco(job), ServerOpts(
            host="192.0.2.1", cert="c", key="k", www=False)):
        out, = job.stdout.plain
        drains.append(out.drains)
        if error is not None:
            raise error
    return drains


def test_server_teardown_failure_does_not_replace_the_block_s_error(
        fake_shim):  # noqa: F811
    """A teardown that fails (a dead RPC server) is attached to the
    block's own error, not raised in its place, and the output is read
    once more all the same."""
    job = _AcceptingJob()
    job.stdin = _DeadInput(job.events)
    with pytest.raises(RuntimeError, match="the block") as info:
        _serve_dead(job, RuntimeError("the block"))
    out, = job.stdout.plain
    assert out.drains == 1
    assert len(info.value.cleanup_errors) == 1


def test_server_teardown_failure_is_raised_after_a_block_that_passed(
        fake_shim):  # noqa: F811
    from pyte.errors import TeError
    job = _AcceptingJob()
    job.stdin = _DeadInput(job.events)
    with pytest.raises(TeError):
        _serve_dead(job)
    out, = job.stdout.plain
    assert out.drains == 1


def test_server_without_www_that_ends_on_its_quit_is_not_connected_to(
        fake_shim):  # noqa: F811
    """A server in a session reads the Q at once and ends."""
    job = _Job()
    pco = _SockPco(job)
    with openssl.server(pco, ServerOpts(host="h", cert="c", key="k",
                                        www=False)):
        pass
    assert job.stdin.sent == [b"Q\n"]
    assert ("close",) not in job.events
    assert not [e for e in job.events if e[0] == "connect"]


def test_a_server_s_input_closed_while_it_lives_fails_the_test(
        fake_shim):  # noqa: F811
    """The fake pins the rule: TE's job manager frees a closed input
    channel and writes into it when the job is destroyed."""
    job = _Job()
    with pytest.raises(AssertionError, match="live job"), \
            openssl.server(_SockPco(job), ServerOpts(host="h", cert="c",
                                                     key="k", www=False)):
        job.stdin.close()


def test_server_without_www_that_does_not_end_is_said(
        fake_shim):  # noqa: F811
    job = _AcceptingJob(stuck=True)
    with openssl.server(_SockPco(job), ServerOpts(host="192.0.2.1", cert="c",
                                                  key="k", www=False)):
        pass
    said = fake_shim.texts(fake_shim.TE_LL_RING)
    assert [t for t in said if "may still listen" in t] == [
        "The server on 192.0.2.1:443 (openssl s_server) did not end with "
        "its block: it may still listen there"]


def test_www_server_is_not_ended_by_its_input(fake_shim):  # noqa: F811
    job = _Job()
    with openssl.server(_Pco(job), ServerOpts(host="h", cert="c", key="k")):
        pass
    assert ("close",) not in job.events and job.stdin.sent == []


# -- what release() answers ------------------------------------------------

@pytest.mark.parametrize(("stdin", "answer"), [
    (None, True),
    (lambda events: _EndsAfter(events, 1), False),
    (lambda events: _Busy(events, at=1), False)])
def test_release_says_whether_all_its_writes_went(stdin, answer, monkeypatch,
                                                  fake_shim):  # noqa: F811
    job = _Job()
    if stdin is not None:
        job.stdin = stdin(job.events)
    _clock(monkeypatch, job)
    opts = ClientOpts(host="h", writes=(b"0a\n", b"0b\n"), hold=True,
                      timeout=2.0)
    with openssl.run(_Pco(job), opts) as c:
        assert c.release() is answer
        c.wait()


def test_release_of_a_request_says_whether_it_went(fake_shim):  # noqa: F811
    job = _Job()
    with openssl.run(_Pco(job), ClientOpts(host="h", hold=True)) as c:
        assert c.release() is True
        c.wait()
    job = _Job()
    job.stdin = _EndsAfter(job.events, 0)
    with openssl.run(_Pco(job), ClientOpts(host="h", hold=True)) as c:
        assert c.release() is False
        c.wait()


def test_release_with_no_handshake_writes_nothing_and_says_so(
        fake_shim):  # noqa: F811
    job = _Job(JobStatus(StatusKind.EXITED, 1), ready="ended")
    with openssl.run(_Pco(job), ClientOpts(host="h", hold=True,
                                           writes=(b"0a\n",))) as c:
        assert c.release() is False
        c.wait()
    assert job.stdin.sent == []
