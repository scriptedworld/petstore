"""Tests for jsonl: JSON lines appended, rotated and read, through real files, threads and processes."""

from __future__ import annotations

import fcntl
import io
import json
import os
import stat
import sys
import threading
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from petstore import jsonl
from petstore.proc import spawn
from petstore.trace import STATUS_OK, open_tracer

if TYPE_CHECKING:
    from collections.abc import Buffer, Iterable

    from petstore.trace import Span

DATA = Path(__file__).parent / "data"
OWNER_ONLY = 0o600
GROUP_READABLE = 0o640
PRIVATE_DIRECTORY = 0o700
THREADS = 8
PER_THREAD = 50
PIPE_BUFFER_PLUS = 16 << 10
DIGITS = 10
PATIENCE = 5.0


def rec(value: object) -> int:
    """Decode a line as the tests' record, an object whose n is an int; TypeError or KeyError otherwise."""
    if not isinstance(value, dict):
        raise TypeError(value)
    n = value["n"]
    if not isinstance(n, int) or isinstance(n, bool):
        raise TypeError(n)
    return n


def records(ns: Iterable[int]) -> list[dict[str, int]]:
    """Return a record for each n."""
    return [{"n": n} for n in ns]


def append_all(writer: jsonl.Writer, ns: Iterable[int]) -> None:
    """Append a record for each n."""
    for value in records(ns):
        writer.append(value)


def read_ns(stream: bytes, max_line: int = jsonl.DEFAULT_MAX_LINE) -> list[int]:
    """Read every record's n from stream."""
    return list(jsonl.read(io.BytesIO(stream), rec, max_line=max_line))


def spanned() -> tuple[Span, io.BytesIO]:
    """Return a span and the buffer its tracer writes its line to."""
    out = io.BytesIO()
    tracer = open_tracer("", "s", "h", writer=out, getenv=lambda _name: None)
    return tracer.start("work"), out


def events(out: io.BytesIO) -> list[tuple[object, object]]:
    """Return each event of the one span line written to out, as its name and attrs."""
    return [(e["name"], e["attrs"]) for e in json.loads(out.getvalue())["events"]]


# COVERS FR-13.1 | positive
def test_open_appends_to_what_the_file_holds(tmp_path: Path) -> None:
    """Verify open_writer appends after the lines already there."""
    path = tmp_path / "a" / "b" / "log.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(b'{"n":1}\n')
    writer = jsonl.open_writer(path, OWNER_ONLY)
    append_all(writer, [2])
    writer.close()
    assert path.read_bytes() == b'{"n":1}\n{"n":2}\n'


# A line cut by a kill stays one unreadable line; the next value is whole.
#
# COVERS FR-13.1 | positive
def test_open_after_a_cut_line_starts_a_new_line(tmp_path: Path) -> None:
    """Verify a file ending mid-line gets a newline before the first new line, and only before it."""
    path = tmp_path / "log.jsonl"
    path.write_bytes(b'{"n":1}\n{"n":')
    writer = jsonl.open_writer(path, OWNER_ONLY)
    append_all(writer, [2, 3])
    writer.close()
    assert path.read_bytes() == b'{"n":1}\n{"n":\n{"n":2}\n{"n":3}\n'


# A Writer elsewhere holds a shared flock while it writes, so open_writer
# waits for it rather than reading its half-written line as one a kill cut.
#
# COVERS FR-13.1 | edge
def test_open_waits_for_a_line_another_writer_is_part_way_through(tmp_path: Path) -> None:
    """Verify open_writer looks at the file's end only once a writer holding the shared flock lets go."""
    path = tmp_path / "log.jsonl"
    path.write_bytes(b'{"n":1}\n{"n":')
    other = os.open(path, os.O_WRONLY | os.O_APPEND)
    fcntl.flock(other, fcntl.LOCK_SH)
    opened: list[jsonl.Writer] = []
    thread = threading.Thread(target=lambda: opened.append(jsonl.open_writer(path, OWNER_ONLY)), daemon=True)
    thread.start()
    thread.join(0.1)
    assert opened == [], "open_writer looked at the file while another writer was part way through a line"
    os.write(other, b"2}\n")
    fcntl.flock(other, fcntl.LOCK_UN)
    os.close(other)
    thread.join(PATIENCE)
    writer = opened[0]
    append_all(writer, [3])
    writer.close()
    assert path.read_bytes() == b'{"n":1}\n{"n":2}\n{"n":3}\n'


# COVERS FR-13.1 | positive
def test_open_makes_each_missing_directory_private(tmp_path: Path) -> None:
    """Verify every directory open_writer makes is mode 0700, and the file takes perm."""
    fresh = tmp_path / "c" / "d" / "log.jsonl"
    jsonl.open_writer(fresh, GROUP_READABLE).close()
    for directory in (tmp_path / "c", tmp_path / "c" / "d"):
        assert stat.S_IMODE(directory.stat().st_mode) == PRIVATE_DIRECTORY
    assert stat.S_IMODE(fresh.stat().st_mode) == GROUP_READABLE
    # Setuid, setgid and sticky in perm do not reach the file, as Go's FileMode cannot carry them there.
    special = tmp_path / "special.jsonl"
    jsonl.open_writer(special, 0o4000 | GROUP_READABLE).close()
    assert stat.S_IMODE(special.stat().st_mode) == GROUP_READABLE


# COVERS FR-13.1 | negative
def test_open_fails_where_the_file_cannot_be(tmp_path: Path) -> None:
    """Verify a directory under a file, a directory in place of the file, and a symlinked file are refused."""
    file = tmp_path / "file"
    file.write_bytes(b"")
    with pytest.raises(NotADirectoryError):
        jsonl.open_writer(file / "log.jsonl", OWNER_ONLY)
    with pytest.raises(NotADirectoryError):
        jsonl.open_writer(file / "deeper" / "log.jsonl", OWNER_ONLY)
    (tmp_path / "taken").mkdir()
    with pytest.raises(IsADirectoryError):
        jsonl.open_writer(tmp_path / "taken", OWNER_ONLY)
    (tmp_path / "link.jsonl").symlink_to(file)
    with pytest.raises(OSError, match=r"link\.jsonl"):
        jsonl.open_writer(tmp_path / "link.jsonl", OWNER_ONLY)
    assert file.read_bytes() == b""


# COVERS FR-13.2 | positive
def test_append_writes_go_marshal_bytes(tmp_path: Path) -> None:
    """Verify each value of the shared fixture, read back and appended, is written byte for byte as Go writes it."""
    want = (DATA / "jsonl-append.jsonl").read_bytes()
    path = tmp_path / "log.jsonl"
    writer = jsonl.open_writer(path, OWNER_ONLY)
    for line in want.splitlines():
        writer.append(json.loads(line))
    writer.append({"t": (1, 2), "big": 2**64, "nl": "a\nb"})
    writer.close()
    assert path.read_bytes() == want + b'{"big":18446744073709552000,"nl":"a\\nb","t":[1,2]}\n'


# COVERS FR-13.2 | negative
@pytest.mark.parametrize(
    "value",
    [{1: "x"}, float("nan"), float("inf"), {"s": {1, 2}}, b"bytes", "\ud800", object()],
    ids=["int key", "nan", "inf", "set", "bytes", "lone surrogate", "object"],
)
def test_append_writes_nothing_for_a_value_with_no_json_form(tmp_path: Path, value: object) -> None:
    """Verify a value with no JSON line raises JsonlError and writes nothing."""
    path = tmp_path / "log.jsonl"
    writer = jsonl.open_writer(path, OWNER_ONLY)
    with pytest.raises(jsonl.JsonlError):
        writer.append(value)
    writer.close()
    assert path.read_bytes() == b""


# COVERS FR-13.2 | negative
def test_a_value_that_holds_itself_has_no_line() -> None:
    """Verify a list that contains itself raises JsonlError rather than recursing without end."""
    loop: list[object] = []
    loop.append(loop)
    with pytest.raises(jsonl.JsonlError, match="nests too deep"):
        jsonl.marshal(loop)


# Two Writers on one file, each shared by threads, with lines larger than a
# pipe buffer: every line read back is whole.
#
# COVERS FR-13.3 | positive
def test_concurrent_appends_land_whole_lines(tmp_path: Path) -> None:
    """Verify threads on two Writers sharing one file never interleave a line."""
    path = tmp_path / "log.jsonl"
    writers = [jsonl.open_writer(path, OWNER_ONLY), jsonl.open_writer(path, OWNER_ONLY)]
    failures: list[BaseException] = []

    def run(g: int) -> None:
        for i in range(PER_THREAD):
            n = g * 100 + i
            try:
                writers[g % 2].append({"n": n, "s": str(n % DIGITS) * PIPE_BUFFER_PLUS})
            except OSError as problem:
                failures.append(problem)

    threads = [threading.Thread(target=run, args=(g,)) for g in range(THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for writer in writers:
        writer.close()
    assert failures == []
    lines = path.read_bytes().splitlines()
    whole = [v for v in jsonl.read(io.BytesIO(path.read_bytes())) if isinstance(v, dict) and v["s"] == str(v["n"] % DIGITS) * PIPE_BUFFER_PLUS]
    assert len(lines) == THREADS * PER_THREAD
    assert len(whole) == THREADS * PER_THREAD


_CHILD = """
import sys
from petstore import jsonl
writer = jsonl.open_writer(sys.argv[1], 0o600)
for i in range(int(sys.argv[3])):
    n = int(sys.argv[2]) * 1000 + i
    writer.append({"n": n, "s": str(n % 10) * (16 << 10)})
writer.close()
"""


# COVERS FR-13.3 | positive
def test_appends_from_processes_land_whole_lines(tmp_path: Path) -> None:
    """Verify two processes appending to one file each land whole lines."""
    path = tmp_path / "log.jsonl"
    child = tmp_path / "child.py"
    child.write_text(_CHILD)
    count = 40
    children = [spawn([sys.executable, str(child), str(path), str(p), str(count)], timeout=60) for p in range(2)]
    assert [c.wait() for c in children] == [0, 0]
    values = [v for v in jsonl.read(io.BytesIO(path.read_bytes())) if isinstance(v, dict)]
    assert len(path.read_bytes().splitlines()) == 2 * count
    assert all(v["s"] == str(v["n"] % DIGITS) * PIPE_BUFFER_PLUS for v in values)
    assert len(values) == 2 * count


# COVERS FR-13.4 | positive
def test_rotate_keeps_the_newest_files_as_the_shared_fixture_says(tmp_path: Path) -> None:
    """Verify the rotation scenario in the shared fixture leaves exactly the files it names."""
    scenario = json.loads((DATA / "jsonl-rotate.json").read_text())
    writer = jsonl.open_writer(tmp_path / "log.jsonl", OWNER_ONLY, rotate=jsonl.Rotate(scenario["max_bytes"], scenario["keep"]))
    for value in scenario["append"]:
        writer.append(value)
    writer.close()
    assert {p.name: p.read_text() for p in tmp_path.iterdir()} == scenario["files"]


# COVERS FR-13.4 | positive
def test_rotate_writes_a_long_line_whole_and_keep_zero_keeps_nothing(tmp_path: Path) -> None:
    """Verify a line over the limit still goes into an empty file, and keep 0 removes the old file."""
    big = tmp_path / "big.jsonl"
    writer = jsonl.open_writer(big, OWNER_ONLY, rotate=jsonl.Rotate(4, 1))
    append_all(writer, [10, 11])
    writer.close()
    assert big.read_bytes() == b'{"n":11}\n'
    assert Path(f"{big}.1").read_bytes() == b'{"n":10}\n'

    none = tmp_path / "none.jsonl"
    writer = jsonl.open_writer(none, OWNER_ONLY, rotate=jsonl.Rotate(8, 0))
    append_all(writer, [1, 2])
    writer.close()
    assert none.read_bytes() == b'{"n":2}\n'
    assert not Path(f"{none}.1").exists()


# COVERS FR-13.4 | negative
@pytest.mark.parametrize(("max_bytes", "keep"), [(0, 1), (8, -1)])
def test_rotate_refuses_bad_limits(tmp_path: Path, max_bytes: int, keep: int) -> None:
    """Verify max_bytes below 1 or keep below 0 is refused before anything is made."""
    with pytest.raises(jsonl.RotateError):
        jsonl.open_writer(tmp_path / "d" / "log.jsonl", OWNER_ONLY, rotate=jsonl.Rotate(max_bytes, keep))
    assert not (tmp_path / "d").exists()


# A path.1 that cannot be dropped fails the append; once it is gone the
# Writer reopens and rotates.
#
# COVERS FR-13.4 | negative
def test_a_failed_rotation_is_reported_and_recovers(tmp_path: Path) -> None:
    """Verify a kept name held by a non-empty directory fails the append, and the Writer recovers once it is gone."""
    path = tmp_path / "log.jsonl"
    blocker = tmp_path / "log.jsonl.1"
    (blocker / "x").mkdir(parents=True)
    writer = jsonl.open_writer(path, OWNER_ONLY, rotate=jsonl.Rotate(8, 1))
    append_all(writer, [1])
    with pytest.raises(OSError, match=r"log\.jsonl\.1"):
        append_all(writer, [2])
    (blocker / "x").rmdir()
    blocker.rmdir()
    append_all(writer, [3])
    writer.close()
    assert path.read_bytes() == b'{"n":3}\n'
    assert blocker.read_bytes() == b'{"n":1}\n'


# An empty directory in a kept name is removed, as Go's Remove removes it.
#
# COVERS FR-13.4 | positive
def test_rotation_drops_an_empty_directory_in_the_oldest_name(tmp_path: Path) -> None:
    """Verify an empty directory at path.keep is dropped like a file."""
    path = tmp_path / "log.jsonl"
    (tmp_path / "log.jsonl.1").mkdir()
    writer = jsonl.open_writer(path, OWNER_ONLY, rotate=jsonl.Rotate(8, 1))
    append_all(writer, [1, 2])
    writer.close()
    assert Path(f"{path}.1").read_bytes() == b'{"n":1}\n'


# With keep 0, a path that became a non-empty directory cannot be dropped,
# and then cannot be reopened.
#
# COVERS FR-13.4 | negative
def test_a_path_that_cannot_be_dropped_fails_the_append(tmp_path: Path) -> None:
    """Verify both the drop and the reopen fail, each raising."""
    path = tmp_path / "log.jsonl"
    writer = jsonl.open_writer(path, OWNER_ONLY, rotate=jsonl.Rotate(8, 0))
    append_all(writer, [1])
    path.rename(tmp_path / "moved")
    (path / "x").mkdir(parents=True)
    with pytest.raises(OSError, match=r"log\.jsonl"):
        append_all(writer, [2])
    with pytest.raises(IsADirectoryError):
        append_all(writer, [3])
    writer.close()


# COVERS FR-13.5 | positive
# COVERS FR-13.5 | negative
def test_append_and_close_after_close_are_refused(tmp_path: Path) -> None:
    """Verify close closes the file, and append or close after it raises ClosedError."""
    path = tmp_path / "log.jsonl"
    writer = jsonl.open_writer(path, OWNER_ONLY)
    append_all(writer, [1])
    writer.close()
    with pytest.raises(jsonl.ClosedError):
        append_all(writer, [2])
    with pytest.raises(jsonl.ClosedError):
        writer.close()
    assert path.read_bytes() == b'{"n":1}\n'


# COVERS FR-13.6 | positive
def test_read_yields_what_the_shared_fixture_says(tmp_path: Path) -> None:
    """Verify the shared read fixture yields the values and counts Go's jsonl yields for it."""
    want = json.loads((DATA / "jsonl-read.want.json").read_text())
    fixture = (DATA / "jsonl-read.jsonl").read_bytes()
    assert b'{"n":2}\r\n' in fixture, "the fixture's CRLF line was normalised away"
    span, out = spanned()
    with (DATA / "jsonl-read.jsonl").open("rb") as stream:
        got = list(jsonl.read(stream, max_line=want["max_line"], span=span))
    span.end(STATUS_OK, "read")
    assert got == want["yielded"]
    assert events(out) == [("jsonl.read", {"lines": want["lines"], "skipped": want["skipped"], "too_long": want["too_long"]})]
    assert not list(tmp_path.iterdir())


# COVERS FR-13.6 | negative
def test_read_skips_lines_that_do_not_decode() -> None:
    """Verify lines that are not JSON, empty, or refused by decode are skipped, and a stop ends the read."""
    assert read_ns(b'{"n":1}\nnot json\n\n{"n":"x"}\n{"n":2}\r\n[]\n{"n":3}') == [1, 2, 3]
    assert read_ns(b'{"n":1}\n{"n":') == [1]
    first = jsonl.read(io.BytesIO(b'{"n":1}\n{"n":2}\n'), rec)
    assert next(first) == 1
    first.close()


# Strings and numbers read as Go reads them into an any.
#
# COVERS FR-13.6 | edge
def test_read_takes_bad_text_and_huge_numbers_as_go_does() -> None:
    """Verify each bad UTF-8 byte and each lone surrogate escape reads as U+FFFD, and a number past float64 is skipped."""
    replacement = chr(0xFFFD)
    stream = b'{"s":"\xf0\x9f\x98"}\n["\\udc00\\ud83d\\ude00"]\n' + b"-1" + b"0" * 400 + b"\n1e-400\n"
    assert list(jsonl.read(io.BytesIO(stream))) == [{"s": replacement * 3}, [replacement + chr(0x1F600)], 0.0]


# COVERS FR-13.7 | positive
# COVERS FR-13.7 | negative
def test_read_skips_a_line_over_the_limit() -> None:
    """Verify a line one byte over max_line is skipped and counted, one at it is read, and below 1 keeps the default."""
    at = b'{"n":1,"s":"' + b"a" * 80000 + b'"}'  # past read's 64 KiB chunk
    over = b'{"n":2,"s":"' + b"a" * 80001 + b'"}'
    assert read_ns(at + b"\n" + over + b"\n" + b'{"n":3}\n' + over, max_line=len(at)) == [1, 3]
    huge = b'{"n":4,"s":"' + b"a" * jsonl.DEFAULT_MAX_LINE + b'"}'
    assert read_ns(huge + b'\n{"n":5}\n', max_line=0) == [5]
    fits = b'{"n":6,"s":"' + b"a" * (jsonl.DEFAULT_MAX_LINE - 14) + b'"}'
    assert len(fits) == jsonl.DEFAULT_MAX_LINE
    assert read_ns(fits) == [6]


# "\r\n" is not counted toward the limit, at a line end or across read's chunk.
#
# COVERS FR-13.7 | positive
def test_the_limit_does_not_count_crlf() -> None:
    """Verify a line at the limit with CRLF is read, and one byte over is skipped."""
    at = b'{"n":1,"s":"' + b"a" * 80000 + b'"}'
    over = b'{"n":2,"s":"' + b"a" * 80001 + b'"}'
    assert read_ns(at + b"\r\n" + over + b"\r\n" + b'{"n":3}\r\n', max_line=len(at)) == [1, 3]
    assert read_ns(b'{"n":1}\r\n', max_line=7) == [1]


class _Failing(io.RawIOBase):
    """A raw stream that gives its bytes, then fails as reading a directory fails."""

    def __init__(self, data: bytes, directory: Path) -> None:
        """Give data, then read from directory."""
        super().__init__()
        self._data = data
        self._directory = directory

    def readable(self) -> bool:
        """Say the stream reads."""
        return True

    def readinto(self, buffer: Buffer, /) -> int:
        """Copy the data out, then read the directory, which raises IsADirectoryError."""
        view = memoryview(buffer).cast("B")
        if self._data:
            n = min(len(view), len(self._data))
            view[:n] = self._data[:n]
            self._data = self._data[n:]
            return n
        descriptor = os.open(self._directory, os.O_RDONLY)
        try:
            return os.readv(descriptor, [view])
        finally:
            os.close(descriptor)


# COVERS FR-13.8 | negative
def test_a_read_error_is_raised_once_and_ends(tmp_path: Path) -> None:
    """Verify an error reading the stream is raised after the lines before it, and the line it cut is skipped."""
    span, out = spanned()
    stream = io.BufferedReader(_Failing(b'{"n":1}\n{"n":2}', tmp_path))
    got: list[int] = []
    with pytest.raises(IsADirectoryError):
        got.extend(jsonl.read(stream, rec, span=span))
    span.end(STATUS_OK, "read")
    assert got == [1]
    assert events(out) == [("jsonl.read", {"lines": 1, "skipped": 1, "too_long": 0})]


# COVERS FR-13.9 | positive
def test_rotation_and_read_are_recorded_on_the_span(tmp_path: Path) -> None:
    """Verify jsonl.rotated carries the bytes rotated and keep, and jsonl.read the three counts."""
    span, out = spanned()
    writer = jsonl.open_writer(tmp_path / "log.jsonl", OWNER_ONLY, rotate=jsonl.Rotate(8, 1), span=span)
    append_all(writer, [1, 2])
    writer.close()
    list(jsonl.read(io.BytesIO(b'{"n":1}\nbad\n' + b"a" * 20 + b'\n{"n":2}'), max_line=10, span=span))
    stopped = jsonl.read(io.BytesIO(b'{"n":1}\n{"n":2}\n'), span=span)
    next(stopped)
    stopped.close()
    span.end(STATUS_OK, "done")
    assert events(out) == [
        ("jsonl.rotated", {"bytes": 8, "keep": 1}),
        ("jsonl.read", {"lines": 2, "skipped": 1, "too_long": 1}),
        ("jsonl.read", {"lines": 1, "skipped": 0, "too_long": 0}),
    ]
