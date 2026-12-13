# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Konstantin Ushakov
"""pyte.tools.gnutls unit tests (offline: argv build, output parse)."""
from pathlib import Path

import pytest

from pyte.errors import TimeoutError as TeTimeoutError
from pyte.job import JobStatus, StatusKind
from pyte.testing import fake_shim  # noqa: F401
from pyte.tools import _tlsresult, gnutls
from pyte.tools._tlsresult import ClientResult
from pyte.tools.gnutls import ClientOpts

DATA = Path(__file__).parent / "data"


def _fixture(name: str) -> str:
    return (DATA / name).read_text()


def test_client_argv_default():
    assert ClientOpts(host="192.0.2.1").argv() == [
        "--insecure", "--print-cert", "--port", "443",
        "--priority", "NORMAL", "--disable-sni", "192.0.2.1"]


def test_client_argv_full():
    assert ClientOpts(host="h", port=8443, servername="a.example",
                      alpn=("h2",), priority="NORMAL:-VERS-ALL:+VERS-TLS1.2"
                      ).argv() == [
        "--insecure", "--print-cert", "--port", "8443",
        "--priority", "NORMAL:-VERS-ALL:+VERS-TLS1.2",
        "--sni-hostname", "a.example", "--alpn", "h2", "h"]


def test_client_argv_repeats_alpn_per_protocol():
    argv = ClientOpts(host="h", alpn=("h2", "http/1.1")).argv()
    assert argv[-5:] == ["--alpn", "h2", "--alpn", "http/1.1", "h"]


def test_client_argv_own_certificate():
    argv = ClientOpts(host="192.0.2.1", cert="/t/c.crt",
                      key="/t/c.key").argv()
    assert argv[-5:] == ["--x509certfile", "/t/c.crt", "--x509keyfile",
                         "/t/c.key", "192.0.2.1"]


@pytest.mark.parametrize("half", [{"cert": "/t/c.crt"}, {"key": "/t/c.key"}])
def test_client_argv_rejects_a_certificate_without_its_key(half):
    with pytest.raises(ValueError, match="together"):
        ClientOpts(host="h", **half).argv()


def test_client_opts_are_keyword_only():
    with pytest.raises(TypeError):
        ClientOpts("h")


def test_parse_tls13_fixture():
    res = gnutls._parse(_fixture("gnutls_cli_tls13.txt"), rc=0)
    assert res.completed and res.version == "TLS1.3"
    assert res.peer_cert[:1] == b"\x30" and res.response.startswith(b"HTTP/1.0 200")
    assert res.cipher.startswith("(TLS1.3-X.509)")


def test_parse_response_is_the_servers_bytes_only():
    res = gnutls._parse(_fixture("gnutls_cli_tls13.txt"), rc=0)
    assert res.response.rstrip().endswith(b"</HTML>")
    assert b"Simple Client Mode" not in res.response
    assert b"Peer has closed" not in res.response


def test_parse_keeps_body_lines_that_only_start_like_chatter():
    text = ("- Description: (TLS1.2-X.509)-(AES-128-GCM)\n"
            "- Handshake was completed\n\n- Simple Client Mode:\n\n"
            "HTTP/1.0 200 ok\n\n"
            "- Peer has closed the GnuTLS connection settings\n"
            "- Simple Client Mode: not\n"
            "- Peer has closed the GnuTLS connection\n"
            "--- stderr ---\n")
    res = gnutls._parse(text, rc=0)
    assert res.version == "TLS1.2"
    assert res.response == (
        b"HTTP/1.0 200 ok\n\n"
        b"- Peer has closed the GnuTLS connection settings\n"
        b"- Simple Client Mode: not\n")


def test_parse_prefers_the_version_and_cipher_lines():
    text = ("- Version: TLS1.2\n- Cipher: AES-128-GCM\n"
            "- Description: (TLS1.3-X.509)-(AES-256-GCM)\n"
            "- Handshake was completed\n- Simple Client Mode:\n\nbody\n")
    res = gnutls._parse(text, rc=0)
    assert (res.version, res.cipher) == ("TLS1.2", "AES-128-GCM")


def test_wait_failed_handshake_is_a_result():
    res = gnutls._parse(_fixture("gnutls_cli_refused.txt"), rc=1)
    assert not res.completed and res.rc == 1 and res.stderr_tail
    assert res.peer_cert is None


def test_parse_handshake_without_a_response_is_not_completed():
    res = gnutls._parse("- Handshake was completed\n"
                        "- Simple Client Mode:\n\n", rc=0)
    assert not res.completed


def test_parse_tolerates_missing_fields():
    res = gnutls._parse("nothing useful\n", rc=0)
    assert not res.completed
    assert res == ClientResult(completed=False, peer_cert=None, version=None,
                               cipher=None, response=b"", rc=0,
                               stderr_tail="")


# -- handle and run() -------------------------------------------------------

class _Filter:
    def __init__(self, text=""):
        self.text = text

    def read_all(self, timeout=None):
        return self.text


class _Stdin:
    def __init__(self, events=None):
        self.sent = []
        self.closed = False
        self.events = [] if events is None else events

    def send(self, data):
        self.sent.append(data)
        self.events.append(("send", data))

    def close(self):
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


class _Chan(_Filter):
    def __init__(self, text="", job=None):
        super().__init__(text)
        self.job = job
        self.ready = []

    def attach_filter(self, name=None, readable=False, regex=None, **kw):
        if regex is None:
            return _Filter(self.text)
        self.ready.append(_Ready(self.job, regex, name))
        return self.ready[-1]


class _Job:
    def __init__(self, status=None, text="", ready="over", answered="over"):
        self.status = status or JobStatus(StatusKind.EXITED, 0)
        self.events = []
        self.ready = ready
        self.answered = answered
        self.stdin = _Stdin(self.events)
        self.stdout = _Chan(text, self)
        self.stderr = _Chan("")
        self.started = False
        self.destroyed = False

    def start(self):
        self.started = True

    def wait(self, timeout=None):
        return self.status

    def stop(self, timeout=10.0, signal="SIGTERM"):
        pass

    def destroy(self, timeout=10.0):
        self.destroyed = True


class _Pco:
    def __init__(self, job):
        self.the_job = job
        self.calls = []

    def job(self, program, args=None, env=None, quiet=False):
        self.calls.append((program, args, quiet))
        return self.the_job


def test_run_sends_the_request_and_waits(fake_shim):  # noqa: F811
    job = _Job(text=_fixture("gnutls_cli_tls13.txt").split(
        "--- stderr ---")[0])
    pco = _Pco(job)
    opts = ClientOpts(host="h", port=4433, request=b"GET /x HTTP/1.0\r\n\r\n")
    with gnutls.run(pco, opts) as c:
        res = c.wait()
    # A quiet job of its own, with no shell around it.
    assert pco.calls == [("gnutls-cli", opts.argv(), True)]
    assert job.started and job.destroyed
    assert job.stdin.sent == [b"GET /x HTTP/1.0\r\n\r\n"]
    assert res.completed and res.rc == 0 and res.version == "TLS1.3"


def test_run_refused_exit_is_a_result(fake_shim):  # noqa: F811
    job = _Job(JobStatus(StatusKind.EXITED, 1))
    job.stderr = _Chan("Could not connect to h:443\n")
    with gnutls.run(_Pco(job), ClientOpts(host="h")) as c:
        res = c.wait()
    assert not res.completed and res.rc == 1
    assert res.stderr_tail == "Could not connect to h:443"


def test_run_client_killed_by_a_signal_gives_its_number(fake_shim):  # noqa: F811
    job = _Job(JobStatus(StatusKind.SIGNALED, 9))
    with gnutls.run(_Pco(job), ClientOpts(host="h")) as c:
        assert c.wait().rc == 137


def test_run_ends_the_session_once_the_answer_is_in(fake_shim):  # noqa: F811
    """Its input closed once the answer's end is in its output,
    gnutls-cli ends the session itself (host test, against a far end
    that keeps it open after its page)."""
    job = _Job(text=_fixture("gnutls_cli_tls13.txt").split(
        "--- stderr ---")[0])
    opts = ClientOpts(host="h", end=r"^</pre></BODY></HTML>")
    with gnutls.run(_Pco(job), opts) as c:
        assert c.wait().completed
    assert ("answered", 15.0) in job.events and job.stdin.closed


def test_wait_silent_on_a_refused_run_does_not_raise(fake_shim):  # noqa: F811
    job = _Job(JobStatus(StatusKind.EXITED, 1))
    with gnutls.run(_Pco(job), ClientOpts(host="h")) as c:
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
    job = _HungJob(_fixture("gnutls_cli_tls13.txt").split("--- stderr ---")[0])
    with gnutls.run(_Pco(job), ClientOpts(host="h")) as c:
        res = c.wait(timeout=0.1)
    assert job.stopped
    assert res.completed and res.rc is None and res.version == "TLS1.3"
    assert res.response.startswith(b"HTTP/1.0 200")


def test_wait_silent_on_a_client_outliving_the_timeout(fake_shim):  # noqa: F811
    job = _HungJob("")
    with gnutls.run(_Pco(job), ClientOpts(host="h")) as c:
        c.wait_silent(timeout=0.1)
    assert job.stopped and job.stop_calls == 1


def test_run_a_client_that_took_no_input_is_a_result(fake_shim):  # noqa: F811
    from pyte.errors import TeError

    class _Closed(_Stdin):
        def send(self, data):
            raise TeError(_tlsresult.TE_EPIPE)

    job = _Job(JobStatus(StatusKind.EXITED, 1))
    job.stdin = _Closed()
    job.stderr = _Chan("Could not connect to h:443\n")
    with gnutls.run(_Pco(job), ClientOpts(host="h")) as c:
        res = c.wait()
    assert not res.completed and res.rc == 1
    assert any("took no input" in text
               for text in fake_shim.texts(fake_shim.TE_LL_RING))


def test_run_a_request_that_fails_otherwise_is_an_error(fake_shim):  # noqa: F811
    """Only a closed input is the tool's reading; any other failure to
    send the request is raised (the quiet job says it in a warning: see
    pyte.job's own tests)."""
    from pyte.errors import TeError

    class _Broken(_Stdin):
        def send(self, data):
            raise TeError(0x1)

    job = _Job(JobStatus(StatusKind.EXITED, 0))
    job.stdin = _Broken()
    with pytest.raises(TeError), gnutls.run(_Pco(job), ClientOpts(host="h")):
        pass
    assert job.destroyed
    assert not any("took no input" in text
                   for text in fake_shim.texts(fake_shim.TE_LL_RING))


# -- resumption, early data, status, in-session commands --------------------

def test_client_argv_resume_runs_two_sessions():
    argv = ClientOpts(host="h", resume=True).argv()
    assert argv[argv.index("--resume"):][:2] == ["--resume",
                                                 "--waitresumption"]
    assert argv[-1] == "h"


def test_client_argv_early_data_file():
    argv = ClientOpts(host="h", resume=True, early_data="/t/e.txt").argv()
    assert "--earlydata" in argv
    assert argv[argv.index("--earlydata") + 1] == "/t/e.txt"


def test_client_argv_status_asks_for_ocsp():
    assert "--ocsp" in ClientOpts(host="h", status=True).argv()
    assert "--ocsp" not in ClientOpts(host="h").argv()


def test_client_argv_commands_turn_on_inline_commands():
    assert "--inline-commands" not in ClientOpts(host="h").argv()
    assert "--inline-commands" in ClientOpts(
        host="h", commands=("key_update",)).argv()


def test_client_command_writes_and_unknown_command():
    opts = ClientOpts(host="h", commands=("key_update", "renegotiate"))
    assert opts.command_writes() == (b"^rekey^\n", b"^renegotiate^\n")
    with pytest.raises(ValueError, match="rehandshake"):
        ClientOpts(host="h", commands=("rehandshake",)).argv()


def test_run_writes_each_command_then_the_request(monkeypatch,
                                                  fake_shim):  # noqa: F811
    """As for s_client: the first command waits for the line gnutls-cli
    prints once its handshake is over, before it reads its input (it
    takes a command and the request in one read too: host test)."""
    import re
    text = _fixture("gnutls_cli_tls13.txt")
    job = _Job(text=text.split("--- stderr ---")[0])
    monkeypatch.setattr("pyte.tools._tlsresult.time.sleep",
                        lambda s: job.events.append(("pause", s)))
    opts = ClientOpts(host="h", commands=("key_update", "renegotiate"))
    with gnutls.run(_Pco(job), opts) as c:
        c.wait()
    assert job.events == [("ready", 15.0), ("send", b"^rekey^\n"),
                          ("pause", 1.0), ("send", b"^renegotiate^\n"),
                          ("pause", 1.0),
                          ("send", b"GET / HTTP/1.0\r\n\r\n")]
    ready, = job.stdout.ready
    first = re.search(ready.regex, text, re.MULTILINE)
    assert text[first.start():].startswith("- Simple Client Mode:")


def test_run_writes_nothing_to_a_client_that_ended_in_its_handshake(
        fake_shim):  # noqa: F811
    job = _Job(JobStatus(StatusKind.EXITED, 1), ready="ended")
    opts = ClientOpts(host="h", commands=("key_update",))
    with gnutls.run(_Pco(job), opts) as c:
        assert not c.wait().completed
    assert job.events == [("ready", 15.0)]


@pytest.mark.parametrize("name,version", [
    ("gnutls_cli_resume13.txt", "TLS1.3"),
    ("gnutls_cli_resume12.txt", "TLS1.2")])
def test_parse_resumed_session_describes_the_second(name, version):
    res = gnutls._parse(_fixture(name), rc=0)
    assert res.completed and res.reused is True
    assert res.version == version
    assert res.response.startswith(b"HTTP/1.0 200")
    assert res.cipher.endswith("-(AES-256-GCM)")
    assert b"Connecting again" not in res.response
    # The leaf is the one the first session printed.
    assert res.peer_cert[:1] == b"\x30"


def test_parse_resume_that_did_a_full_handshake_is_not_reused():
    text = _fixture("gnutls_cli_resume12.txt").replace(
        "- Resume Handshake was completed\n*** This is a resumed session\n",
        "- Handshake was completed\n")
    res = gnutls._parse(text, rc=0)
    assert res.completed and res.reused is False


def test_parse_resume_says_the_first_session_and_that_the_second_started():
    res = gnutls._parse(_fixture("gnutls_cli_resume13.txt"), rc=0,
                        resume=True)
    assert (res.first_completed, res.second_started) == (True, True)
    assert res.completed and res.reused is True


def test_parse_a_resume_whose_first_session_left_no_ticket():
    """Under TLS 1.3 gnutls-cli --waitresumption waits for a ticket of
    the first session; a server that sends none leaves it waiting until
    it is stopped (host test, ``s_server -num_tickets 0``).  Its first
    session completed -- it printed the session description, though not
    its "Handshake was completed" -- and no second session started: none
    is described, the first's certificate is still the one printed."""
    res = gnutls._parse(_fixture("gnutls_cli_resume13_no_ticket.txt"),
                        rc=None, resume=True)
    assert (res.first_completed, res.second_started) == (True, False)
    assert not res.completed and res.response == b""
    assert (res.version, res.cipher, res.reused, res.alpn) == (None,) * 4
    assert res.peer_cert[:1] == b"\x30" and res.rc is None


def test_parse_a_resume_to_a_server_that_keeps_no_session():
    """TLS 1.2, a server with no tickets and no session cache (host
    test): the second session starts, does a full handshake (the tool
    still says "Resume Handshake was completed") and gets the page."""
    res = gnutls._parse(_fixture("gnutls_cli_resume12_no_session.txt"),
                        rc=0, resume=True)
    assert (res.first_completed, res.second_started) == (True, True)
    assert res.completed and res.reused is False
    assert res.version == "TLS1.2"


def test_parse_a_resume_whose_first_session_failed_after_its_certificate():
    """The certificate is printed while the handshake runs: one printed
    is no first session completed."""
    text = _fixture("gnutls_cli_tls13.txt")
    text = text[:text.index("- Description:")] + (
        "--- stderr ---\n*** Fatal error: A TLS fatal alert has been "
        "received.\n")
    res = gnutls._parse(text, rc=1, resume=True)
    assert res.peer_cert[:1] == b"\x30"
    assert (res.first_completed, res.second_started) == (False, False)
    assert not res.completed and res.version is None
    refused = gnutls._parse(_fixture("gnutls_cli_refused.txt"), rc=1,
                            resume=True)
    assert (refused.first_completed, refused.second_started) == (False, False)


def test_parse_a_run_of_one_session_says_no_first_or_second():
    res = gnutls._parse(_fixture("gnutls_cli_tls13.txt"), rc=0)
    assert (res.first_completed, res.second_started) == (None, None)
    assert res.second_cert is None


def _pems(text):
    import base64
    import re
    return [base64.b64decode("".join(m.group(1).split()))
            for m in re.finditer(r"-----BEGIN CERTIFICATE-----(.*?)"
                                 r"-----END CERTIFICATE-----", text, re.S)]


def test_parse_the_certificate_of_a_second_session_that_was_a_full_handshake():
    """A second session that resumed nothing does a full handshake and
    prints its own certificate after "Connecting again" (host test, a
    server that keeps no session): a reading of its own, beside the
    first session's."""
    text = _fixture("gnutls_cli_resume12_no_session.txt")
    first, second = _pems(text)
    res = gnutls._parse(text, rc=0, resume=True)
    assert res.peer_cert == first and res.second_cert == second


@pytest.mark.parametrize("name", ["gnutls_cli_resume13.txt",
                                  "gnutls_cli_resume12.txt",
                                  "gnutls_cli_resume13_no_ticket.txt"])
def test_parse_a_resumed_or_missing_second_session_has_no_certificate(name):
    res = gnutls._parse(_fixture(name), rc=0, resume=True)
    assert res.second_cert is None and res.peer_cert[:1] == b"\x30"


def test_run_reads_a_resume_run_as_two_sessions(fake_shim):  # noqa: F811
    job = _HungJob(_fixture("gnutls_cli_resume13_no_ticket.txt").split(
        "--- stderr ---")[0])
    with gnutls.run(_Pco(job), ClientOpts(host="h", resume=True)) as c:
        res = c.wait(timeout=0.1)
    assert job.stopped and res.rc is None
    assert (res.first_completed, res.second_started) == (True, False)


def test_parse_a_single_new_session_is_not_reused():
    res = gnutls._parse(_fixture("gnutls_cli_tls13.txt"), rc=0)
    assert res.reused is False


def test_parse_no_session_has_no_reused():
    res = gnutls._parse(_fixture("gnutls_cli_refused.txt"), rc=1)
    assert res.reused is None and res.alpn is None and res.stapled is None
    assert res.acted == () and res.early_data is None


def test_parse_early_data_failure_is_what_the_tool_says():
    res = gnutls._parse(_fixture("gnutls_cli_early.txt"), rc=1)
    assert not res.completed and res.early_data is None
    assert res.stderr_tail == "error sending early data"


def test_parse_alpn_chosen():
    text = _fixture("gnutls_cli_tls13.txt").replace(
        "- Handshake was completed\n",
        "- Application protocol: h2\n- Handshake was completed\n", 1)
    assert gnutls._parse(text, rc=0).alpn == "h2"
    assert gnutls._parse(_fixture("gnutls_cli_tls13.txt"), rc=0).alpn is None


def test_parse_alpn_in_the_page_is_not_the_negotiated_one():
    text = _fixture("gnutls_cli_tls13.txt").replace(
        "</pre>", "- Application protocol: nope\n</pre>")
    assert gnutls._parse(text, rc=0).alpn is None


_OPTS = "- Options: extended master secret, safe renegotiation,"


def _with_options(options):
    text = _fixture("gnutls_cli_tls13.txt")
    return text.replace("- Options:\n", options + "\n", 1)


def test_parse_stapled_from_the_options_line():
    assert gnutls._parse(_with_options(
        _OPTS + " OCSP status request[ignored],"), rc=0).stapled is True
    assert gnutls._parse(_with_options(
        _OPTS + " OCSP status request,"), rc=0).stapled is True
    assert gnutls._parse(_with_options(_OPTS), rc=0).stapled is False


def test_parse_stapled_for_a_client_that_made_no_session():
    res = gnutls._parse(_fixture("gnutls_cli_refused.txt"), rc=1)
    assert res.stapled is None


def test_parse_rekey_is_acted_and_not_response():
    res = gnutls._parse(_fixture("gnutls_cli_rekey.txt"), rc=0)
    assert res.completed and res.acted == ("key_update",)
    assert res.response.startswith(b"HTTP/1.0 200")


def test_parse_renegotiation_is_acted_and_not_response():
    res = gnutls._parse(_fixture("gnutls_cli_renegotiate.txt"), rc=0)
    assert res.completed and res.acted == ("renegotiate",)
    assert res.response.startswith(b"HTTP/1.0 200")
    assert res.peer_cert[:1] == b"\x30"


def test_parse_renegotiation_the_server_refused():
    """A server that allows no renegotiation answers it with warning
    alerts, which gnutls-cli prints after the Simple Client Mode line,
    and then fails (host test): no response and no act, the failure in
    stderr_tail."""
    res = gnutls._parse(_fixture("gnutls_cli_renegotiation_refused.txt"),
                        rc=1)
    assert res.response == b""
    assert not res.completed and res.acted == ()
    assert res.peer_cert[:1] == b"\x30"
    assert res.stderr_tail.endswith(
        "*** ReHandshake has failed\nGnuTLS error: GnuTLS internal error.")


def test_parse_keeps_body_lines_that_only_start_like_an_alert():
    text = ("- Description: (TLS1.2-X.509)-(AES-128-GCM)\n"
            "- Handshake was completed\n\n- Simple Client Mode:\n\n"
            "HTTP/1.0 200 ok\n\n"
            "*** Received alert [100]: No renegotiation is allowed\n"
            "*** Received alert [100] in the page\n"
            "--- stderr ---\n")
    assert gnutls._parse(text, rc=0).response == (
        b"HTTP/1.0 200 ok\n\n*** Received alert [100] in the page\n")


def test_parse_rekey_failure_is_not_acted():
    text = _fixture("gnutls_cli_tls13.txt").replace(
        "--- stderr ---\n",
        "--- stderr ---\n*** Rekey has failed: The request is invalid.\n")
    res = gnutls._parse(text, rc=1)
    assert res.acted == ()
    assert "Rekey has failed" in res.stderr_tail


def test_parse_acted_lines_in_the_page_are_not_acts():
    text = _fixture("gnutls_cli_tls13.txt").replace(
        "</pre>", "- Rekey was completed\n</pre>")
    assert gnutls._parse(text, rc=0).acted == ()


@pytest.mark.parametrize("status,stapled", [(False, None), (True, False)])
def test_run_stapled_is_a_reading_only_when_status_was_asked(
        fake_shim, status, stapled):  # noqa: F811
    job = _Job(text=_fixture("gnutls_cli_tls13.txt").split(
        "--- stderr ---")[0])
    with gnutls.run(_Pco(job), ClientOpts(host="h", status=status)) as c:
        res = c.wait()
    assert res.stapled is stapled


# -- hold: a client that keeps its request until told ------------------------


def test_hold_writes_nothing_at_launch(fake_shim):  # noqa: F811
    job = _Job(text=_fixture("gnutls_cli_tls13.txt").split("--- stderr ---")[0])
    with gnutls.run(_Pco(job), ClientOpts(host="h", hold=True)):
        pass
    assert job.stdin.sent == []
    assert [e for e in job.events if e[0] == "send"] == []


def test_release_writes_the_request_once(fake_shim):  # noqa: F811
    job = _Job(text=_fixture("gnutls_cli_tls13.txt").split("--- stderr ---")[0])
    with gnutls.run(_Pco(job), ClientOpts(host="h", hold=True)) as c:
        c.release()
        assert job.stdin.sent == [b"GET / HTTP/1.0\r\n\r\n"]
        with pytest.raises(RuntimeError, match="released"):
            c.release()
        assert c.wait().completed
    assert job.stdin.sent == [b"GET / HTTP/1.0\r\n\r\n"]


def test_release_writes_commands_then_the_request(monkeypatch,
                                                  fake_shim):  # noqa: F811
    job = _Job(text=_fixture("gnutls_cli_tls13.txt").split("--- stderr ---")[0])
    monkeypatch.setattr("pyte.tools._tlsresult.time.sleep",
                        lambda s: job.events.append(("pause", s)))
    opts = ClientOpts(host="h", hold=True,
                      commands=("key_update", "renegotiate"))
    with gnutls.run(_Pco(job), opts) as c:
        assert c.handshake_over()
        assert [e for e in job.events if e[0] == "send"] == []
        c.release()
        c.wait()
    # The handshake line was waited for once, by handshake_over().
    assert [e for e in job.events if e[0] in ("ready", "send", "pause")] == [
        ("ready", 15.0), ("send", b'^rekey^\n'), ("pause", 1.0),
        ("send", b'^renegotiate^\n'), ("pause", 1.0),
        ("send", b"GET / HTTP/1.0\r\n\r\n")]


def test_wait_before_release_raises(fake_shim):  # noqa: F811
    job = _Job()
    with gnutls.run(_Pco(job), ClientOpts(host="h", hold=True)) as c:
        with pytest.raises(RuntimeError, match="release"):
            c.wait()


def test_handshake_over_false_when_the_tool_ended(fake_shim):  # noqa: F811
    job = _Job(JobStatus(StatusKind.EXITED, 1), ready="ended")
    with gnutls.run(_Pco(job), ClientOpts(host="h", hold=True)) as c:
        assert c.handshake_over(timeout=2.0) is False
        assert c.handshake_over() is False      # kept, not waited again
        c.release()
        assert not c.wait().completed
    assert [e for e in job.events if e[0] == "ready"] == [("ready", 2.0)]
    said = " ".join(fake_shim.texts(fake_shim.TE_LL_RING))
    assert "ended before its handshake was over" in said


def test_hold_refuses_early_data(fake_shim):  # noqa: F811
    job = _Job()
    opts = ClientOpts(host="h", hold=True, early_data="/tmp/e", resume=True)
    with pytest.raises(ValueError, match="early data"), \
            gnutls.run(_Pco(job), opts):
        pass
    assert not job.started


def test_client_argv_record_options():
    from pyte.tools.gnutls import ClientOpts
    argv = ClientOpts(host="h", recordsize=512,
                      post_handshake_auth=True).argv()
    assert argv[argv.index("--recordsize") + 1] == "512"
    assert "--post-handshake-auth" in argv
    plain = ClientOpts(host="h").argv()
    assert not any(a.startswith("--recordsize") for a in plain)
    assert "--post-handshake-auth" not in plain
