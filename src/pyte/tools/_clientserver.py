# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Konstantin Ushakov
"""pyte.tools._clientserver — shared server-lifecycle helper.

Client/server tool wrappers (iperf3, netperf, …) use serve() to run the
server side: start the server job, wait a readiness delay, yield the
endpoint, and tear the job down on exit. This helper owns ONLY the server
lifecycle — never argv building or output parsing, which stay per-tool.
"""
from __future__ import annotations

import signal as _signal
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pyte._cleanup import cleanup_all

if TYPE_CHECKING:
    from pyte.rpc import RpcServer


@dataclass(frozen=True)
class Endpoint:
    """Where a started server listens.

    ``port`` is None for tools that pick their own port and do not
    report it (sfnt-pingpong, NPtcp) -- a fake 0 used to stand there.
    """
    host: str
    port: int | None


@contextmanager
def serve(pco: RpcServer, program: str, argv: list[str], *,
          host: str, port: int | None, ready_delay: float = 1.0,
          term: int | _signal.Signals = _signal.SIGINT,
          log_level: str = "WARN", ended_error=None,
          ready: str | None = None, ready_timeout: float = 10.0,
          quiet: bool = False, setup=None, endpoint_cls=Endpoint):
    """Run a server job for the duration of the ``with`` block.

    Starts ``pco.job(program, argv)``, logs its stderr at *log_level*,
    waits ``ready_delay`` seconds so the client never races a
    not-yet-listening server (mirrors tapi_perf_server_start's
    SLEEP(1)), then yields :class:`Endpoint`. On exit the job is
    stopped (``term`` signal, via ``job.stop``) and destroyed — even if
    the block raises. If the server fails to start, or the readiness
    delay fails, the job is destroyed before the exception propagates.

    With *ended_error* (a :class:`~pyte.errors.ToolError` class) the
    server is checked after the delay: one that already ended raises
    it, naming how it ended and the last lines of its stderr, which
    the error also carries as ``stderr_tail``.

    With *ready* (a PCRE2 pattern, multiline) there is no fixed delay:
    the block starts once the server's stdout passes the line it
    prints when it listens, within *ready_timeout*.  A server that
    ended first raises *ended_error* as above; one that printed no
    such line in time raises it (a ToolError when none is given)
    naming the program, the address and the agent.  *quiet* runs the
    server as a quiet job (:meth:`pyte.job.Job.create`).

    *setup* (``setup(job)`` -> dict) runs before the job starts, when
    channels and filters can still be made; the dict is passed as
    keyword arguments to *endpoint_cls*, a subclass of
    :class:`Endpoint` that is what the block gets.
    """
    job = pco.job(program, argv, quiet=True) if quiet \
        else pco.job(program, argv)
    try:
        stderr = None
        extra = {} if setup is None else setup(job)
        if ended_error is None and ready is None:
            job.stderr.log(level=log_level)
        else:
            # Logged as always, and kept for the reason it ended.
            stderr = job.stderr.attach_filter(name=f"{program}-stderr",
                                              readable=True,
                                              log_level=log_level)
        listening = None
        if ready is not None:
            listening = job.stdout.attach_filter(name=f"{program}-ready",
                                                 readable=True, regex=ready)
        job.start()
        if listening is not None:
            _wait_listening(pco, job, program, f"{host}:{port}", listening,
                            ready_timeout, stderr, ended_error)
        else:
            # Inside the guard: pco.sleep() is an RPC and can fail, and
            # a failure here used to leak the already-started server job.
            if ready_delay:
                pco.sleep(ready_delay)
            if ended_error is not None:
                _check_running(job, program, stderr, ended_error)
    except BaseException as exc:
        cleanup_all(job.destroy, primary=exc)
        raise

    primary = None
    try:
        yield endpoint_cls(host=host, port=port, **extra)
    except BaseException as exc:
        primary = exc
        raise
    finally:
        from pyte.errors import TeError

        def _stop():
            with suppress(TeError):
                job.stop(signal=term)

        cleanup_all(_stop, job.destroy, primary=primary)


#: The lines of a server's stderr an *ended_error* carries.
_TAIL_LINES = 10


def _stderr_tail(stderr, running: bool = False) -> str:
    """The last lines a server wrote to its stderr filter, or "".  Of a
    server still *running* what is queued now (its stream has no end to
    wait for); of one that ended, the stream to its end."""
    from pyte.errors import TeError
    with suppress(TeError):     # an ended job's stream ends at once
        if running:
            text = b"".join(m.raw for m in stderr.drain()).decode(
                "utf-8", errors="replace")
        else:
            text = stderr.read_all(timeout=2.0)
        return "\n".join(text.strip().splitlines()[-_TAIL_LINES:])
    return ""


#: Seconds a server whose output ended is given to be reaped: the end of
#: its stream can come before the agent saw the process exit.
_REAP_S = 2.0


def _check_running(job, program: str, stderr, ended_error,
                   wait: float = 0) -> None:
    """Raise *ended_error* when the server *job* has ended (within
    *wait* seconds)."""
    from pyte.errors import TimeoutError as TeTimeoutError
    try:
        status = job.wait(timeout=wait)
    except TeTimeoutError:
        return                  # still running: ready
    tail = _stderr_tail(stderr)
    err = ended_error(f"{program} ended before it was ready ({status}); "
                      f"stderr: {tail or 'empty'}")
    err.stderr_tail = tail
    raise err


def _wait_listening(pco, job, program: str, where: str, listening,
                    timeout: float, stderr, ended_error) -> None:
    """Wait for the line the server *job* prints when it listens (the
    filter *listening* passes it); raise *ended_error* for one that
    ended first, or that printed no such line within *timeout*."""
    from pyte.errors import TimeoutError as TeTimeoutError
    from pyte.errors import ToolError
    cls = ended_error or ToolError
    try:
        msg = listening.receive(timeout=timeout)
    except TeTimeoutError:
        msg = None
    if msg is not None and not msg.eos:
        return                  # it said it listens
    if msg is not None:         # its output ended: so did the server
        _check_running(job, program, stderr, cls, wait=_REAP_S)
    tail = _stderr_tail(stderr, running=True) if stderr is not None else ""
    err = cls(f"{program} did not start listening on {where} (agent "
              f"{getattr(pco, 'ta', '?')}) within {timeout} s; stderr: "
              f"{tail or 'empty'}")
    err.stderr_tail = tail
    raise err
