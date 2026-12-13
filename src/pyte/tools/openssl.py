# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Konstantin Ushakov
"""pyte.tools.openssl — OpenSSL s_client, s_server and self-signed pairs.

Pure Python over pyte.job; zero shim imports.  The ``openssl`` binary is
resolved from the agent's PATH.  Not a TE C TAPI port: the argv is
pinned to OpenSSL 3.x (checked against 3.5.3).

client argv (ClientOpts.argv; each part omitted when unset):
    openssl s_client -connect <host>:<port>
        [-bind <addr>] (-servername <name> | -noservername)
        [-alpn a,b] [-cert <f> -key <f>] [-tls1|-tls1_1|-tls1_2|-tls1_3]
        [-cipher <list>[:@SECLEVEL=n]] [-ciphersuites <list>]
        [-groups <list>] [-sigalgs <list>] [-fallback_scsv] [-status]
        [-no_ems] [-sess_out <f>] [-sess_in <f>] [-early_data <f>]
    ``-bind`` takes the address alone in 3.5.3 (no ``:0``).  A security
    level alone is sent as ``-cipher DEFAULT:@SECLEVEL=n``.  The client
    runs without ``-ign_eof``: it reads ``K`` and ``R`` as commands, and
    it ends at the end of its input.  Its input stays open after the
    request, so it ends when the server closes the session (``s_server
    -www`` does after its page); with ``end``, also once its output
    shows the end of the answer, when its input is closed (a far end
    that keeps the session open, an inspecting box, would otherwise
    hold it to its time limit; host test).  With ``commands``, once its
    handshake is over (the summary's ``New,`` line) each command is
    written to its own read, a second before the request.

server argv (ServerOpts.argv):
    openssl s_server -accept <host>:<port> -cert <f> -key <f> -www
        [-Verify 1 -CAfile <f>] [version flag] [-no_tls1_3]
        [-cipher ...] [-ciphersuites ...] [-groups ...] [-sigalgs ...]
        [-alpn a,b] [-early_data] [-client_renegotiation]
        [-status_file <f>]
    ``-www`` answers one GET with a status page, so a single request
    makes a complete session.  ``-Verify`` (the capital) refuses a
    client that sends no certificate; ``-CAfile`` is what the server
    checks it against, a self-signed client certificate itself too.

Both the client and the server run as quiet jobs: each command line
is said once in the log, their RPCs are not logged, and a call that
fails is said in a warning.  Each is stopped with SIGTERM (the client at its time limit,
the server at the end of its block), which the agent notes in one
line.  The server is ready once it prints ``ACCEPT``, the line it
prints when it listens.  The client runs under ``stdbuf -oL``
(coreutils, needed on the agent): it writes the server's bytes
unbuffered and its own lines through stdio, so fully buffered, a
ticket it prints could be split by the page (seen with an RSA client
certificate's larger tickets).  The pairs are made by quiet jobs whose
output is not logged, so ``req``'s progress dots, a log line each, stay
out of the log; ``req -quiet``, which would drop them, is OpenSSL 3.5's
alone and 3.0 refuses it.

result (``_parse``): the first certificate printed outside the stapled
status (which comes first, with the responder's certificate) is the
leaf; version and cipher come from the ``New, <version>, Cipher is
<cipher>`` line, else the ``Protocol  :`` / ``Cipher    :`` lines; the
response is what follows the handshake summary.  The ALPN, ``Reused``,
early-data and OCSP lines are read from the part before the response
only (the ``-www`` page repeats such lines); ``acted`` comes from the
``KEYUPDATE`` and ``RENEGOTIATING`` lines on stderr, which s_client
prints before it tries the command.  Anything absent stays None.
"""
from __future__ import annotations

import ipaddress
import re
import signal
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from pyte.errors import OpensslError
from pyte.tools import _tlsresult, _tool
from pyte.tools._clientserver import (
    Endpoint,  # re-exported
    serve,
)
from pyte.tools._tlsresult import (
    ClientResult,
    first_pem_der,
    split_streams,
    stderr_tail,
)

if TYPE_CHECKING:
    from pyte.rpc import RpcServer

#: Pinned protocol versions and the flag that selects each.
_VERSION_FLAGS = {"1.0": "-tls1", "1.1": "-tls1_1", "1.2": "-tls1_2",
                  "1.3": "-tls1_3"}

#: Key types selfsigned() knows, with the ``req -newkey`` arguments.
_NEWKEY = {
    "ecdsa-p256": ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256"],
    "ecdsa-p384": ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-384"],
    "rsa2048": ["-newkey", "rsa:2048"],
    "rsa4096": ["-newkey", "rsa:4096"],
    "rsa-pss": ["-newkey", "rsa-pss", "-pkeyopt", "rsa_keygen_bits:2048"],
    "ed25519": ["-newkey", "ed25519"],
}
KEY_TYPES = tuple(_NEWKEY)

#: In-session commands, tool-neutral, and the letter s_client reads.
_COMMAND_LETTERS = {"key_update": b"K\n", "renegotiate": b"R\n"}
#: What s_client prints (stderr) when it performed a command.
_ACTED_NAMES = {"KEYUPDATE": "key_update", "RENEGOTIATING": "renegotiate"}


def _version_flag(field: str, version: str) -> str:
    try:
        return _VERSION_FLAGS[version]
    except KeyError:
        raise ValueError(
            f"Unknown {field} {version!r}; valid: "
            f"{sorted(_VERSION_FLAGS)}") from None


def _tuning_argv(ciphers, ciphersuites, groups, sigalgs, seclevel):
    """The cipher/groups/sigalgs tail shared by both sides."""
    argv: list[str] = []
    if seclevel is not None:
        argv += ["-cipher", f"{ciphers or 'DEFAULT'}:@SECLEVEL={seclevel}"]
    else:
        argv += _tool.opt("-cipher", ciphers)
    argv += _tool.opt("-ciphersuites", ciphersuites)
    argv += _tool.opt("-groups", groups)
    argv += _tool.opt("-sigalgs", sigalgs)
    return argv


@dataclass(frozen=True, kw_only=True)
class ClientOpts:
    """``openssl s_client`` options.

    Parameters
    ----------
    host, port:
        The server to connect to (``-connect``).
    bind:
        Source address (``-bind``).
    servername:
        SNI (``-servername``); None sends none (``-noservername``).
    alpn:
        ALPN protocols offered (``-alpn``, comma-joined).
    cert, key:
        The client's own certificate and key, PEM files on the agent
        (``-cert``, ``-key``), for a server that asks for one; given
        together.
    version:
        Pin one protocol version, ``"1.0"`` to ``"1.3"``.
    ciphers:
        TLS 1.2 and older cipher list (``-cipher``).
    ciphersuites:
        TLS 1.3 suites (``-ciphersuites``).
    groups:
        Key exchange groups (``-groups``).
    sigalgs:
        Signature algorithms (``-sigalgs``).
    seclevel:
        OpenSSL security level, appended to ``-cipher`` as
        ``@SECLEVEL=n``.
    fallback_scsv:
        Send the fallback signalling cipher suite (``-fallback_scsv``).
    status:
        Ask for a certificate status (``-status``).
    no_ems:
        Do not offer extended master secret (``-no_ems``).
    sess_out, sess_in:
        Write the session to, or resume the session from, this file on
        the agent (``-sess_out``, ``-sess_in``).
    early_data:
        A file on the agent whose bytes go as early data
        (``-early_data``); needs *sess_in*.  A session file serves
        early data once: the server refuses a replay, so each run
        needs a session file made just before it.
    max_send_frag:
        Largest record the client sends, in bytes (``-max_send_frag``).
    record_padding:
        Block size TLS 1.3 records are padded to (``-record_padding``).
    maxfraglen:
        Ask the server for a maximum fragment length, 512, 1024, 2048
        or 4096 (``-maxfraglen``).
    enable_pha:
        Accept a post-handshake certificate request
        (``-enable_pha``).
    ktls:
        Use kernel TLS for sending and receiving (``-ktls``); the
        kernel needs the ``tls`` module.
    commands:
        In-session commands written before *request*: ``"key_update"``
        (TLS 1.3) and ``"renegotiate"`` (TLS 1.2, a server that allows
        it); any other value is a ValueError.
    hold:
        Write nothing at launch: the session is kept open until
        :meth:`ClientHandle.release` writes the request (and the
        commands).  For a session that stays up while the test does
        something else; not with *early_data*.
    request:
        What is written to the session once it is up.
    end:
        A PCRE2 pattern (multiline) of the line that ends the server's
        answer (:data:`WWW_PAGE_END` for ``s_server -www``): once the
        output has it, the client's input is closed and it ends the
        session itself.  None waits for the server to close it.
    timeout:
        Seconds :meth:`ClientHandle.wait` allows by default.
    """
    host: str
    port: int = 443
    bind: str | None = None
    servername: str | None = None
    alpn: tuple[str, ...] = ()
    cert: str | None = None
    key: str | None = None
    version: str | None = None
    ciphers: str | None = None
    ciphersuites: str | None = None
    groups: str | None = None
    sigalgs: str | None = None
    seclevel: int | None = None
    fallback_scsv: bool = False
    status: bool = False
    no_ems: bool = False
    sess_out: str | None = None
    sess_in: str | None = None
    early_data: str | None = None
    max_send_frag: int | None = None
    record_padding: int | None = None
    maxfraglen: int | None = None
    enable_pha: bool = False
    ktls: bool = False
    commands: tuple[str, ...] = ()
    hold: bool = False
    request: bytes = b"GET / HTTP/1.0\r\n\r\n"
    end: str | None = None
    timeout: float = 15.0

    def command_writes(self) -> tuple[bytes, ...]:
        """The stdin bytes of each command, one write each."""
        try:
            return tuple(_COMMAND_LETTERS[c] for c in self.commands)
        except KeyError as err:
            raise ValueError(
                f"Unknown command {err.args[0]!r}; valid: "
                f"{sorted(_COMMAND_LETTERS)}") from None

    def argv(self) -> list[str]:
        """Build the s_client argument list (without argv[0])."""
        self.command_writes()           # an unknown command is refused
        argv = ["s_client", "-connect", f"{self.host}:{self.port}"]
        argv += _tool.opt("-bind", self.bind)
        if self.servername is None:
            argv.append("-noservername")
        else:
            argv += ["-servername", self.servername]
        if self.alpn:
            argv += ["-alpn", ",".join(self.alpn)]
        if (self.cert is None) != (self.key is None):
            raise ValueError("cert and key are given together")
        if self.cert is not None:
            argv += ["-cert", self.cert, "-key", self.key]
        if self.version is not None:
            argv.append(_version_flag("version", self.version))
        argv += _tuning_argv(self.ciphers, self.ciphersuites, self.groups,
                             self.sigalgs, self.seclevel)
        for on, flag in ((self.fallback_scsv, "-fallback_scsv"),
                         (self.status, "-status"),
                         (self.no_ems, "-no_ems")):
            if on:
                argv.append(flag)
        argv += _tool.opt("-sess_out", self.sess_out)
        argv += _tool.opt("-sess_in", self.sess_in)
        argv += _tool.opt("-early_data", self.early_data)
        argv += _tool.opt("-max_send_frag", self.max_send_frag)
        argv += _tool.opt("-record_padding", self.record_padding)
        argv += _tool.opt("-maxfraglen", self.maxfraglen)
        for on, flag in ((self.enable_pha, "-enable_pha"),
                         (self.ktls, "-ktls")):
            if on:
                argv.append(flag)
        return argv


@dataclass(frozen=True, kw_only=True)
class ServerOpts:
    """``openssl s_server -www`` options.

    *version* pins one protocol version; *max_version* ``"1.2"`` only
    forbids TLS 1.3 (``-no_tls1_3``).  *client_ca* makes the server
    demand a client certificate and check it against that PEM file
    (``-Verify 1 -CAfile``): a client that sends none, or another, is
    refused.  *alpn* is the protocols the server accepts, in its
    order of preference (``-alpn``).  *early_data* accepts early data
    (``-early_data``), *client_renegotiation* a renegotiation the
    client starts (``-client_renegotiation``), *status_file* is a DER
    OCSP response to staple (``-status_file``).  The other fields are
    the client's.

    *max_send_frag*, *record_padding* and *ktls* are the client's
    (``-max_send_frag``, ``-record_padding``, ``-ktls``).  *sendfile*
    adds ``-sendfile``; s_server's help says it is for ``-WWW``, which
    needs ``-ktls`` too, and this class sets no file-serving mode, so
    it only has a use where the caller's argv has one.  *www* False
    drops ``-www``: the server answers no GET, it sends what is
    written to its standard input to the client and takes commands
    from it (``K``, a TLS 1.3 key update, prints ``SSL_do_handshake
    -> 1``); a line is data whatever it starts with.  *writes* is what
    :meth:`ServerEndpoint.send_writes` writes to that input once a
    client is in, one write each.
    """
    host: str
    port: int = 443
    cert: str
    key: str
    client_ca: str | None = None
    version: str | None = None
    max_version: str | None = None
    ciphers: str | None = None
    ciphersuites: str | None = None
    groups: str | None = None
    sigalgs: str | None = None
    seclevel: int | None = None
    alpn: tuple[str, ...] = ()
    early_data: bool = False
    client_renegotiation: bool = False
    status_file: str | None = None
    max_send_frag: int | None = None
    record_padding: int | None = None
    ktls: bool = False
    sendfile: bool = False
    www: bool = True
    writes: tuple[bytes, ...] = ()

    def argv(self) -> list[str]:
        """Build the s_server argument list (without argv[0])."""
        argv = ["s_server", "-accept", f"{self.host}:{self.port}",
                "-cert", self.cert, "-key", self.key]
        if self.www:
            argv.append("-www")
        if self.client_ca is not None:
            argv += ["-Verify", "1", "-CAfile", self.client_ca]
        if self.version is not None:
            argv.append(_version_flag("version", self.version))
        if self.max_version is not None:
            if self.max_version != "1.2":
                raise ValueError(
                    f"Unknown max_version {self.max_version!r}; "
                    "valid: ['1.2']")
            argv.append("-no_tls1_3")
        argv += _tuning_argv(self.ciphers, self.ciphersuites, self.groups,
                             self.sigalgs, self.seclevel)
        if self.alpn:
            argv += ["-alpn", ",".join(self.alpn)]
        if self.early_data:
            argv.append("-early_data")
        if self.client_renegotiation:
            argv.append("-client_renegotiation")
        argv += _tool.opt("-status_file", self.status_file)
        argv += _tool.opt("-max_send_frag", self.max_send_frag)
        argv += _tool.opt("-record_padding", self.record_padding)
        for on, flag in ((self.ktls, "-ktls"), (self.sendfile, "-sendfile")):
            if on:
                argv.append(flag)
        return argv


# -- output parsing ---------------------------------------------------------

_NEW_RE = re.compile(
    r"^(?P<state>New|Reused), (?P<version>\S+), Cipher is (?P<cipher>\S+)$",
    re.MULTILINE)
_ALPN_RE = re.compile(r"^ALPN protocol: (\S+)[ \t]*$", re.MULTILINE)
_EARLY_RE = re.compile(r"^Early data was (accepted|rejected)[ \t]*$",
                       re.MULTILINE)
_OCSP_RE = re.compile(r"^OCSP response:[ \t]*(.*)$", re.MULTILINE)
_ACTED_RE = re.compile(r"^(KEYUPDATE|RENEGOTIATING)[ \t]*$", re.MULTILINE)
_PROTOCOL_RE = re.compile(r"^[ \t]*Protocol[ \t]*:[ \t]*(\S+)", re.MULTILINE)
_CIPHER_RE = re.compile(r"^[ \t]*Cipher[ \t]*:[ \t]*(\S+)", re.MULTILINE)
#: The summary closes with a line of three dashes; the answer follows.
_SUMMARY_END_RE = re.compile(r"^---$\n?", re.MULTILINE)
#: What s_client prints into stdout after the handshake, interleaved
#: with the server's bytes: a new-session-ticket block (a "---" line,
#: the notice, an SSL-Session dump of indented or empty lines, a closing
#: "---") and its own "read R BLOCK" / "closed" lines.  Each dump line
#: matches one way only, so a block that never closes fails in one pass.
_CHATTER_RE = re.compile(
    r"^---\nPost-Handshake New Session Ticket arrived:\nSSL-Session:\n"
    r"(?:(?:[ \t][^\n]*)?\n)*?---\n"
    r"|^(?:read R BLOCK|closed)[ \t]*(?:\n|\Z)",
    re.MULTILINE)
#: The stapled status s_client prints before the certificate chain,
#: between two lines of "=": the responder's certificate in it is not
#: the server's.
_OCSP_BLOCK_RE = re.compile(r"^OCSP response:[ \t]*\n(=+)\n.*?^\1$",
                            re.MULTILINE | re.DOTALL)
#: The client runs line-buffered: s_client writes the server's bytes
#: unbuffered and its own lines through stdio, which buffers a pipe, so
#: its own lines (a ticket's dump) would otherwise be split by the page.
_LINE_BUFFERED = ("stdbuf", "-oL")
#: The summary's first line, which s_client prints once its handshake
#: is over (done, or failed just before it ends) and before it reads
#: its input: the in-session commands wait for it (PCRE2, multiline).
_HANDSHAKE_OVER = r"^(?:New|Reused), "
#: The line s_server prints (stdout) once it listens (PCRE2, multiline).
_LISTENING = r"^ACCEPT$"
#: The line s_server prints (stdout) once a client's handshake is done
#: (PCRE2, multiline).
_CLIENT_IN = r"^CIPHER is "
#: The last line of the page ``s_server -www`` answers a GET with: a
#: client's ``end`` for that server (PCRE2, multiline).
WWW_PAGE_END = r"^</pre></BODY></HTML>"


def _none_if_unset(value: str | None) -> str | None:
    """OpenSSL prints ``(NONE)`` where nothing was negotiated."""
    if value is None or value.upper() in ("(NONE)", "NONE", "0000"):
        return None
    return value


def _parse(text: str, rc: int | None) -> ClientResult:
    """Parse s_client output: stdout, a ``--- stderr ---`` line, stderr.

    Never raises: what the text does not carry stays None or empty.
    """
    out, err = split_streams(text)
    cert = first_pem_der(_OCSP_BLOCK_RE.sub("", out, count=1))

    version = cipher = None
    reused = None
    response = b""
    m_new = _NEW_RE.search(out)
    if m_new:
        version = _none_if_unset(m_new["version"])
        cipher = _none_if_unset(m_new["cipher"])
        if cipher is not None:
            reused = m_new["state"] == "Reused"
        m_end = _SUMMARY_END_RE.search(out, m_new.end())
        # The summary ends at the first lone "---" after the New line.
        body = out[m_end.end():] if m_end else ""
        response = _CHATTER_RE.sub("", body).encode("utf-8", "replace")
        head = out[:m_end.start()] if m_end else out
    else:
        head = out
    if version is None:
        m = _PROTOCOL_RE.search(head)
        version = _none_if_unset(m.group(1)) if m else None
    if cipher is None:
        m = _CIPHER_RE.search(head)
        cipher = _none_if_unset(m.group(1)) if m else None

    m_alpn = _ALPN_RE.search(head)
    m_early = _EARLY_RE.search(head)
    m_ocsp = _OCSP_RE.search(head)
    return ClientResult(
        completed=cipher is not None and bool(response),
        peer_cert=cert, version=version, cipher=cipher,
        response=response, rc=rc, stderr_tail=stderr_tail(err),
        alpn=m_alpn.group(1) if m_alpn else None, reused=reused,
        early_data=m_early.group(1) if m_early else None,
        stapled=(m_ocsp.group(1).strip() != "no response sent"
                 if m_ocsp else None),
        acted=tuple(_ACTED_NAMES[m.group(1)]
                    for m in _ACTED_RE.finditer(err)))


class ClientHandle(_tlsresult.ClientHandle):
    """Lifecycle manager for a running ``openssl s_client`` job.

    Created via :func:`run`; see the base class for what
    :meth:`wait` returns.
    """

    tool = "openssl s_client"
    error_cls = OpensslError

    def _parse_streams(self, raw: str, rc: int | None) -> ClientResult:
        return _parse(raw, rc)


def run(pco: RpcServer, opts: ClientOpts):
    """Context manager: run ``openssl s_client``; yield a handle.

    The request is written to the client's stdin as soon as it runs
    -- with ``opts.commands``, once its handshake is over, after each
    command, a second apart -- and stdin stays open after it: the run
    ends when the peer closes the session, once the output has
    ``opts.end`` (its stdin is closed, and it ends the session), or at
    the timeout, when the client is stopped and ``wait()`` still
    returns what it printed (``rc`` None).

    With ``opts.hold`` nothing is written until the handle's
    ``release()``: the session stays open meanwhile (see
    :func:`pyte.tools._tlsresult.run_client`).
    """
    return _tlsresult.run_client(pco, "openssl", opts, ClientHandle,
                                 commands=opts.command_writes(),
                                 prefix=_LINE_BUFFERED,
                                 ready=_HANDSHAKE_OVER)


@dataclass(frozen=True)
class ServerEndpoint(Endpoint):
    """What :func:`server` yields when the server has an input.

    *job* is the server's job, *client_in* the filter that passes the
    line s_server prints once a client's handshake is done, *writes*
    what :meth:`send_writes` writes.
    """
    job: object = None
    client_in: object = None
    writes: tuple[bytes, ...] = ()

    def send_writes(self, timeout: float = 10.0) -> bool:
        """Wait up to *timeout* seconds for a client to be in, then
        write each of the server's ``writes`` to its input, one write
        each, a pause before the next.  False, said in the log, when
        no client came in time or the server's output ended first;
        nothing is written then."""
        if not _tlsresult._handshake_over(
                self.client_in, "openssl s_server", timeout,
                what="Nothing was written to"):
            return False
        for i, data in enumerate(self.writes):
            if i:
                time.sleep(_tlsresult.COMMAND_PAUSE)
            _tlsresult._send_request(self.job, "openssl s_server", data)
        return True


def _server_input(opts: ServerOpts):
    """The ``setup`` of a server that has an input: it makes the input
    channel and the filter for the line of a client that is in."""
    def setup(job):
        _ = job.stdin   # allocate the input channel before the job starts
        client_in = job.stdout.attach_filter(
            name="openssl_client_in", readable=True, regex=_CLIENT_IN)
        return {"job": job, "client_in": client_in, "writes": opts.writes}
    return setup


@contextmanager
def server(pco: RpcServer, opts: ServerOpts, *, ready_timeout: float = 10.0,
           log_level: str = "WARN"):
    """Context manager: run ``openssl s_server -www`` for the block.

    Yields an :class:`~pyte.tools._clientserver.Endpoint` with the
    address the clients should use, once the server says it listens
    (``ACCEPT``).  The server's stderr is logged at *log_level*.  A
    server that ended first (its port taken, a key it cannot read), or
    that did not say it listens within *ready_timeout*, raises
    :exc:`~pyte.errors.OpensslError`, whose ``stderr_tail`` says why.
    It runs as a quiet job and is stopped with SIGTERM.

    A server with an input (``opts.www`` False, or ``opts.writes``)
    has its standard input open and yields a :class:`ServerEndpoint`:
    ``send_writes()`` writes ``opts.writes`` to it once a client is in.
    """
    extra = {}
    if opts.writes or not opts.www:
        extra = {"setup": _server_input(opts),
                 "endpoint_cls": ServerEndpoint}
    with serve(pco, "openssl", opts.argv(), host=opts.host,
               port=opts.port, ready=_LISTENING, ready_timeout=ready_timeout,
               term=signal.SIGTERM, log_level=log_level,
               ended_error=OpensslError, quiet=True, **extra) as ep:
        yield ep


# -- self-signed pairs ------------------------------------------------------

def _selfsigned_argv(dir: str, key_type: str, cn: str,
                     name: str | None = None) -> list[str]:
    try:
        newkey = _NEWKEY[key_type]
    except KeyError:
        raise ValueError(
            f"Unknown key type {key_type!r}; valid: {list(KEY_TYPES)}"
        ) from None
    return ["req", "-x509", *newkey, "-subj", f"/CN={cn}",
            "-days", "2", "-nodes", "-keyout", f"{dir}/{name or key_type}.key",
            "-out", f"{dir}/{name or key_type}.crt"]


def _step(pco: RpcServer, program: str, argv: list[str]) -> None:
    """Run one step of making a pair to its end, as a quiet job whose
    output is not logged; one that fails has each of its streams that
    is not empty logged whole, and raises :exc:`OpensslError`."""
    from pyte import job as _job
    from pyte import log
    res = _job.run(pco, program, argv, quiet=True, log_level=None)
    if res.ok:
        return
    what = f"{program} {argv[0]}"
    for name, text in (("stdout", res.stdout), ("stderr", res.stderr)):
        if text.strip():
            log.ring(f"{what} {name}:\n{text}")
    raise OpensslError(f"{what} exited with {res.status}; "
                       f"stderr={res.stderr[:200]!r}")


def selfsigned(pco: RpcServer, dir: str, key_type: str,
               cn: str, name: str | None = None) -> tuple[str, str]:
    """Make a short-lived self-signed pair in *dir* on the agent.

    *key_type* is one of :data:`KEY_TYPES`; *dir* must exist.  The
    files are named after *name*, the key type when it is not given
    (a second pair of one type in a directory needs a name).  Returns
    ``(cert_path, key_path)``.  Raises :exc:`OpensslError` when openssl
    exits non-zero, its output logged then.
    """
    _step(pco, "openssl", _selfsigned_argv(dir, key_type, cn, name))
    stem = name or key_type
    return f"{dir}/{stem}.crt", f"{dir}/{stem}.key"


#: The serial number of the certificate the stapling CA issues.
_STAPLE_SERIAL = "1234"


def _stapled_steps(dir: str, key_type: str, cn: str
                   ) -> list[tuple[str, list[str]]]:
    """The ``(program, argv)`` steps that make a CA, a certificate for
    *cn* issued by it and a good OCSP response for it, the CA's index
    (:func:`_stapled_index`) written before them."""
    try:
        newkey = _NEWKEY[key_type]
    except KeyError:
        raise ValueError(
            f"Unknown key type {key_type!r}; valid: {list(KEY_TYPES)}"
        ) from None
    try:
        ipaddress.ip_address(cn)
        san = f"IP:{cn}"
    except ValueError:
        san = f"DNS:{cn}"
    stem = f"{dir}/stapled-{key_type}"
    ca = f"{dir}/stapled-ca"
    return [
        ("openssl", ["req", "-x509", *_NEWKEY["ecdsa-p256"],
                     "-subj", "/CN=StapleCA", "-days", "2", "-nodes",
                     "-keyout", f"{ca}.key", "-out", f"{ca}.crt"]),
        ("openssl", ["req", "-new", *newkey, "-subj", f"/CN={cn}",
                     "-addext", f"subjectAltName={san}", "-nodes",
                     "-keyout", f"{stem}.key", "-out", f"{stem}.csr"]),
        ("openssl", ["x509", "-req", "-in", f"{stem}.csr",
                     "-CA", f"{ca}.crt", "-CAkey", f"{ca}.key",
                     "-set_serial", f"0x{_STAPLE_SERIAL}", "-days", "2",
                     "-copy_extensions", "copy", "-out", f"{stem}.crt"]),
        ("openssl", ["ocsp", "-index", f"{ca}.index", "-CA", f"{ca}.crt",
                     "-rsigner", f"{ca}.crt", "-rkey", f"{ca}.key",
                     "-issuer", f"{ca}.crt", "-cert", f"{stem}.crt",
                     "-respout", f"{stem}.der", "-ndays", "1"]),
    ]


def _stapled_index(dir: str, cn: str, now: datetime | None = None
                   ) -> tuple[str, bytes]:
    """The stapling CA's index of the certificate it issues for *cn*
    (valid two days from *now*): its path and its line."""
    expiry = ((now or datetime.now(UTC)) + timedelta(days=2)
              ).strftime("%y%m%d%H%M%SZ")
    line = f"V\t{expiry}\t\t{_STAPLE_SERIAL}\tunknown\t/CN={cn}\n"
    return f"{dir}/stapled-ca.index", line.encode()


def stapled(pco: RpcServer, dir: str, key_type: str,
            cn: str) -> tuple[str, str, str]:
    """Make a certificate with a good OCSP response in *dir* on the agent.

    A short-lived CA, a certificate of *key_type* for *cn* (its
    subject alternative name; an IP address makes an IP entry) issued
    by it, and an OCSP response saying that certificate is good, to
    give to :class:`ServerOpts` as ``status_file``.  *dir* must exist.
    The CA's index is written by a file RPC, the rest are quiet
    openssl steps.  Returns ``(cert_path, key_path, response_path)``.
    Raises :exc:`OpensslError` when a step exits non-zero, its output
    logged then.
    """
    pco.file_put(*_stapled_index(dir, cn))
    for program, argv in _stapled_steps(dir, key_type, cn):
        _step(pco, program, argv)
    stem = f"{dir}/stapled-{key_type}"
    return f"{stem}.crt", f"{stem}.key", f"{stem}.der"
