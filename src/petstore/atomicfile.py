"""Write a file so a reader sees the old contents or the new ones, never half of either.

    write("state.json", data, 0o644)
    write_in(root, "state.json", data, 0o644)

The bytes go to a temporary beside the target, are given perm, flushed to
disk, and renamed into place; then the directory is flushed so the rename
survives a crash. Beside the target matters: a temporary elsewhere makes the
move a copy across filesystems, which is not atomic. Each temporary has a
random name, so two writers at once never share one, and a failed write
removes its temporary.

No directory is created: a missing parent is an error, since deciding a
directory should exist belongs to whoever chose the path. write_in confines
the write to root, a directory file descriptor: a name that climbs out of it
raises RootEscapeError, and no directory on the way is followed through a
symlink.

Given span, the write is recorded as an event on that span:
`atomicfile.written`, with the byte count, or `atomicfile.failed`.
"""

from __future__ import annotations

import contextlib
import os
import posixpath
import secrets
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from petstore.trace import Span

__all__ = ["RootEscapeError", "write", "write_in"]

_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
# Only these bits of perm reach the file: Go's FileMode keeps setuid, setgid and sticky elsewhere.
_PERMISSION_BITS = 0o777
_TEMPORARY = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC


class RootEscapeError(OSError):
    """Raised for a name that would put the file outside write_in's root."""


def write(path: str | os.PathLike[str], data: bytes, perm: int, *, span: Span | None = None) -> None:
    """Replace the file at path with data, mode perm."""
    # As Go's filepath.Dir and Base: "dir/sub/" names sub inside dir/sub.
    text = os.fspath(path)
    head, name = posixpath.dirname(text), posixpath.basename(text.rstrip("/"))
    try:
        root = os.open(head or ".", _DIRECTORY)
    except OSError:
        _record(span, None)
        raise
    try:
        write_in(root, name, data, perm, span=span)
    finally:
        os.close(root)


def write_in(root: int, name: str, data: bytes, perm: int, *, span: Span | None = None) -> None:
    """Replace the file name inside the directory open as root with data, mode perm."""
    try:
        _write(root, posixpath.normpath(name), data, perm)
    except OSError:
        _record(span, None)
        raise
    _record(span, len(data))


def _write(root: int, name: str, data: bytes, perm: int) -> None:
    """Open name's directory beneath root and write there."""
    if posixpath.isabs(name) or name == ".." or name.startswith("../"):
        message = f"atomicfile: {name} climbs out of its root"
        raise RootEscapeError(message)
    head, base = posixpath.split(name)
    directory = _beneath(root, head)
    try:
        _replace(directory, base, data, perm)
    finally:
        if directory != root:
            os.close(directory)


def _beneath(root: int, head: str) -> int:
    """Open the directory head inside root, one part at a time and following no symlink; root itself for an empty head."""
    directory = root
    for part in [p for p in head.split("/") if p]:
        try:
            inner = os.open(part, _DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
        finally:
            if directory != root:
                os.close(directory)
        directory = inner
    return directory


def _replace(directory: int, name: str, data: bytes, perm: int) -> None:
    """Write a temporary beside name, flush it, and rename it over name; any failure removes the temporary."""
    temp = f".{name}.{secrets.token_hex(8)}.tmp"
    descriptor = os.open(temp, _TEMPORARY, 0o600, dir_fd=directory)
    try:
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(descriptor, view) :]
            os.fchmod(descriptor, perm & _PERMISSION_BITS)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.rename(temp, name, src_dir_fd=directory, dst_dir_fd=directory)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(temp, dir_fd=directory)
        raise
    os.fsync(directory)


def _record(span: Span | None, written: int | None) -> None:
    """Note the write on span, if there is one: the bytes written, or None for a failure."""
    if span is None:
        return
    if written is None:
        span.event("atomicfile.failed")
    else:
        span.event("atomicfile.written", {"bytes": written})
