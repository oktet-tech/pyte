# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Konstantin Ushakov
"""pyte.tools._clientserver unit tests (offline, fake pco/job)."""
import signal
import types

import pytest

from pyte.testing import fake_shim  # noqa: F401
from pyte.tools._clientserver import Endpoint, serve


class FakeChannel:
    def __init__(self):
        self.logged = None

    def log(self, level=None):
        self.logged = level


class FakeJob:
    def __init__(self):
        self.events = []
        self.stderr = FakeChannel()
        self.stop_signal = None

    def start(self):
        self.events.append("start")

    def stop(self, *a, **k):
        self.events.append("stop")
        self.stop_signal = k.get("signal")

    def destroy(self, *a, **k):
        self.events.append("destroy")


class FakePco:
    def __init__(self, job):
        self._job = job
        self.created = None
        self.slept = None

    def job(self, program, args=None):
        self.created = (program, args)
        return self._job

    def sleep(self, seconds):
        self.slept = seconds


def test_serve_lifecycle_and_endpoint():
    job = FakeJob()
    pco = FakePco(job)
    with serve(pco, "iperf3", ["-s", "-J"],
               host="127.0.0.1", port=5201, ready_delay=0.5) as ep:
        assert ep == Endpoint("127.0.0.1", 5201)
        assert pco.created == ("iperf3", ["-s", "-J"])
        assert job.events == ["start"]      # started, not yet stopped
        assert pco.slept == 0.5             # readiness wait happened
    # teardown on exit: stop then destroy
    assert job.events == ["start", "stop", "destroy"]


def test_serve_stops_with_documented_sigint_default():
    job = FakeJob()
    pco = FakePco(job)
    with serve(pco, "iperf3", ["-s"], host="h", port=1, ready_delay=0):
        pass
    assert job.stop_signal == signal.SIGINT


def test_serve_stops_with_explicit_term_signal():
    job = FakeJob()
    pco = FakePco(job)
    with serve(pco, "netserver", [], host="h", port=1, ready_delay=0,
               term=signal.SIGKILL):
        pass
    assert job.stop_signal == signal.SIGKILL


def test_serve_destroys_on_start_failure():
    job = FakeJob()

    def boom():
        raise RuntimeError("start failed")
    job.start = boom
    pco = FakePco(job)

    with pytest.raises(RuntimeError, match="start failed"), \
            serve(pco, "iperf3", ["-s"], host="h", port=1, ready_delay=0):
        pass
    assert "destroy" in job.events     # cleaned up despite start failure


def test_serve_destroys_job_on_baseexception_during_start():
    """A8: serve() must catch BaseException like _tool.launch() does,
    so a Ctrl-C (KeyboardInterrupt) during start() still destroys the
    job instead of leaking it."""
    job = FakeJob()

    def boom():
        raise KeyboardInterrupt()
    job.start = boom
    pco = FakePco(job)

    with pytest.raises(KeyboardInterrupt), \
            serve(pco, "iperf3", ["-s"], host="h", port=1, ready_delay=0):
        pass
    assert "destroy" in job.events


def test_start_failure_preserves_identity_when_destroy_also_fails():
    """A destroy() failure while tearing down a failed start() must not
    replace the real bring-up failure."""
    boom = RuntimeError("start failed")
    job = FakeJob()

    def bad_start():
        raise boom
    job.start = bad_start

    def bad_destroy(*a, **k):
        job.events.append("destroy")
        raise RuntimeError("destroy failed")
    job.destroy = bad_destroy

    pco = FakePco(job)
    with pytest.raises(RuntimeError) as info, \
            serve(pco, "iperf3", ["-s"], host="h", port=1, ready_delay=0):
        pass
    assert info.value is boom            # identity, not a message match
    assert info.value.cleanup_errors     # destroy failure attached
    assert "destroy" in job.events


def test_readiness_delay_failure_destroys_the_server_job():
    """pco.sleep() is an RPC and can fail; the started job used to leak
    between the bring-up guard and the yield guard."""
    job = FakeJob()
    pco = FakePco(job)

    def _boom(seconds):
        raise RuntimeError("sleep RPC failed")

    pco.sleep = _boom
    with pytest.raises(RuntimeError, match="sleep RPC failed"), \
            serve(pco, "srv", [], host="h", port=1, ready_delay=1.0):
        pass
    assert "destroy" in job.events


class _ReadableChannel(FakeChannel):
    """A stderr that takes a readable filter which also logs.  As the
    real one, it is read to its end only once the job ended (its eos);
    for a job still running ``read_all`` times out and ``drain`` hands
    what is queued."""

    def __init__(self, text="", job=None):
        super().__init__()
        self.text = text
        self.job = job
        self.filters = []

    def attach_filter(self, name=None, readable=True, log_level=None, **kw):
        self.filters.append((readable, log_level))
        return types.SimpleNamespace(read_all=self._read_all,
                                     drain=self._drain)

    def _read_all(self, timeout=None):
        if self.job is not None and self.job.status is None:
            from pyte.errors import TimeoutError as TeTimeoutError
            raise TeTimeoutError(0, "no eos")
        return self.text

    def _drain(self, timeout=0):
        return [types.SimpleNamespace(raw=self.text.encode(),
                                      data=self.text)] if self.text else []


class _EndedJob(FakeJob):
    """A server that exited before its readiness delay was over."""

    def __init__(self, status, text=""):
        super().__init__()
        self.stderr = _ReadableChannel(text, self)
        self.status = status

    def wait(self, timeout=None):
        self.events.append(("wait", timeout))
        if self.status is None:
            from pyte.errors import TimeoutError as TeTimeoutError
            raise TeTimeoutError(0, "still running")
        return self.status


def test_serve_logs_stderr_at_warn_by_default_and_at_the_level_given():
    job = FakeJob()
    with serve(FakePco(job), "iperf3", ["-s"], host="h", port=1,
               ready_delay=0):
        pass
    assert job.stderr.logged == "WARN"
    job = FakeJob()
    with serve(FakePco(job), "iperf3", ["-s"], host="h", port=1,
               ready_delay=0, log_level="RING"):
        pass
    assert job.stderr.logged == "RING"


def test_serve_checks_the_server_alive_after_the_delay_when_asked():
    from pyte.errors import OpensslError
    from pyte.job import JobStatus, StatusKind
    job = _EndedJob(JobStatus(StatusKind.EXITED, 1),
                    "line 1\nAddress already in use\nunable to bind\n")
    pco = FakePco(job)
    with pytest.raises(OpensslError, match="unable to bind") as info, \
            serve(pco, "sh", [], host="h", port=443, ready_delay=1.0,
                  log_level="RING", ended_error=OpensslError):
        pytest.fail("the block runs for a server that ended")
    assert info.value.stderr_tail.endswith("unable to bind")
    assert "Address already in use" in info.value.stderr_tail
    assert job.stderr.filters == [(True, "RING")]
    assert pco.slept == 1.0 and ("wait", 0) in job.events
    assert "destroy" in job.events


def test_serve_a_server_still_running_after_the_delay_is_served():
    from pyte.errors import OpensslError
    job = _EndedJob(None)
    with serve(FakePco(job), "sh", [], host="h", port=443, ready_delay=1.0,
               ended_error=OpensslError) as ep:
        assert ep == Endpoint("h", 443)
    assert job.events[-2:] == ["stop", "destroy"]
    assert job.stderr.filters == [(True, "WARN")]


def test_serve_does_not_check_the_server_unless_asked():
    job = _EndedJob(None)
    with serve(FakePco(job), "iperf3", ["-s"], host="h", port=1,
               ready_delay=0):
        pass
    assert ("wait", 0) not in job.events and job.stderr.filters == []


# -- readiness on the line a server prints once it listens -------------------

class _LineChannel(FakeChannel):
    """A stdout whose ready filter passes the line (``"said"``), sees the
    output end first (``"ended"``) or nothing in time (``"never"``)."""

    def __init__(self, job, mode):
        super().__init__()
        self.job, self.mode = job, mode
        self.regexes = []

    def attach_filter(self, name=None, readable=True, log_level=None,
                      regex=None, **kw):
        self.regexes.append(regex)
        return types.SimpleNamespace(receive=self._receive)

    def _receive(self, timeout=None):
        self.job.events.append(("ready", timeout))
        if self.mode == "never":
            from pyte.errors import TimeoutError as TeTimeoutError
            raise TeTimeoutError(0, "nothing came")
        return types.SimpleNamespace(eos=self.mode == "ended")


class _ListeningJob(_EndedJob):
    def __init__(self, mode, status=None, text=""):
        super().__init__(status, text)
        self.stdout = _LineChannel(self, mode)


class _QuietPco(FakePco):
    ta = "Agt_B"

    def job(self, program, args=None, quiet=False):
        self.created = (program, args, quiet)
        return self._job


def test_serve_waits_for_the_line_the_server_prints_once_it_listens():
    """No fixed delay: the block starts as soon as the server says it
    listens, a line its stdout filter matches."""
    from pyte.errors import OpensslError
    job = _ListeningJob("said")
    pco = _QuietPco(job)
    with serve(pco, "openssl", ["s_server"], host="h", port=443,
               ready=r"^ACCEPT$", ready_timeout=7.0, quiet=True,
               ended_error=OpensslError) as ep:
        assert ep == Endpoint("h", 443)
        assert job.events == ["start", ("ready", 7.0)]
    assert job.stdout.regexes == [r"^ACCEPT$"]
    assert pco.slept is None
    assert pco.created == ("openssl", ["s_server"], True)


def test_serve_a_server_that_ended_before_it_listened_is_an_error():
    from pyte.errors import OpensslError
    from pyte.job import JobStatus, StatusKind
    job = _ListeningJob("ended", JobStatus(StatusKind.EXITED, 1),
                        "unable to bind\n")
    with pytest.raises(OpensslError, match="ended before it was ready") \
            as info, serve(_QuietPco(job), "openssl", [], host="h",
                           port=443, ready=r"^ACCEPT$",
                           ended_error=OpensslError):
        pytest.fail("the block runs for a server that ended")
    assert info.value.stderr_tail == "unable to bind"
    assert "destroy" in job.events


def test_serve_a_server_that_never_says_it_listens_names_tool_and_host(
        fake_shim):  # noqa: F811
    from pyte.errors import OpensslError
    job = _ListeningJob("never", None, "still thinking\n")
    with pytest.raises(OpensslError) as info, \
            serve(_QuietPco(job), "openssl", [], host="10.0.0.2", port=443,
                  ready=r"^ACCEPT$", ready_timeout=3.0,
                  ended_error=OpensslError):
        pytest.fail("the block runs for a server that is not listening")
    text = str(info.value)
    assert "openssl" in text and "10.0.0.2:443" in text and "Agt_B" in text
    assert "within 3.0 s" in text and "still thinking" in text
    assert job.events[-1] == "destroy"


def test_serve_is_not_quiet_unless_asked():
    job = FakeJob()
    pco = FakePco(job)
    with serve(pco, "iperf3", ["-s"], host="h", port=1, ready_delay=0):
        pass
    assert pco.created == ("iperf3", ["-s"])
    pco = _QuietPco(FakeJob())
    with serve(pco, "iperf3", ["-s"], host="h", port=1, ready_delay=0,
               quiet=True):
        pass
    assert pco.created == ("iperf3", ["-s"], True)


class _ReapedLateJob(_ListeningJob):
    """A server whose output ended before the agent reaped it: a wait
    of 0 still finds it running, a short wait finds it ended."""

    def __init__(self, status, text=""):
        super().__init__("ended", status, text)

    def wait(self, timeout=None):
        self.events.append(("wait", timeout))
        if not timeout:
            from pyte.errors import TimeoutError as TeTimeoutError
            raise TeTimeoutError(0, "still running")
        return self.status


def test_serve_a_server_whose_output_ended_before_it_was_reaped_ended(
        fake_shim):  # noqa: F811
    """The end of its output is the server's end: a short wait for its
    exit, so the error says it ended, how and why -- not that it did
    not get to listen in its time."""
    from pyte.errors import OpensslError
    from pyte.job import JobStatus, StatusKind
    job = _ReapedLateJob(JobStatus(StatusKind.EXITED, 1),
                         "Address already in use\n")
    with pytest.raises(OpensslError, match="ended before it was ready") \
            as info, serve(_QuietPco(job), "openssl", [], host="h",
                           port=443, ready=r"^ACCEPT$",
                           ended_error=OpensslError):
        pytest.fail("the block runs for a server that ended")
    assert "exited(1)" in str(info.value)
    assert info.value.stderr_tail == "Address already in use"
