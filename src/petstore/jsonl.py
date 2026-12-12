"""Write and read JSON lines: one JSON value per line.

    writer = open_writer("log/audit.jsonl", 0o600, rotate=Rotate(10 << 20, 3))
    writer.append(entry)
    writer.close()

    for entry in read(stream, Entry.from_json): ...

A line is the format because a write cut short by a kill costs one
unreadable line and not a file that will not parse.

open_writer makes the file's directory, each missing level mode 0700, and
appends. A file that ends mid-line, cut by a kill, has a newline put before
the first new line, so the fragment stays one line of its own. The file is
opened inside its directory's descriptor without following a symlink, so a
path whose last part is a symlink is refused.

append writes each value as one line, in the bytes Go's json.Marshal writes
for the same value: object keys sorted, no spaces, `<`, `>` and `&` escaped
as Go escapes them, and numbers in Go's float64 form. The line goes in a
single write call, under a lock, so threads sharing a Writer never
interleave, and processes appending to one file each land whole lines. Given
rotate, a line that would take the file past max_bytes first moves path to
path.1, path.1 to path.2, and so on to path.<keep>, dropping the oldest.
Rotation counts only what its own Writer wrote, so one file should have one
rotating Writer.

read yields each line that decodes, a final line without its newline
included. A line that does not decode, or is longer than max_line, is
skipped and counted, never yielded; an empty line does not decode. An error
reading the stream is raised once and ends the iteration, and a line it cut
short is skipped.

Given span, a Writer records `jsonl.rotated` on each rotation, and read
records one `jsonl.read` at the end with the counts.
"""

from __future__ import annotations

import contextlib
import errno
import json
import math
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, overload

from petstore.trace._record import _value

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from petstore.trace import Span

__all__ = [
    "DEFAULT_MAX_LINE",
    "ClosedError",
    "JsonlError",
    "Lines",
    "Rotate",
    "RotateError",
    "Writer",
    "marshal",
    "open_writer",
    "read",
]

# The longest line read decodes unless told otherwise: 16 MiB.
DEFAULT_MAX_LINE = 16 << 20

_CHUNK = 64 << 10
_OPEN = os.O_CREAT | os.O_APPEND | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC


class JsonlError(ValueError):
    """Raised for a value that has no JSON line."""


class RotateError(JsonlError):
    """Raised by open_writer for a Rotate with max_bytes below 1 or keep below 0."""


class ClosedError(JsonlError):
    """Raised by append or close after close."""


@dataclass(frozen=True)
class Rotate:
    """Move the file aside when the next line would take it past max_bytes, keeping path.1 (newest) to path.<keep>; keep 0 keeps nothing."""

    max_bytes: int
    keep: int


class Lines(Protocol):
    """What read takes: a binary stream that reads up to a given count of bytes, stopping after a newline."""

    def readline(self, size: int = -1, /) -> bytes:
        """Read up to size bytes, through the first newline."""


def marshal(value: object) -> bytes:
    """Return value's line without its newline, as Go's json.Marshal writes it; JsonlError for a value with no JSON form.

    The form is the span line's, from petstore.trace, with <, > and & escaped
    as json.Marshal escapes them: keys sorted, no spaces, non-ASCII as UTF-8,
    numbers as Go writes a float64.
    """
    try:
        return _value(value, html=True).encode()
    except ValueError as problem:  # TraceError for a value with no JSON form, or UnicodeEncodeError for a lone surrogate
        message = f"jsonl: {problem}"
        raise JsonlError(message) from None
    except RecursionError:
        message = "jsonl: the value nests too deep, or holds itself"
        raise JsonlError(message) from None


def _make_directories(directory: Path) -> None:
    """Make directory and each missing parent, every one mode 0700."""
    missing: list[Path] = []
    at = directory
    while not at.exists() and at != at.parent:
        missing.append(at)
        at = at.parent
    for path in reversed(missing):
        with contextlib.suppress(FileExistsError):
            path.mkdir(mode=0o700)
    if not directory.is_dir():
        raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(directory))


def _open_file(directory: int, name: str, perm: int) -> tuple[int, int, bool]:
    """Open name in directory to append; return it, its size, and whether it ends mid-line."""
    descriptor = os.open(name, _OPEN, perm, dir_fd=directory)
    try:
        size = os.fstat(descriptor).st_size
        cut = size > 0 and os.pread(descriptor, 1, size - 1) != b"\n"
    except OSError:
        os.close(descriptor)
        raise
    return descriptor, size, cut


def _remove(directory: int, name: str) -> None:
    """Remove name, a file or an empty directory, as Go's Remove does; one already gone is no error."""
    with contextlib.suppress(FileNotFoundError):
        try:
            os.unlink(name, dir_fd=directory)
        except IsADirectoryError:
            os.rmdir(name, dir_fd=directory)


def _rename(directory: int, source: str, target: str) -> None:
    """Rename source to target; a source already gone is no error."""
    with contextlib.suppress(FileNotFoundError):
        os.rename(source, target, src_dir_fd=directory, dst_dir_fd=directory)


def _shift(directory: int, name: str, keep: int) -> None:
    """Make room: the oldest kept file goes, each other moves up one, and name becomes name.1; keep 0 removes name."""
    if keep == 0:
        _remove(directory, name)
        return
    _remove(directory, f"{name}.{keep}")
    for i in range(keep - 1, 0, -1):
        _rename(directory, f"{name}.{i}", f"{name}.{i + 1}")
    _rename(directory, name, f"{name}.1")


class Writer:
    """Appends JSON lines to one file. Safe to use from several threads; made by open_writer."""

    def __init__(self, directory: int, name: str, perm: int, rotate: Rotate | None, span: Span | None) -> None:
        """Open name inside directory to append, taking directory over; a failure closes it."""
        try:
            self._file: int | None
            self._file, self._size, self._cut = _open_file(directory, name, perm)
        except OSError:
            os.close(directory)
            raise
        self._lock = threading.Lock()
        self._directory: int | None = directory
        self._name = name
        self._perm = perm
        self._rotate = rotate
        self._span = span

    def append(self, value: object) -> None:
        """Write value as one line, rotating first when the line would take the file past the Rotate limit.

        A value that has no JSON form writes nothing and raises JsonlError.
        """
        line = marshal(value) + b"\n"
        with self._lock:
            directory = self._directory
            if directory is None:
                message = "jsonl: writer closed"
                raise ClosedError(message)
            file = self._file
            if file is None:
                # A rotation moved the file and could not reopen it; try again.
                file, self._size, self._cut = _open_file(directory, self._name, self._perm)
                self._file = file
            rotate = self._rotate
            if rotate is not None and self._size > 0 and self._size + len(line) > rotate.max_bytes:
                file = self._rotate_now(directory, file, rotate)
            self._write(file, line)

    def _write(self, file: int, line: bytes) -> None:
        """Write line, after a newline if the file ends mid-line."""
        if self._cut:
            line = b"\n" + line
        view = memoryview(line)
        while view:
            n = os.write(file, view)
            self._size += n
            view = view[n:]
        self._cut = False

    def _rotate_now(self, directory: int, file: int, rotate: Rotate) -> int:
        """Close file, shift the kept files, and open a fresh one, which is returned."""
        size = self._size
        self._file = None
        os.close(file)
        _shift(directory, self._name, rotate.keep)
        if self._span is not None:
            self._span.event("jsonl.rotated", {"bytes": size, "keep": rotate.keep})
        fresh, self._size, self._cut = _open_file(directory, self._name, self._perm)
        self._file = fresh
        return fresh

    def close(self) -> None:
        """Close the file. append or close after close raises ClosedError."""
        with self._lock:
            if self._directory is None:
                message = "jsonl: writer closed"
                raise ClosedError(message)
            directory, self._directory = self._directory, None
            descriptor, self._file = self._file, None
            try:
                if descriptor is not None:
                    os.close(descriptor)
            finally:
                os.close(directory)


def open_writer(path: str | os.PathLike[str], perm: int, *, rotate: Rotate | None = None, span: Span | None = None) -> Writer:
    """Make path's directory, mode 0700, and open path to append, creating it with perm.

    rotate below its limits raises RotateError; span takes `jsonl.rotated`.
    """
    if rotate is not None and (rotate.max_bytes < 1 or rotate.keep < 0):
        message = f"jsonl: Rotate needs max_bytes at least 1 and keep at least 0: Rotate({rotate.max_bytes}, {rotate.keep})"
        raise RotateError(message)
    target = Path(os.path.normpath(path))
    _make_directories(target.parent)
    return Writer(os.open(target.parent, _DIRECTORY), target.name, perm, rotate, span)


def _refuse(name: str) -> object:
    """Refuse NaN and Infinity, which JSON does not have."""
    raise ValueError(name)


def _finite(text: str) -> float:
    """Read a JSON number as a float, refusing one past float64's range, as Go does."""
    x = float(text)
    if math.isinf(x):
        raise ValueError(text)
    return x


def _parse(line: bytes) -> object:
    """Read one line of JSON as Go's json.Unmarshal reads it into an any; ValueError when it does not decode."""
    return json.loads(line.decode("utf-8", "replace"), parse_constant=_refuse, parse_float=_finite)


@dataclass
class _Counts:
    """What one read saw."""

    lines: int = 0
    skipped: int = 0
    too_long: int = 0


def _next(stream: Lines, limit: int) -> tuple[bytes, bool, bool]:
    """Read one line without its newline or CRLF; return it, whether there was one, and whether it ran past limit.

    A line longer than limit is read to its end and dropped, so memory stays
    near limit however long the line. Part way through, one byte over limit
    is allowed for a carriage return not yet known to end the line.
    """
    line = b""
    read = long = False
    while True:
        part = stream.readline(_CHUNK)
        read = read or bool(part)
        if not long:
            line += part
            if len(line.removesuffix(b"\n")) > limit + 1:
                long, line = True, b""
        if part and not part.endswith(b"\n"):
            continue
        line = line.removesuffix(b"\n").removesuffix(b"\r")
        if len(line) > limit:
            long, line = True, b""
        return line, read, long


@overload
def read(stream: Lines, *, max_line: int = ..., span: Span | None = ...) -> Generator[object]: ...


@overload
def read[T](stream: Lines, decode: Callable[[object], T], *, max_line: int = ..., span: Span | None = ...) -> Generator[T]: ...


def read[T](
    stream: Lines,
    decode: Callable[[object], T] | None = None,
    *,
    max_line: int = DEFAULT_MAX_LINE,
    span: Span | None = None,
) -> Generator[object]:
    """Yield each line of stream decoded: parsed as JSON, then given to decode when there is one.

    A line that does not parse, or that decode refuses by raising ValueError,
    TypeError or LookupError, is skipped and counted, as is one longer than
    max_line bytes without its line end; max_line below 1 keeps
    DEFAULT_MAX_LINE. An OSError reading stream is raised once and ends the
    iteration. With span, one `jsonl.read` event records the counts when the
    iteration ends, however it ends.
    """
    limit = max_line if max_line >= 1 else DEFAULT_MAX_LINE
    counts = _Counts()
    try:
        while True:
            line, was_read, long = _next(stream, limit)
            if not was_read:
                return
            if long:
                counts.too_long += 1
                continue
            try:
                parsed = _parse(line)
                value = parsed if decode is None else decode(parsed)
            except ValueError, TypeError, LookupError, RecursionError:
                counts.skipped += 1
                continue
            counts.lines += 1
            yield value
    finally:
        if span is not None:
            span.event("jsonl.read", {"lines": counts.lines, "skipped": counts.skipped, "too_long": counts.too_long})
