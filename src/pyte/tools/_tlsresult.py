# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Konstantin Ushakov
"""pyte.tools._tlsresult — what a TLS client run reports, tool-neutral.

Shared by the openssl and gnutls wrappers so a test reads one result
shape whichever client made the connection.
"""
from __future__ import annotations

import base64
import re
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pyte.errors import TeError
from pyte.errors import TimeoutError as TeTimeoutError
from pyte.job import TE_EAGAIN, TE_EPIPE, StatusKind
from pyte.tools import _tool

if TYPE_CHECKING:
    from pyte.rpc import RpcServer


@dataclass(frozen=True)
class ClientResult:
    """One TLS client session, as the client tool saw it.

    A refused or reset session is a reading, not an error: it gives
    ``completed=False`` with whatever the tool did print.  Fields the
    output did not carry are None (or empty).

    Attributes
    ----------
    completed:
        The handshake finished and the server's response was not empty.
    peer_cert:
        The leaf certificate the server sent, DER.
    version:
        The negotiated version as the tool prints it (``"TLSv1.3"``).
    cipher:
        The negotiated cipher suite as the tool prints it.
    response:
        The bytes the server sent after the handshake.
    rc:
        The tool's exit status (128 and the signal's number for a tool
        a signal killed); None when it was stopped at the timeout.
    stderr_tail:
        The last lines the tool wrote to stderr (the reason for a
        refused session).
    alpn:
        The application protocol the tool says was chosen; None when
        none was, or the output does not say.
    reused:
        True for a resumed session, False for a new one; None when no
        session was made or the output does not say.
    early_data:
        ``"accepted"`` or ``"rejected"`` for early data the client
        sent; None when it sent none.  A session file serves early
        data once (the server refuses a replay), so a caller needs a
        fresh session file for each early-data run.
    stapled:
        True when a certificate status (an OCSP response) came with
        the handshake, False when the tool says none was sent, None
        when it was not asked or the output does not say.
    acted:
        The commands the tool printed that it sent (``"key_update"``,
        ``"renegotiate"``), in order: the tool's word, not that the
        peer accepted them.  s_client prints its line before it tries
        (``KEYUPDATE`` too for a KeyUpdate it then fails to send in TLS
        1.2); gnutls-cli prints its line once the command completed.
    first_completed:
        Of a run that makes two sessions, the second resuming the first
        (gnutls-cli ``--resume``): whether the first session's handshake
        completed.  None for a run of one session.
    second_started:
        Of a run of two sessions: whether the tool started the second.
        It does not after a first session that failed, nor, under TLS
        1.3, while it waits for a ticket of the first that never comes
        (stopped at its time limit).  The fields that describe the
        session then describe none.  None for a run of one session.
    second_cert:
        Of a run of two sessions: the certificate the tool printed of
        the second, DER -- of one that was a full handshake; None when
        it printed none (a resumed session shows none) or did not
        start one.
    """
    completed: bool
    peer_cert: bytes | None
    version: str | None
    cipher: str | None
    response: bytes
    rc: int | None
    stderr_tail: str
    alpn: str | None = None
    reused: bool | None = None
    early_data: str | None = None
    stapled: bool | None = None
    acted: tuple[str, ...] = ()
    first_completed: bool | None = None
    second_started: bool | None = None
    second_cert: bytes | None = None


# -- what both client wrappers share ----------------------------------------

#: Marks where the tool's stderr starts in the text a ``_parse`` reads.
STDERR_MARK = "--- stderr ---"
_STDERR_RE = re.compile(rf"^{re.escape(STDERR_MARK)}$", re.MULTILINE)
_PEM_RE = re.compile(
    r"-----BEGIN CERTIFICATE-----\s*(.*?)\s*-----END CERTIFICATE-----",
    re.DOTALL)
_STDERR_TAIL_LINES = 10


def split_streams(text: str) -> tuple[str, str]:
    """Split ``stdout, STDERR_MARK line, stderr`` into its two streams."""
    marks = list(_STDERR_RE.finditer(text))
    if not marks:
        return text, ""
    return text[:marks[-1].start()], text[marks[-1].end():]


def first_pem_der(text: str) -> bytes | None:
    """The first PEM certificate in *text*, as DER; None if absent."""
    m = _PEM_RE.search(text)
    if not m:
        return None
    try:
        return base64.b64decode("".join(m.group(1).split()),
                                validate=True) or None
    except ValueError:
        return None


def stderr_tail(err: str) -> str:
    """The last lines of *err*, for a result's ``stderr_tail``."""
    return "\n".join(err.strip().splitlines()[-_STDERR_TAIL_LINES:])


class ClientHandle(_tool.ToolHandle):
    """Lifecycle manager for a running TLS client job.

    A subclass sets ``tool`` and ``error_cls`` and implements
    ``_parse_streams``.  :meth:`wait` returns a :class:`ClientResult`
    for any exit status: a refused or reset session is a reading, not
    an exception.  Each stream goes to the TE log (RING) in one message
    before parsing, and how the tool ended where that matters: an exit
    status that is not 0, a signal, a stop at the time limit.

    *answered* is the filter of the line that ends the server's answer
    (:func:`run_client`'s *end*), or None.

    A client run with ``hold`` writes nothing at launch: the session is
    kept open until the test calls :meth:`release`, and
    :meth:`handshake_over` says when the handshake is done.  *up* is
    the filter of the line that ends it, *release_with* what writes the
    request (both set by :func:`run_client` for a held run).
    """

    def __init__(self, job, stdout_filter, stderr_filter,
                 timeout: float = 15.0, answered=None, up=None,
                 release_with=None):
        super().__init__(job, stdout_filter)
        self._stderr_filter = stderr_filter
        self._answered = answered
        self._up = up
        self._release_with = release_with
        self._released = release_with is None
        self._handshake: bool | None = None
        self._handshake_timeout = timeout
        self.default_timeout = timeout
        self._rc: int | None = None
        self._timed_out = False
        self._limit = timeout

    def wait(self, timeout=_tool._USE_DEFAULT):
        """Wait for the client, return its :class:`ClientResult`.

        With the end of the answer to look for, the client's input is
        closed once its output has it: the tool then ends the session
        itself, so a peer that keeps the session open after its answer
        (an inspecting box) does not hold the run to its time limit.
        A client still running when *timeout* runs out is stopped and
        the result is parsed from what it printed so far, with ``rc``
        None: its input stays open after the request, and a peer that
        keeps the session open, with no answer's end to look for,
        would otherwise never end the run.
        """
        if self._report is not None:
            return self._report
        if not self._released:
            raise RuntimeError(f"{self.tool} holds its request: call "
                               "release() before wait()")
        timeout = self._resolve_timeout(timeout)
        start = time.monotonic()
        self._await_end(timeout)
        raw = self._read_output(self._remaining(timeout, start))
        self._report = self._parse(raw)
        return self._report

    def handshake_over(self, timeout: float | None = None) -> bool:
        """Wait for the line the tool prints once its handshake is over.

        False, said in the log, when the tool ended first or printed
        none within *timeout* (the run's time limit when None).  Only a
        run with ``hold``, ``commands`` or ``writes`` has the line to
        wait for (anything else is a RuntimeError).  The answer is
        kept: asked again, it is the same, and :meth:`release` of a run
        with commands or writes does not wait a second time.
        """
        return self._handshake_line(timeout, "No handshake line from")

    def _handshake_line(self, timeout, what: str) -> bool:
        if self._up is None:
            raise RuntimeError(f"{self.tool} was run without hold, "
                               "commands or writes: it has no handshake "
                               "line to wait for")
        if self._handshake is None:
            self._handshake = _handshake_over(
                self._up, self.tool,
                self._handshake_timeout if timeout is None else timeout,
                what=what)
        return self._handshake

    def release(self) -> bool:
        """Write the held request (after the commands, if any), or the
        writes, as a run that was not held does.  Once only: a second
        call is a RuntimeError.

        True when all of it was written.  False when not: the
        handshake was not over in time (nothing was written), or the
        tool took no more input (it had ended, or its input stayed
        full past the bound), which the log says in one line; the rest
        was not written then.  A caller may ignore the answer: the run
        goes on the same either way."""
        if self._release_with is None:
            raise RuntimeError(f"{self.tool} was not run with hold")
        if self._released:
            raise RuntimeError(f"{self.tool} has released its request "
                               "already")
        self._released = True
        return self._release_with(self)

    def _await_end(self, timeout) -> None:
        """Wait for the client to end within *timeout*, closing its input
        once the end of the answer is in its output; stop one still
        running at the time limit.  A wait for that end that took the
        whole time limit looks at the client once more and stops it, not
        a second later."""
        self._limit = timeout
        start = time.monotonic()
        left = timeout
        if self._answered is not None:
            answered = self._end_once_answered(timeout)
            left = self._remaining(timeout, start) if answered else 0
        try:
            self._job.wait(timeout=left)
        except TeTimeoutError:
            self._stop_timed_out()

    def _end_once_answered(self, timeout) -> bool:
        """Close the client's input once the end of the answer is in its
        output, within *timeout*; an output that ended first leaves the
        input as it is.  False when no such end came in time."""
        try:
            msg = self._answered.receive(timeout=timeout)
        except TeTimeoutError:
            return timeout is None
        if not msg.eos:
            # A tool that has ended meanwhile has nothing to close (a
            # failed close of a quiet job is said in a warning).
            with suppress(TeError):
                self._job.stdin.close()
        return True

    def wait_silent(self, timeout=_tool._USE_DEFAULT) -> None:
        """Wait for the client without reading it; never raises.

        Like :meth:`wait`, it closes the client's input once the end of
        the answer is in, and stops a client still running at the
        timeout rather than reporting an error.
        """
        self._await_end(self._resolve_timeout(timeout))

    def _stop_timed_out(self) -> None:
        """Stop a client that outlived the timeout (close() then skips it;
        a failed stop of a quiet job is said in a warning)."""
        self._timed_out = True
        with suppress(TeError):
            self._job.stop()
            self._stopped = True

    def _read_output(self, timeout: float) -> str:
        from pyte import log
        out = self._stdout_filter.read_all(timeout=timeout)
        err = self._stderr_filter.read_all(timeout=timeout)
        log.ring(f"{self.tool} stdout:\n{out}")
        log.ring(f"{self.tool} stderr:\n{err}")
        # A job that ended (wait() saw it) answers at once; one that
        # was stopped at the timeout has no exit code to report.
        self._rc = None
        if self._timed_out:
            log.ring(f"{self.tool} did not end within {self._limit:g} s: "
                     "it was stopped")
        else:
            status = self._job.wait(timeout=0)
            if status.kind is StatusKind.EXITED:
                self._rc = status.value
                if status.value:
                    log.ring(f"{self.tool} exited with status "
                             f"{status.value}")
            elif status.kind is StatusKind.SIGNALED:
                self._rc = 128 + status.value
                log.ring(f"{self.tool} was killed by signal {status.value}")
        sep = "" if out.endswith("\n") or not out else "\n"
        return f"{out}{sep}{STDERR_MARK}\n{err}"

    def _parse(self, raw: str) -> ClientResult:
        return self._parse_streams(raw, self._rc)

    def _parse_streams(self, raw: str, rc: int | None) -> ClientResult:
        raise NotImplementedError

    def _check_status(self, status, raw) -> None:
        """Any exit is a reading; the result carries the status."""

    def _fail_status(self, status, raw) -> None:
        """No exit status is an error here (wait_silent() uses this)."""


#: Seconds the client has to take one in-session command before the
#: next write: s_client reads a command only at the start of a read.
COMMAND_PAUSE = 1.0
#: Seconds between two tries of a write the tool's input was not ready
#: for, and how long a write waits for it by default.
INPUT_RETRY = 0.05
INPUT_WAIT = 10.0


@contextmanager
def run_client(pco: RpcServer, program: str, opts, handle_cls,
               commands: tuple[bytes, ...] = (),
               prefix: tuple[str, ...] = (), ready: str | None = None,
               writes: tuple[bytes, ...] = (),
               write_commands: frozenset[bytes] = frozenset()):
    """Run a TLS client tool; yield its handle.

    The tool runs as a quiet job (:meth:`pyte.job.Job.create`): its
    command line is said once, its RPCs are not logged, and a call that
    fails is said in a warning; the client is stopped at its time limit
    with SIGTERM.
    *prefix* is a command the tool is run under (``stdbuf -oL``).
    *opts* supplies ``argv()``, ``request``, ``timeout`` and ``end``,
    a PCRE2 pattern (multiline) of the line that ends the server's
    answer, or None: once the tool's output has it, the tool's input is
    closed and it ends the session itself (see :class:`ClientHandle`).

    Without *commands* the request is written to that input as soon as
    the tool runs.  With them, the tool reads its input only once its
    handshake is over, and s_client takes a command only at the start
    of a read: a command and the request that arrive in one read lose
    the request (a handshake held two seconds did it on host test,
    against a fixed pause from the launch).  So the first command
    waits for the line the tool prints then, *ready* (a PCRE2 pattern,
    multiline), within ``opts.timeout``; each command goes in a write
    of its own, ``COMMAND_PAUSE`` before what follows, then the
    request.  A tool whose output ended first, or that printed no such
    line in time, is written nothing more: what it printed is the
    reading.  The wait counts in the run's time limit: the handle's
    default timeout is what is left of it (at least a second).

    With *writes*, they are written in place of the commands and the
    request, once the handshake is over as above, by
    :func:`_send_writes`: those in *write_commands* are commands, each
    alone in a read of the tool.

    Every write (request, command or one of the writes) that the
    tool's full input refuses waits up to ``opts.timeout`` for it to
    take it (:func:`_send_request`); one still refused by then ends the
    writing, said in the log, and the run goes on to its reading.

    With ``opts.hold`` nothing is written at launch: the session is
    kept open while the test does something else (a good session beside
    a bad one), until :meth:`ClientHandle.release` writes the commands
    and the request (or the writes) as above;
    :meth:`ClientHandle.handshake_over` says when the handshake is done,
    and ``wait()`` before ``release()`` is a RuntimeError.  Held with
    early data is a ValueError (the data goes at launch).
    """
    hold = getattr(opts, "hold", False)
    if (commands or hold or writes) and ready is None:
        raise ValueError("commands, writes and hold need the line that "
                         "ends the handshake")
    if hold and opts.early_data:
        raise ValueError("hold cannot be used with early data")

    def _setup(job):
        _ = job.stdin  # allocate the input channel before the job starts
        out = job.stdout.attach_filter(name=f"{program}_stdout",
                                       readable=True)
        err = job.stderr.attach_filter(name=f"{program}_stderr",
                                       readable=True)
        up = job.stdout.attach_filter(name=f"{program}_handshake",
                                      readable=True, regex=ready) \
            if commands or hold or writes else None
        answered = job.stdout.attach_filter(name=f"{program}_answered",
                                            readable=True, regex=opts.end) \
            if opts.end else None
        return out, err, up, answered

    def _write(c) -> bool:
        """What the run writes: the request, with the commands before
        it once the handshake is over; or the writes, once it is over.
        True when all of it was written."""
        full = opts.timeout     # how long a write waits for a full input
        if not (commands or writes):
            return _send_request(job, c.tool, opts.request, wait=full)
        start = time.monotonic()
        what = "Nothing was written to" if writes else \
            "No command was sent to"
        done = False
        if c._handshake_line(opts.timeout, what):
            if writes:
                done = _send_writes(job, c.tool, writes, write_commands,
                                    wait=full)
            else:
                done = True
                for command in commands:
                    done = _send_request(job, c.tool, command,
                                         wait=full) and done
                    time.sleep(COMMAND_PAUSE)
                done = _send_request(job, c.tool, opts.request,
                                     wait=full) and done
        c.default_timeout = c._remaining(opts.timeout, start)
        return done

    argv = [*prefix, program, *opts.argv()]
    job, (out, err, up, answered) = _tool.launch(
        pco, argv[0], argv[1:], setup=_setup, quiet=True)
    with _tool.running(handle_cls(job, out, err, opts.timeout,
                                  answered=answered, up=up,
                                  release_with=_write if hold else None)) as c:
        if not hold:
            _write(c)
        yield c


def _handshake_over(up, tool: str, timeout: float,
                    what: str = "No command was sent to") -> bool:
    """Wait for the first line the filter *up* passes: the tool *tool*
    is past its handshake.  False, said in the log (starting with
    *what*), for an output that ended first or that brought no such
    line within *timeout*."""
    from pyte import log
    try:
        msg = up.receive(timeout=timeout)
    except TeTimeoutError:
        log.ring(f"{what} {tool}: its handshake was not "
                 f"over within {timeout} s")
        return False
    if msg.eos:
        log.ring(f"{what} {tool}: it ended before its "
                 "handshake was over")
        return False
    return True


def _send_request(job, tool: str, request: bytes, *,
                  wait: float = INPUT_WAIT, say: bool = True) -> bool:
    """Write *request* to the client's input.  A client that ended
    before it took it (a refused or reset session, a quick exit) has
    closed its input: what it printed and its status are the reading,
    and the answer is False.

    An input the agent refuses the write to as not ready (TE_EAGAIN:
    it marks the input ready again only once it sees the pipe writable,
    so a full pipe, a tool that reads nothing more, keeps it so) is
    tried again every ``INPUT_RETRY`` seconds for *wait* seconds.  One
    still full by then answers False as an ended client does, said in
    one line: the tool took no more input.  With *say* False neither
    answer is said (the caller says what it means).  Any other failure
    is raised (a quiet job has said it)."""
    from pyte import log
    deadline = time.monotonic() + wait
    while True:
        try:
            job.stdin.send(request)
            return True
        except TeError as err:
            if err.code == TE_EAGAIN:
                if time.monotonic() < deadline:
                    time.sleep(INPUT_RETRY)
                    continue
                if say:
                    log.ring(f"The input of {tool} stayed full for "
                             f"{wait:g} s: nothing more was written to it")
                return False
            if err.code != TE_EPIPE:
                raise           # said by the job, raised to the caller
            if say:
                log.ring(f"{tool} took no input: it had ended before the "
                         "request was sent")
            return False


def _send_writes(job, tool: str, writes: tuple[bytes, ...],
                 commands: frozenset[bytes], *,
                 wait: float = INPUT_WAIT) -> bool:
    """Write each of *writes* to the tool's input, one write each, in
    order.  Those in *commands* are in-session commands, which the tool
    takes only alone at the start of a read (a command read with data
    is data, data read after a command is dropped; host test): a
    ``COMMAND_PAUSE`` goes between a command and the write before it or
    after it.  Data goes back to back, the tool reading each write long
    before the next (one RPC each).  A write its full input refuses
    waits up to *wait* seconds for it (see :func:`_send_request`).
    False when the tool had ended, or its input stayed full, before
    all was written (said once in the log): nothing more is written to
    it."""
    for i, data in enumerate(writes):
        if i and (data in commands or writes[i - 1] in commands):
            time.sleep(COMMAND_PAUSE)
        if not _send_request(job, tool, data, wait=wait):
            return False
    return True
