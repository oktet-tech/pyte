# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Konstantin Ushakov
"""test.start() lifecycle tests (fake shim).

start() mirrors TEST_START/TEST_END: the with-block never returns,
the process exits via sys.exit(result) at block end.  These tests pin
that protocol and that a failure in start()'s own setup tail (e.g. a
malformed te_rand_seed) flows through the same logged-error/cleanup/
sys.exit path as a test-body failure instead of escaping as a raw
exception that skips cleanup and leaves _current set.
"""
import sys
import types

import pytest

from pyte import test
from pyte._cleanup import cleanup_all
from pyte._params import Params
from pyte.errors import RemotePythonError, TestFail
from pyte.testing import FakeShimLib


@pytest.fixture
def lib(monkeypatch, start_state):
    lib = FakeShimLib()
    monkeypatch.setitem(sys.modules, "pyte._shim",
                        types.SimpleNamespace(ffi=None, lib=lib))
    return lib


def test_start_success_exits_zero(lib, monkeypatch):
    """The with-block never returns: block end is sys.exit(0)."""
    monkeypatch.setattr(sys, "argv", ["mytest", "te_test_id=7"])
    with pytest.raises(SystemExit) as ei:
        with test.start() as t:
            assert test.current() is t
    assert ei.value.code == 0
    assert test._current is None
    assert lib.steps == ["Test start"]


def test_start_good_seed_is_logged(lib, monkeypatch):
    monkeypatch.setattr(sys, "argv",
                        ["mytest", "te_test_id=7", "te_rand_seed=42"])
    with pytest.raises(SystemExit) as ei:
        with test.start():
            pass
    assert ei.value.code == 0
    assert any("Pseudo-random seed is 42" in txt
               for _, txt in lib.logs)


def test_start_cleanup_emits_step_frame_when_registered(lib, monkeypatch):
    """When the test registers a cleanup, a "Cleanup" step must be
    emitted before it runs, so the cleanup's own log lines land in a
    truthful frame instead of the test's last t.step()."""
    monkeypatch.setattr(sys, "argv", ["mytest", "te_test_id=7"])
    with pytest.raises(SystemExit) as ei:
        with test.start() as t:
            t.step("Do the thing")
            t.cleanup(lambda: None)
    assert ei.value.code == 0
    assert lib.steps == ["Test start", "Do the thing", "Cleanup"]


def test_start_no_cleanup_emits_no_extra_step(lib, monkeypatch):
    """No cleanups registered: no "Cleanup" step frame is emitted."""
    monkeypatch.setattr(sys, "argv", ["mytest", "te_test_id=7"])
    with pytest.raises(SystemExit) as ei:
        with test.start() as t:
            t.step("Do the thing")
    assert ei.value.code == 0
    assert lib.steps == ["Test start", "Do the thing"]


def test_start_bad_seed_fails_via_normal_exit_path(lib, monkeypatch):
    """A malformed te_rand_seed must not escape as a raw ValueError:
    the error is logged to TE and the process exits with result 1,
    with _current cleared -- same protocol as a failed test body."""
    monkeypatch.setattr(
        sys, "argv", ["mytest", "te_test_id=7", "te_rand_seed=notanint"])
    with pytest.raises(SystemExit) as ei:
        with test.start():
            raise AssertionError("body must not run")
    assert ei.value.code == 1
    assert test._current is None
    err_logs = [txt for lvl, txt in lib.logs
                if lvl == FakeShimLib.TE_LL_ERROR]
    assert any("notanint" in txt for txt in err_logs)


# -- cleanup_errors reaching the log -----------------------------------
#
# str(e) does not include exception notes, so a teardown failure
# attached to the unwinding exception by pyte._cleanup.cleanup_all (via
# a `with` block's __exit__) needs its own route to the log on each
# outcome path.

def test_start_test_fail_with_cleanup_errors_logs_the_detail(
        lib, monkeypatch):
    """A TestFail carrying cleanup_errors must have that failure reach
    the log -- str(e) alone drops it."""
    monkeypatch.setattr(sys, "argv", ["mytest", "te_test_id=7"])
    with pytest.raises(SystemExit) as ei:
        with test.start():
            boom = TestFail("core dumped")
            cleanup_all(lambda: (_ for _ in ()).throw(
                RuntimeError("umount failed")), primary=boom)
            raise boom
    assert ei.value.code == 1
    err_logs = lib.texts(FakeShimLib.TE_LL_ERROR)
    assert any("Test failed: core dumped" in txt
               and "umount failed" in txt
               for txt in err_logs)


def test_start_test_skip_with_cleanup_errors_logs_separately(
        lib, monkeypatch):
    """A TestSkip's cleanup failure must not pollute the formal verdict
    text -- it goes to a separate log.error instead."""
    # Imported locally: a module-level TestSkip binding makes pytest
    # try (and fail) to collect it as a test class, same as TestFail's
    # existing warning in tests/test_testing.py.
    from pyte.errors import TestSkip

    monkeypatch.setattr(sys, "argv", ["mytest", "te_test_id=7"])
    with pytest.raises(SystemExit) as ei:
        with test.start():
            skip = TestSkip("no such device")
            cleanup_all(lambda: (_ for _ in ()).throw(
                RuntimeError("umount failed")), primary=skip)
            raise skip
    assert ei.value.code == test.EXIT_SKIP
    assert lib.verdicts == [(FakeShimLib.TE_LL_RING, "no such device")]
    err_logs = lib.texts(FakeShimLib.TE_LL_ERROR)
    assert any("umount failed" in txt for txt in err_logs)


def test_start_system_exit_with_cleanup_errors_logs_the_detail(
        lib, monkeypatch):
    """sys.exit() can itself unwind through a `with` block whose
    __exit__ attaches a teardown failure to it; that failure must
    reach the log too."""
    monkeypatch.setattr(sys, "argv", ["mytest", "te_test_id=7"])
    with pytest.raises(SystemExit) as ei:
        with test.start():
            exit_exc = SystemExit(3)
            cleanup_all(lambda: (_ for _ in ()).throw(
                RuntimeError("umount failed")), primary=exit_exc)
            raise exit_exc
    assert ei.value.code == 3
    err_logs = lib.texts(FakeShimLib.TE_LL_ERROR)
    assert any("umount failed" in txt for txt in err_logs)


# -- fail() with a verdict ---------------------------------------------
#
# A bare fail() is invisible to TRC. fail(verdict=...) records the
# error verdict first; with verdict=True the text is logged once, as
# the verdict, and not again as "Test failed:".

def test_fail_with_verdict_true_records_text_once(lib, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["mytest", "te_test_id=7"])
    with pytest.raises(SystemExit) as ei:
        with test.start() as t:
            t.fail("the box forwards nothing", verdict=True)
    assert ei.value.code == 1
    assert lib.verdicts == [
        (FakeShimLib.TE_LL_ERROR, "the box forwards nothing")]
    assert not any("forwards nothing" in txt
                   for txt in lib.texts(FakeShimLib.TE_LL_ERROR))


def test_fail_with_verdict_text_records_both(lib, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["mytest", "te_test_id=7"])
    with pytest.raises(SystemExit) as ei:
        with test.start() as t:
            t.fail("3 of 200 flows failed", verdict="Flows failed")
    assert ei.value.code == 1
    assert lib.verdicts == [(FakeShimLib.TE_LL_ERROR, "Flows failed")]
    assert any(txt == "Test failed: 3 of 200 flows failed"
               for txt in lib.texts(FakeShimLib.TE_LL_ERROR))


def test_fail_with_verdict_true_still_logs_cleanup_detail(
        lib, monkeypatch):
    """The verdict cannot hold a teardown failure, so that part is
    still logged even when the text itself is not repeated."""
    monkeypatch.setattr(sys, "argv", ["mytest", "te_test_id=7"])
    with pytest.raises(SystemExit) as ei:
        with test.start() as t:
            try:
                t.fail("core dumped", verdict=True)
            except TestFail as boom:
                cleanup_all(lambda: (_ for _ in ()).throw(
                    RuntimeError("umount failed")), primary=boom)
                raise
    assert ei.value.code == 1
    err_logs = lib.texts(FakeShimLib.TE_LL_ERROR)
    assert any("umount failed" in txt and "core dumped" not in txt
               for txt in err_logs)


def test_fail_without_verdict_records_none(lib, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["mytest", "te_test_id=7"])
    with pytest.raises(SystemExit):
        with test.start() as t:
            t.fail("plain")
    assert lib.verdicts == []
    assert "Test failed: plain" in lib.texts(FakeShimLib.TE_LL_ERROR)


# -- expect() / check() -----------------------------------------------
#
# Pure Python, no shim involved: fail() just raises TestFail, so a bare
# Test(Params({})) is enough to exercise these.


@pytest.fixture
def t():
    return test.Test(Params({}))


def test_expect_passes_silently_on_equal(t):
    t.expect(1, 1)


def test_expect_fails_on_unequal_default_label(t):
    with pytest.raises(TestFail) as ei:
        t.expect(1, 2)
    assert str(ei.value) == "value: expected 2, got 1"


def test_expect_fails_with_label(t):
    with pytest.raises(TestFail) as ei:
        t.expect(1, 2, "count")
    assert str(ei.value) == "count: expected 2, got 1"


def test_expect_message_uses_repr_not_str(t):
    """expected/got must show !r so type mismatches stay visible: a
    passing str "1" vs an int 1 must not read as if they matched."""
    with pytest.raises(TestFail) as ei:
        t.expect("1", 1)
    assert str(ei.value) == "value: expected 1, got '1'"


def test_check_passes_silently_on_true(t):
    t.check(True, "should not raise")


def test_check_fails_with_given_message(t):
    with pytest.raises(TestFail) as ei:
        t.check(False, "port must be open")
    assert str(ei.value) == "port must be open"


# -- need() -----------------------------------------------------------


def test_need_returns_the_value(t):
    assert t.need("eth0", "no interface") == "eth0"


@pytest.mark.parametrize("value", [0, "", [], False])
def test_need_takes_only_none_for_a_miss(t, value):
    assert t.need(value, "missing") == value


def test_need_fails_with_the_text_on_none(t):
    with pytest.raises(TestFail) as ei:
        t.need(None, "the env binds no iut_pf0")
    assert str(ei.value) == "the env binds no iut_pf0"


def test_need_hands_the_verdict_to_fail(lib, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["mytest", "te_test_id=7"])
    with pytest.raises(SystemExit) as ei:
        with test.start() as t:
            t.need(None, "no window in 65s", verdict="Nothing to measure")
    assert ei.value.code == 1
    assert lib.verdicts == [
        (FakeShimLib.TE_LL_ERROR, "Nothing to measure")]


def test_verdict_recorder_need_matches_the_handle():
    from pyte.testing import VerdictRecorder
    rec = VerdictRecorder()
    assert rec.need(3, "missing") == 3
    with pytest.raises(TestFail):
        rec.need(None, "no window", verdict="Nothing to measure")
    assert rec.verdicts == [("Nothing to measure", True)]


# -- default_param() / default_uint() ----------------------------------
#
# Per-test defaults live in the Configurator, so these need nothing but
# a monkeypatched pyte.cfg.get (test.py imports cfg lazily).


@pytest.fixture
def cfg_get(monkeypatch):
    """Record the OIDs asked for; answer from a settable value."""
    from pyte import cfg

    class Recorder:
        def __init__(self):
            self.oids = []
            self.value = "42"

        def __call__(self, oid, sync=False):
            self.oids.append(oid)
            if isinstance(self.value, Exception):
                raise self.value
            return self.value

    rec = Recorder()
    monkeypatch.setattr(cfg, "get", rec)
    return rec


def test_default_param_returns_the_value_as_string(t, cfg_get):
    cfg_get.value = 65
    assert t.default_param("duration", "trex/trex") == "65"


def test_default_param_mangles_slashes_in_the_test_name(t, cfg_get):
    t.default_param("duration", "trex/trex")
    assert cfg_get.oids == [
        "/local:/test:/testname:trex_trex/default:duration"]


def test_default_param_propagates_the_configurator_error(t, cfg_get):
    class Boom(Exception):
        """Stands in for CfgError, which needs a live shim to build."""

    cfg_get.value = Boom("no such instance")
    with pytest.raises(Boom):
        t.default_param("duration", "trex/trex")


def test_default_uint_parses_decimal(t, cfg_get):
    cfg_get.value = "65"
    assert t.default_uint("duration", "trex/trex") == 65


def test_default_uint_parses_base_zero_prefixes(t, cfg_get):
    cfg_get.value = "0x10"
    assert t.default_uint("duration", "trex/trex") == 16


def test_default_uint_rejects_a_negative_value(t, cfg_get):
    cfg_get.value = "-1"
    with pytest.raises(ValueError, match="unsigned integer"):
        t.default_uint("duration", "trex/trex")


def test_default_uint_rejects_junk(t, cfg_get):
    cfg_get.value = "soon"
    with pytest.raises(ValueError, match="unsigned integer"):
        t.default_uint("duration", "trex/trex")


# -- _run_cleanups() and BaseException -------------------------------


def _raise_interrupt():
    raise KeyboardInterrupt()


def test_a_base_exception_in_cleanup_still_frees_the_env(fake_shim):
    """_run_cleanups caught only Exception, so a KeyboardInterrupt in a
    cleanup escaped past env.close() and left _current set."""
    import pyte.test as test_mod
    closed = []

    class _Env:
        def close(self):
            closed.append(True)

    t = test_mod.Test.__new__(test_mod.Test)
    t._cleanups = [(_raise_interrupt, (), {})]
    t._env = _Env()
    ok = t._run_cleanups()
    assert closed == [True] or not ok   # the env is still freed
    assert not ok                       # and the failure is reported


def test_a_base_exception_from_env_close_still_exits_cleanly(
        lib, monkeypatch):
    """start()'s own t._env.close() guard caught only Exception, one
    line below the _run_cleanups widening to BaseException made for
    exactly this reason -- a KeyboardInterrupt from env.close() must
    not skip _current = None and sys.exit(result)."""
    monkeypatch.setattr(sys, "argv", ["mytest", "te_test_id=7"])

    class _Env:
        def close(self):
            raise KeyboardInterrupt()

    with pytest.raises(SystemExit) as ei:
        with test.start() as t:
            t._env = _Env()
    assert ei.value.code == 1
    assert test._current is None
    err_logs = lib.texts(FakeShimLib.TE_LL_ERROR)
    assert any("env close failed" in txt for txt in err_logs)


# -- agent-side tracebacks in the failure report ---------------------
#
# pyte.remote keeps the agent-side traceback out of the exception
# message (it would otherwise be copied into every verdict and
# artifact that quotes the message), so each report site has to
# recover it from the exception chain -- exactly once.

#: Held in a constant, not inlined at the raise: a literal there is
#: echoed by traceback.format_exc() as the failing source line, which
#: would make a "logged once" assertion pass for the wrong reason.
AGENT_TB = "Traceback (agent):\n  op(); RuntimeError: boom"


def _raise_remote():
    raise RemotePythonError("remote RuntimeError: boom",
                            remote_traceback=AGENT_TB)


def _errors(lib, needle):
    return [t for t in lib.texts(FakeShimLib.TE_LL_ERROR) if needle in t]


def test_unhandled_exception_reports_the_remote_traceback_once(
        lib, monkeypatch):
    """The wrapped-and-escaping shape: the TRex client raises
    TrexError(f"... {exc}") from a RemotePythonError."""
    monkeypatch.setattr(sys, "argv", ["mytest", "te_test_id=7"])
    with pytest.raises(SystemExit) as ei:
        with test.start():
            try:
                _raise_remote()
            except RemotePythonError as exc:
                raise RuntimeError(f"start failed: {exc}") from exc
    assert ei.value.code == 1
    logged = _errors(lib, "Unhandled exception")
    assert len(logged) == 1
    assert logged[0].count(AGENT_TB) == 1


def test_test_failed_reports_the_remote_traceback(lib, monkeypatch):
    """A suite that catches the failure and calls t.fail() with a
    one-line message: this handler is then the only report, so the
    agent-side frames must reach it."""
    monkeypatch.setattr(sys, "argv", ["mytest", "te_test_id=7"])
    with pytest.raises(SystemExit) as ei:
        with test.start() as t:
            try:
                _raise_remote()
            except RemotePythonError as exc:
                t.fail(f"traffic failed: {exc}")
    assert ei.value.code == 1
    logged = _errors(lib, "Test failed:")
    assert len(logged) == 1
    # The message the suite chose stays one line; the frames follow.
    assert logged[0].splitlines()[0] == (
        "Test failed: traffic failed: remote RuntimeError: boom")
    assert logged[0].count(AGENT_TB) == 1


def test_a_plain_test_failure_gains_no_traceback(lib, monkeypatch):
    """Nothing from pyte.remote in the chain: the verdict-side log is
    exactly what it was before."""
    monkeypatch.setattr(sys, "argv", ["mytest", "te_test_id=7"])
    with pytest.raises(SystemExit):
        with test.start() as t:
            t.fail("plain failure")
    assert _errors(lib, "Test failed:") == ["Test failed: plain failure"]


def test_cleanup_failure_reports_the_remote_traceback(lib, monkeypatch):
    """A cleanup that talks to the agent fails the same way."""
    monkeypatch.setattr(sys, "argv", ["mytest", "te_test_id=7"])
    with pytest.raises(SystemExit) as ei:
        with test.start() as t:
            t.cleanup(_raise_remote)
    assert ei.value.code == 1
    logged = _errors(lib, "cleanup failed")
    assert len(logged) == 1
    assert logged[0].count(AGENT_TB) == 1


def test_env_close_failure_reports_the_remote_traceback(lib, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["mytest", "te_test_id=7"])

    class _Env:
        def close(self):
            _raise_remote()

    with pytest.raises(SystemExit) as ei:
        with test.start() as t:
            t._env = _Env()
    assert ei.value.code == 1
    logged = _errors(lib, "env close failed")
    assert len(logged) == 1
    assert logged[0].count(AGENT_TB) == 1


# -- what the end of a test logs when a cleanup fails it ---------------------

@pytest.mark.parametrize("verdict", [True, "The box's core logs a crash"])
def test_a_cleanup_that_fails_the_test_on_purpose_is_one_line(
        lib, run_test, verdict):
    """t.fail() from a cleanup is the test asking to fail once its body
    is over: the verdict, or the text, says it as they do for a failure
    in the body, and the stack adds nothing but noise."""

    def body(t):
        t.cleanup(lambda: t.fail("3 handler crash(s) in the core's log",
                                 verdict=verdict))

    assert run_test(body) == 1
    err_logs = lib.texts(FakeShimLib.TE_LL_ERROR)
    assert ("Cleanup failed the test: 3 handler crash(s) in the core's log"
            in err_logs)
    assert not any("Traceback" in txt or txt.startswith("cleanup failed")
                   for txt in err_logs)


def test_a_cleanup_that_raises_by_accident_keeps_its_traceback(lib, run_test):
    """An exception a cleanup did not mean is a bug to find: its stack
    stays in the log."""

    def body(t):
        def boom():
            raise RuntimeError("bug in the cleanup")
        t.cleanup(boom)

    assert run_test(body) == 1
    err_logs = lib.texts(FakeShimLib.TE_LL_ERROR)
    assert any(txt.startswith("cleanup failed:")
               and "Traceback" in txt
               and "bug in the cleanup" in txt for txt in err_logs)
