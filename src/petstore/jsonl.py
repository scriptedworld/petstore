"""Write and read JSON lines: one JSON value per line.

    writer = open_writer("log/audit.jsonl", 0o600, rotate=Rotate(10 << 20, 3))
    writer.append(entry)
    writer.close()

    for entry in read(stream, Entry.from_json): ...

A line is the format because a write cut short by a kill costs one
unreadable line and not a file that will not parse.

open_writer makes the file's directory, each missing level mode 0700, and
appends. A file that ends mid-line, cut by a kill, has a newline put before
the first new line, so the fragment stays one line of its own; it looks
under an exclusive flock and each write holds a shared one, so another
Writer's line in progress is not mistaken for a cut one. The file is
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

import codecs
import contextlib
import fcntl
import json
import math
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, overload

from petstore._dirs import make_directories
from petstore.trace._record import _value

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from petstore.trace import Span

__all__ = [
    "DEFAULT_MAX_LINE",
    "Chunks",
    "ClosedError",
    "JsonlError",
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
# Only these bits of perm reach the file: Go's FileMode keeps setuid, setgid and sticky elsewhere.
_PERMISSION_BITS = 0o777
_REPLACEMENT = chr(0xFFFD)
_SURROGATE = re.compile(f"[{chr(0xD800)}-{chr(0xDFFF)}]")
_GO_UTF8 = "petstore.jsonl.go-utf8"


def _one_byte_at_a_time(problem: UnicodeError) -> tuple[str, int]:
    """Replace one bad byte with U+FFFD and go on from the next, as Go's decoder does; Python's replace takes a whole bad sequence."""
    if not isinstance(problem, UnicodeDecodeError):
        raise problem
    return _REPLACEMENT, problem.start + 1


codecs.register_error(_GO_UTF8, _one_byte_at_a_time)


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


class Chunks(Protocol):
    """What read takes: a binary stream, such as a file opened "rb" or a BytesIO."""

    def read1(self, size: int = -1, /) -> bytes:
        """Return up to size bytes, what is held or one read's worth, and b"" at the end."""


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


def _open_file(directory: int, name: str, perm: int) -> tuple[int, int, bool]:
    """Open name in directory to append; return it, its size, and whether it ends mid-line.

    It looks under an exclusive flock, and every write holds a shared one,
    so a line another Writer is part way through is not taken for a cut one.
    """
    descriptor = os.open(name, _OPEN, perm & _PERMISSION_BITS, dir_fd=directory)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        try:
            size = os.fstat(descriptor).st_size
            cut = size > 0 and os.pread(descriptor, 1, size - 1) != b"\n"
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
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
        """Write line, after a newline if the file ends mid-line, holding a shared flock so a Writer opening the file waits for it."""
        if self._cut:
            line = b"\n" + line
        view = memoryview(line)
        fcntl.flock(file, fcntl.LOCK_SH)
        try:
            while view:
                n = os.write(file, view)
                self._size += n
                view = view[n:]
        finally:
            fcntl.flock(file, fcntl.LOCK_UN)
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
    make_directories(target.parent)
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


def _whole(text: str) -> int:
    """Read a JSON integer, refusing one past float64's range, as Go's any holds it."""
    n = int(text)
    try:
        float(n)
    except OverflowError:
        raise ValueError(text) from None
    return n


def _go_strings(v: object) -> object:
    """Replace each lone surrogate in v's strings with U+FFFD, as Go reads an escape that is half a surrogate pair."""
    match v:
        case str():
            return _SURROGATE.sub(_REPLACEMENT, v)
        case list():
            return [_go_strings(item) for item in v]
        case dict():
            return {_go_strings(k): _go_strings(item) for k, item in v.items()}
    return v


def _parse(line: bytes) -> object:
    """Read one line of JSON as Go's json.Unmarshal reads it into an any; ValueError when it does not decode."""
    parsed = json.loads(line.decode("utf-8", _GO_UTF8), parse_constant=_refuse, parse_float=_finite, parse_int=_whole)
    return _go_strings(parsed) if b"\\u" in line else parsed


@dataclass
class _Counts:
    """What one read saw."""

    lines: int = 0
    skipped: int = 0
    too_long: int = 0


@dataclass
class _Line:
    """One line as read.

    Its bytes without the line end, whether any byte was read, whether it ran
    past the limit, whether the stream ended, and the error that cut it short.
    """

    text: bytes = b""
    read: bool = False
    long: bool = False
    end: bool = False
    problem: OSError | None = None


class _Reader:
    """Splits a stream into lines, holding what one read returned past the line it needed."""

    def __init__(self, stream: Chunks) -> None:
        """Read from stream."""
        self._stream = stream
        self._held = b""

    def line(self, limit: int) -> _Line:
        """Read one line.

        A line longer than limit is read to its end and dropped, so memory
        stays near limit however long the line. Part way through, one byte
        over limit is allowed for a carriage return not yet known to end the
        line. Bytes a read returned before an error are kept, so the line the
        error cut short is seen and counted.
        """
        got = _Line()
        while True:
            newline = self._held.find(b"\n") + 1
            cut = newline or len(self._held)
            _add(got, self._held[:cut], limit)
            self._held = self._held[cut:]
            if newline:
                return _finish(got, limit)
            try:
                self._held = self._stream.read1(_CHUNK)
            except OSError as problem:
                got.problem = problem
                return got
            if not self._held:
                got.end = True
                return _finish(got, limit)


def _add(got: _Line, part: bytes, limit: int) -> None:
    """Add part to got, dropping the text once it is past limit with room for a carriage return."""
    got.read = got.read or bool(part)
    if not got.long:
        got.text += part
        if len(got.text.removesuffix(b"\n")) > limit + 1:
            got.long, got.text = True, b""


def _finish(got: _Line, limit: int) -> _Line:
    """Take the line end off got's text and judge its length against limit."""
    got.text = got.text.removesuffix(b"\n").removesuffix(b"\r")
    if len(got.text) > limit:
        got.long, got.text = True, b""
    return got


_SKIPPED = object()


def _decode[T](got: _Line, decode: Callable[[object], T] | None, counts: _Counts) -> object:
    """Count one line and return its value, or _SKIPPED for a line too long, cut short by an error, or that does not decode."""
    if got.long:
        counts.too_long += 1
        return _SKIPPED
    if got.problem is not None:
        counts.skipped += 1
        return _SKIPPED
    try:
        parsed = _parse(got.text)
        value = parsed if decode is None else decode(parsed)
    except ValueError, TypeError, LookupError, RecursionError:
        counts.skipped += 1
        return _SKIPPED
    counts.lines += 1
    return value


@overload
def read(stream: Chunks, *, max_line: int = ..., span: Span | None = ...) -> Generator[object]: ...


@overload
def read[T](stream: Chunks, decode: Callable[[object], T], *, max_line: int = ..., span: Span | None = ...) -> Generator[T]: ...


def read[T](
    stream: Chunks,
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
    iteration; the line it cut short is skipped and counted. Strings read as
    Go reads them: a bad UTF-8 byte or a lone surrogate escape becomes
    U+FFFD, and a number past float64's range does not decode. With span, one `jsonl.read` event records the counts when the
    iteration ends, however it ends.
    """
    limit = max_line if max_line >= 1 else DEFAULT_MAX_LINE
    counts = _Counts()
    reader = _Reader(stream)
    try:
        while True:
            got = reader.line(limit)
            if got.read:
                value = _decode(got, decode, counts)
                if value is not _SKIPPED:
                    yield value
            if got.problem is not None:
                raise got.problem
            if got.end:
                return
    finally:
        if span is not None:
            span.event("jsonl.read", {"lines": counts.lines, "skipped": counts.skipped, "too_long": counts.too_long})
