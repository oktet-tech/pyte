# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Konstantin Ushakov
"""pyte.tools._clientserver unit tests (offline, fake pco/job)."""
import signal

import pytest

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

    with pytest.raises(RuntimeError, match="start failed"):
        with serve(pco, "iperf3", ["-s"], host="h", port=1, ready_delay=0):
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

    with pytest.raises(KeyboardInterrupt):
        with serve(pco, "iperf3", ["-s"], host="h", port=1, ready_delay=0):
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
    with pytest.raises(RuntimeError) as info:
        with serve(pco, "iperf3", ["-s"], host="h", port=1, ready_delay=0):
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
    with pytest.raises(RuntimeError, match="sleep RPC failed"):
        with serve(pco, "srv", [], host="h", port=1, ready_delay=1.0):
            pass
    assert "destroy" in job.events


def test_serve_is_not_quiet_unless_asked():
    class QuietPco(FakePco):
        def job(self, program, args=None, quiet=False):
            self.created = (program, args, quiet)
            return self._job

    pco = FakePco(FakeJob())
    with serve(pco, "iperf3", ["-s"], host="h", port=1, ready_delay=0):
        pass
    assert pco.created == ("iperf3", ["-s"])
    pco = QuietPco(FakeJob())
    with serve(pco, "iperf3", ["-s"], host="h", port=1, ready_delay=0,
               quiet=True):
        pass
    assert pco.created == ("iperf3", ["-s"], True)
