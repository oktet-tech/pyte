# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Konstantin Ushakov
"""RPC files: pythonic facade over tapi_rpc_unistd file calls.

File operations and program look-ups on an agent are RPC calls, one
line each in the log, never jobs (``mktemp``, ``rm``, ``test``, ``command
-v`` run as a tool cost a dozen RPC lines each).
"""
from __future__ import annotations

import secrets

from pyte._cleanup import cleanup_all
from pyte._util import enc as _enc
from pyte._util import shim as _shim
from pyte.errors import RpcError


class RpcFile:
    """A file descriptor living on an RPC server."""

    def __init__(self, server, fd: int, path: str):
        self.server = server
        self.fd = fd
        self.path = path

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        cleanup_all(self.close, primary=exc)
        return False

    def __repr__(self):
        return f"<RpcFile {self.path!r} fd={self.fd} on {self.server!r}>"

    def close(self) -> None:
        """Close the descriptor on the agent; idempotent.

        The fd is marked closed BEFORE the result is checked, so a
        failed close is not retried.  That is deliberate: retrying a
        close on a descriptor TE may already have released risks
        closing an unrelated fd the agent has since reused, which is
        worse than leaking one that the agent's own exit reclaims.
        """
        ffi, lib = _shim()
        if self.fd < 0:
            return
        out = ffi.new("int *")
        rc = lib.pyte_rpc_close(self.server._handle(), self.fd, out)
        self.fd = -1
        self.server._check_call(rc, out[0], lambda v: v == 0,
                                f"close({self.path})")

    def write(self, data: bytes) -> int:
        ffi, lib = _shim()
        out = ffi.new("int *")
        rc = lib.pyte_rpc_write(
            self.server._handle(), self.fd, data, len(data), out)
        return self.server._check_call(rc, out[0], lambda v: v >= 0,
                                       f"write({self.path}, "
                                       f"{len(data)} bytes)")

    def read(self, size: int) -> bytes:
        ffi, lib = _shim()
        buf = ffi.new("uint8_t[]", size)
        out = ffi.new("int *")
        rc = lib.pyte_rpc_read(self.server._handle(), self.fd, buf, size, out)
        self.server._check_call(rc, out[0], lambda v: v >= 0,
                                      f"read({self.path}, {size})")
        return bytes(ffi.buffer(buf, out[0]))

    def seek(self, offset: int, whence: int = 0) -> int:
        """Reposition the descriptor; return the new position.

        *whence* is 0 (from the start), 1 (from the current position)
        or 2 (from the end), as in :func:`os.lseek`.
        """
        ffi, lib = _shim()
        out = ffi.new("int64_t *")
        rc = lib.pyte_rpc_lseek(self.server._handle(), self.fd, offset,
                                whence, out)
        return self.server._check_call(rc, out[0], lambda v: v >= 0,
                                       f"lseek({self.path}, {offset}, "
                                       f"{whence})")

    def size(self) -> int:
        """The file size, found by seeking to the end.

        The position is restored, so a read sequence is not disturbed.
        """
        here = self.seek(0, 1)
        end = self.seek(0, 2)
        if end != here:
            self.seek(here, 0)
        return end


def open_file(server, path: str, mode: str = "r") -> RpcFile | None:
    """Open a file on the RPC server; mode is "r", "w" or "a"."""
    ffi, lib = _shim()
    flags = {
        "r": lib.PYTE_O_RDONLY,
        "w": lib.PYTE_O_WRONLY | lib.PYTE_O_CREAT | lib.PYTE_O_TRUNC,
        "a": lib.PYTE_O_WRONLY | lib.PYTE_O_CREAT | lib.PYTE_O_APPEND,
    }[mode]
    out = ffi.new("int *")
    rc = lib.pyte_rpc_open(server._handle(), _enc(path), flags,
                           lib.PYTE_MODE_0644, out)
    server._check_call(rc, out[0], lambda v: v >= 0,
                             f"open({path}, {mode!r})")
    return RpcFile(server, out[0], path)


def unlink(server, path: str) -> None:
    """Remove a file on the RPC server."""
    ffi, lib = _shim()
    out = ffi.new("int *")
    rc = lib.pyte_rpc_unlink(server._handle(), _enc(path), out)
    server._check_call(rc, out[0], lambda v: v == 0, f"unlink({path})")


#: Chunk size for file_put()/file_get() loops.
_CHUNK = 4096


def file_put(server, path: str, data: bytes) -> None:
    """Write data to a file on the RPC server (created or truncated).

    Convenience composition of open/write/close; writes in _CHUNK
    pieces and follows short writes.
    """
    with open_file(server, path, "w") as f:
        view = memoryview(data)
        while len(view) > 0:
            n = f.write(bytes(view[:_CHUNK]))
            if n == 0:
                raise RuntimeError(
                    f"file_put({path}): write() returned 0 with "
                    f"{len(view)} bytes left")
            view = view[n:]


def file_get(server, path: str) -> bytes:
    """Read a whole file from the RPC server.

    Convenience composition of open/read/close; loops in _CHUNK
    pieces until rpc_read() returns 0 (EOF).
    """
    chunks = []
    with open_file(server, path, "r") as f:
        while True:
            chunk = f.read(_CHUNK)
            if not chunk:
                break
            chunks.append(chunk)
    return b"".join(chunks)


#: Names mkdtemp() tries before it gives up on finding a free one.
_MKDTEMP_TRIES = 10


def mkdtemp(server, prefix: str = "/tmp/pyte.") -> str:
    """Make a directory only its owner may use (mode 0700) on the RPC
    server, named *prefix* and a random part; return its path.

    One ``mkdir`` RPC (TE has no mkdtemp RPC): a name already taken is
    tried again with another random part, any other failure raises
    :class:`~pyte.errors.RpcError`.
    """
    ffi, lib = _shim()
    for _ in range(_MKDTEMP_TRIES):
        path = f"{prefix}{secrets.token_hex(5)}"
        out = ffi.new("int *")
        rc = lib.pyte_rpc_mkdir(server._handle(), _enc(path),
                                lib.PYTE_MODE_0700, out)
        try:
            server._check_call(rc, out[0], lambda v: v == 0,
                               f"mkdir({path})")
        except RpcError as err:
            if err.code != lib.pyte_rc_error(lib.PYTE_EEXIST):
                raise
            continue
        return path
    raise RuntimeError(f"mkdtemp({prefix}): {_MKDTEMP_TRIES} names were "
                       "all taken")


def rmtree(server, path: str) -> None:
    """Remove the directory *path* and everything in it on the RPC
    server: one ``remove_dir_with_files`` RPC.  An empty, relative or
    root path is refused before anything is sent."""
    if not path.startswith("/") or path.rstrip("/") == "":
        raise ValueError(f"rmtree takes an absolute path below /, not "
                         f"{path!r}")
    ffi, lib = _shim()
    out = ffi.new("int *")
    rc = lib.pyte_rpc_remove_dir_with_files(server._handle(), _enc(path),
                                            out)
    server._check_call(rc, out[0], lambda v: v == 0,
                       f"remove_dir_with_files({path})")


def file_size(server, path: str) -> int | None:
    """The size of the file *path* on the RPC server, or None when
    there is no such file.  (``test -s``: there, and not empty, is a
    size above 0.)  Opened, sized by seeking to its end, and closed:
    three RPCs, as this TE's agent answers no ``stat`` RPC (its
    rpc_stat_func() finds no te_stat on the agent: RPC-ERPCNOTSUPP on
    host test).  Any other failure raises."""
    _ffi, lib = _shim()
    try:
        f = open_file(server, path, "r")
    except RpcError as err:
        if err.code == lib.pyte_rc_error(lib.PYTE_ENOENT):
            return None
        raise
    with f:
        return f.seek(0, 2)


def is_executable(server, path: str) -> bool:
    """Is *path* an executable file on the RPC server?  A bare name is
    looked up on the agent's PATH, as ``command -v`` does: one
    ``te_file_check_executable`` RPC."""
    ffi, lib = _shim()
    out = ffi.new("te_errno *")
    rc = lib.pyte_rpc_te_file_check_executable(server._handle(), _enc(path),
                                               out)
    server._check_call(rc, 0, lambda v: True,
                       f"te_file_check_executable({path})")
    return out[0] == 0
