# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Konstantin Ushakov
"""pyte.tools.gnutls — the GnuTLS command-line client.

Pure Python over pyte.job; zero shim imports.  The ``gnutls-cli``
binary is resolved from the agent's PATH.  The argv is pinned to
GnuTLS 3.8 (checked against 3.8.9).

client argv (ClientOpts.argv):
    gnutls-cli --insecure --print-cert --port <port>
        --priority <string> (--sni-hostname <name> | --disable-sni)
        [--alpn <proto>]... [--x509certfile <f> --x509keyfile <f>]
        [--resume --waitresumption] [--earlydata <f>] [--ocsp]
        [--inline-commands] <host>
    The tool runs as a quiet job (its command line said once, its RPCs
    not logged, a call that fails said in a warning).  The request is
    read from stdin, which stays open: the tool ends when the server
    closes the session, or, with ``end``, once its output shows the end
    of the answer, when its stdin is closed (a far end that keeps the
    session open would otherwise hold it to its time limit; host test).
    At the end of its input gnutls-cli sends its close (close_notify)
    and waits for the peer's: a peer that answers it, or closes, ends
    the run at once, and one that ignores it still holds the run to its
    time limit.  3.8.9 has no option for the source address: the caller
    arranges it (a namespace or a route).

    ``--resume --waitresumption`` makes two sessions in one run, the
    second resuming the first.  gnutls-cli asks for a certificate status
    whether or not ``--ocsp`` is given, so ``--ocsp`` only makes it
    check the status.  In-session commands are lines on stdin, read
    with ``--inline-commands``: ``^rekey^`` (TLS 1.3 only) and
    ``^renegotiate^``.

result (``_parse``): the first certificate ``--print-cert`` prints is
the leaf; the version and cipher come from ``- Version:`` and
``- Cipher:`` lines when the tool prints them, else from the
``- Description: (TLS1.3-X.509)-...`` line; the response is what
follows the ``- Simple Client Mode:`` line, less the tool's own lines
there (the peer's close; ``*** Received alert``, which is all a
renegotiation the server refuses leaves).  Anything absent stays
None.  A run with ``--resume`` has two sessions: the result describes
the second (completed, version, cipher, response, alpn, reused),
while ``peer_cert`` is the certificate the tool printed, which is the
first session's (a resumed TLS 1.3 session prints none).
``second_cert`` is the certificate printed after ``- Connecting again``:
a second session that resumed nothing does a full handshake and prints
its own (host test); a resumed one prints none.  ``reused`` comes from
``*** This is a resumed session``.  ``first_completed`` is
read from the part before ``- Connecting again``: its ``- Handshake was
completed``, or the session description the tool prints once the
handshake succeeded (the certificate is printed while it runs) -- under
TLS 1.3 ``--waitresumption`` holds the first line back until a ticket
of the first session came.  ``second_started`` is the ``- Connecting
again`` line: a server that sends no ticket under TLS 1.3 leaves the
tool waiting until it is stopped, with no second session (host test),
and then nothing describes one.  ``stapled`` reads the
``- Options:`` line for ``OCSP status request`` and is None unless
``status`` was asked.  ``acted`` is read from ``- Rekey was completed``
and ``- ReHandshake was completed``.  ``early_data`` stays None: this
tool prints neither acceptance nor rejection, and with this
``gnutls-cli`` against OpenSSL ``--earlydata`` fails before the second
handshake with ``error sending early data`` on stderr, which
``stderr_tail`` carries.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING

from pyte.errors import GnutlsError
from pyte.tools import _tlsresult, _tool
from pyte.tools._tlsresult import (
    ClientResult,
    first_pem_der,
    split_streams,
    stderr_tail,
)

if TYPE_CHECKING:
    from pyte.rpc import RpcServer


#: Inline commands gnutls-cli reads from stdin (``--inline-commands``).
_COMMAND_LINES = {"key_update": b"^rekey^\n",
                  "renegotiate": b"^renegotiate^\n"}
#: The line gnutls-cli prints, flushed, once its handshake is done and
#: before it reads its input; a failed handshake ends the tool without
#: it.  The in-session commands wait for it (PCRE2, multiline).
_HANDSHAKE_OVER = r"^- Simple Client Mode:"


@dataclass(frozen=True, kw_only=True)
class ClientOpts:
    """``gnutls-cli`` options.

    Parameters
    ----------
    host, port:
        The server to connect to.
    servername:
        SNI (``--sni-hostname``); None sends none (``--disable-sni``).
    alpn:
        ALPN protocols offered (one ``--alpn`` each).
    priority:
        GnuTLS priority string (``--priority``), which also pins the
        version, suites and groups.
    cert, key:
        The client's own certificate and key, PEM files on the agent
        (``--x509certfile``, ``--x509keyfile``), for a server that
        asks for one; given together.
    resume:
        Make two sessions in one run, the second resuming the first
        (``--resume --waitresumption``).  The result describes the
        second; ``reused`` says whether it was resumed.
    early_data:
        A file on the agent whose bytes go as early data on the
        resumed session (``--earlydata``); needs *resume*.  This
        ``gnutls-cli`` fails to send it to an OpenSSL server.
    status:
        Ask for a certificate status and check it (``--ocsp``); makes
        the result's ``stapled`` a reading.
    recordsize:
        The largest record size advertised (``--recordsize``).
    post_handshake_auth:
        Accept a post-handshake certificate request, TLS 1.3
        (``--post-handshake-auth``).
    commands:
        In-session commands written before *request* as inline
        commands (``--inline-commands``): ``"key_update"``
        (``^rekey^``, TLS 1.3) and ``"renegotiate"``
        (``^renegotiate^``, TLS 1.2); any other value is a ValueError.
    hold:
        Write nothing at launch: the session is kept open until
        :meth:`ClientHandle.release` writes the request (and the
        commands).  For a session that stays up while the test does
        something else; not with *early_data*.
    request:
        What is written to the session once it is up.
    end:
        A PCRE2 pattern (multiline) of the line that ends the server's
        answer: once the output has it, the client's input is closed;
        the tool sends its close then and waits for the peer's, so a
        peer that ignores it still holds the run to its time limit.
        None waits for the server to close the session.
    timeout:
        Seconds :meth:`ClientHandle.wait` allows by default.
    """
    host: str
    port: int = 443
    servername: str | None = None
    alpn: tuple[str, ...] = ()
    priority: str = "NORMAL"
    cert: str | None = None
    key: str | None = None
    resume: bool = False
    early_data: str | None = None
    status: bool = False
    recordsize: int | None = None
    post_handshake_auth: bool = False
    commands: tuple[str, ...] = ()
    hold: bool = False
    request: bytes = b"GET / HTTP/1.0\r\n\r\n"
    end: str | None = None
    timeout: float = 15.0

    def command_writes(self) -> tuple[bytes, ...]:
        """The stdin bytes of each command, one write each."""
        try:
            return tuple(_COMMAND_LINES[c] for c in self.commands)
        except KeyError as err:
            raise ValueError(
                f"Unknown command {err.args[0]!r}; valid: "
                f"{sorted(_COMMAND_LINES)}") from None

    def argv(self) -> list[str]:
        """Build the gnutls-cli argument list (without argv[0])."""
        argv = ["--insecure", "--print-cert", "--port", str(self.port),
                "--priority", self.priority]
        if self.servername is None:
            argv.append("--disable-sni")
        else:
            argv += ["--sni-hostname", self.servername]
        for proto in self.alpn:
            argv += ["--alpn", proto]
        if (self.cert is None) != (self.key is None):
            raise ValueError("cert and key are given together")
        if self.cert is not None:
            argv += ["--x509certfile", self.cert, "--x509keyfile", self.key]
        if self.resume:
            argv += ["--resume", "--waitresumption"]
        argv += _tool.opt("--earlydata", self.early_data)
        if self.status:
            argv.append("--ocsp")
        argv += _tool.opt("--recordsize", self.recordsize)
        if self.post_handshake_auth:
            argv.append("--post-handshake-auth")
        if self.command_writes():
            argv.append("--inline-commands")
        argv.append(self.host)
        return argv


# -- output parsing ---------------------------------------------------------

_VERSION_RE = re.compile(r"^- Version:[ \t]*(\S+)[ \t]*$", re.MULTILINE)
_CIPHER_RE = re.compile(r"^- Cipher:[ \t]*(\S.*?)[ \t]*$", re.MULTILINE)
_DESC_RE = re.compile(r"^- Description:[ \t]*(\S.*?)[ \t]*$", re.MULTILINE)
_DESC_VERSION_RE = re.compile(r"\(([A-Za-z]+[0-9][0-9.]*)-")
_HANDSHAKE_RE = re.compile(r"^- (?:Resume )?Handshake was completed$",
                           re.MULTILINE)
_AGAIN_RE = re.compile(r"^- Connecting again.*$", re.MULTILINE)
_RESUMED_RE = re.compile(r"^\*\*\* This is a resumed session[ \t]*$",
                        re.MULTILINE)
_ALPN_RE = re.compile(r"^- Application protocol:[ \t]*(\S+)[ \t]*$",
                      re.MULTILINE)
_OPTIONS_RE = re.compile(r"^- Options:(.*)$", re.MULTILINE)
#: The tool's line before the server's bytes, and the blank one after.
_MODE_RE = re.compile(r"^- Simple Client Mode:[ \t]*$\n(?:[ \t]*\n)?",
                      re.MULTILINE)
#: A line the tool prints into stdout among the server's bytes: the
#: peer's close, and an alert it received (a renegotiation the server
#: refused).  Whole lines only: a body line that merely starts like
#: one stays.
_CHATTER_RE = re.compile(
    r"^(?:- Peer has closed the GnuTLS connection"
    r"|\*\*\* Received alert \[\d+\]: [^\n]*)[ \t]*(?:\n|\Z)",
    re.MULTILINE)
#: What the tool prints when it performed an in-session command.
_ACT_RE = re.compile(
    r"^- (Rekey|ReHandshake) was completed[ \t]*(?:\n|\Z)", re.MULTILINE)
_ACT_NAMES = {"Rekey": "key_update", "ReHandshake": "renegotiate"}
_HTTP_RE = re.compile(r"^HTTP/", re.MULTILINE)


def _acts(body: str) -> tuple[tuple[str, ...], str]:
    """The commands the tool performed, and *body* without its text.

    Only lines before the server's response count: the tool prints
    them ahead of it.  A renegotiation also prints the handshake report
    again; that text goes with the act line.
    """
    m_http = _HTTP_RE.search(body)
    cut = m_http.start() if m_http else len(body)
    pre = body[:cut]
    found = list(_ACT_RE.finditer(pre))
    rehs = [m for m in found if m.group(1) == "ReHandshake"]
    kept = _ACT_RE.sub("", pre[rehs[-1].end():] if rehs else pre)
    acted = tuple(_ACT_NAMES[m.group(1)] for m in found)
    return acted, kept + body[cut:]


def _parse(text: str, rc: int | None, resume: bool = False) -> ClientResult:
    """Parse gnutls-cli output: stdout, a ``--- stderr ---`` line, stderr.

    Never raises: what the text does not carry stays None or empty.
    With *resume* (a run of ``--resume``) the fields describe the second
    session, none when it did not start, and the result says whether
    the first completed and the second started (see the module
    docstring).
    """
    out, err = split_streams(text)

    m_mode = _MODE_RE.search(out)
    head = out[:m_mode.start()] if m_mode else out
    body = out[m_mode.end():] if m_mode else ""
    acted, body = _acts(body)
    response = _CHATTER_RE.sub("", body).encode("utf-8", "replace")

    # The session the result describes: the one after "Connecting again"
    # -- of a run of two sessions, none when it never got there.
    again = list(_AGAIN_RE.finditer(head))
    session = head[again[-1].end():] if again else head
    first = second = second_cert = None
    if resume:
        before = head[:again[0].start()] if again else head
        first = bool(_HANDSHAKE_RE.search(before) or _DESC_RE.search(before))
        second = bool(again)
        session = session if again else ""
        second_cert = first_pem_der(session)
    handshook = bool(_HANDSHAKE_RE.search(session))

    m_desc = _DESC_RE.search(session)
    desc = m_desc.group(1) if m_desc else None
    m = _VERSION_RE.search(session)
    version = m.group(1) if m else None
    if version is None and desc:
        m = _DESC_VERSION_RE.search(desc)
        version = m.group(1) if m else None
    m = _CIPHER_RE.search(session)
    cipher = m.group(1) if m else desc
    m = _ALPN_RE.search(session)
    alpn = m.group(1) if m else None
    m = _OPTIONS_RE.search(session)
    stapled = None if m is None else "OCSP status request" in m.group(1)
    reused = None
    if handshook:
        reused = bool(_RESUMED_RE.search(session))

    return ClientResult(
        completed=handshook and bool(response),
        peer_cert=first_pem_der(head), version=version, cipher=cipher,
        response=response, rc=rc, stderr_tail=stderr_tail(err),
        alpn=alpn, reused=reused, stapled=stapled, acted=acted,
        first_completed=first, second_started=second,
        second_cert=second_cert)


class ClientHandle(_tlsresult.ClientHandle):
    """Lifecycle manager for a running ``gnutls-cli`` job.

    Created via :func:`run`; see the base class for what
    :meth:`wait` returns.
    """

    tool = "gnutls-cli"
    error_cls = GnutlsError

    def __init__(self, *args, status: bool = False, resume: bool = False,
                 **kwargs):
        super().__init__(*args, **kwargs)
        self._status = status
        self._resume = resume

    def _parse_streams(self, raw: str, rc: int | None) -> ClientResult:
        res = _parse(raw, rc, resume=self._resume)
        # The tool asks for a status either way; the Options line is a
        # reading only when the caller asked for one.
        return res if self._status else replace(res, stapled=None)


def run(pco: RpcServer, opts: ClientOpts):
    """Context manager: run ``gnutls-cli``; yield a handle.

    The request is written to the client's stdin as soon as it runs
    -- with ``opts.commands``, once its handshake is over (its ``-
    Simple Client Mode:`` line), after each command, one write each --
    and stdin stays open after it: the run ends when the peer closes
    the session, once the output has ``opts.end`` (its stdin is
    closed, and it ends the session), or at the timeout, when the
    client is stopped and ``wait()`` still returns what it printed
    (``rc`` None).

    With ``opts.hold`` nothing is written until the handle's
    ``release()``: the session stays open meanwhile (see
    :func:`pyte.tools._tlsresult.run_client`).
    """
    return _tlsresult.run_client(
        pco, "gnutls-cli", opts,
        partial(ClientHandle, status=opts.status, resume=opts.resume),
        commands=opts.command_writes(), ready=_HANDSHAKE_OVER)
