"""Tests for the tracer: spans written as their line when they end, through real files and a real clock seam."""

from __future__ import annotations

import io
import logging
import stat
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

import petstore
from petstore.proc import capture
from petstore.trace import (
    KIND_PRODUCER,
    STATUS_ERROR,
    STATUS_OK,
    Tracer,
    Writer,
    decode,
    new_span_id,
    new_trace_id,
    open_tracer,
    parse_time,
    parse_traceparent,
)

if TYPE_CHECKING:
    from collections.abc import Callable

START = parse_time("2026-12-10T18:00:00Z")
MILLISECOND = 10**6
SPANS = 20
TRACE_DIGITS = 32
SPAN_DIGITS = 16
PAST_9999_NS = 10**21
OWNER_ONLY_FILE = 0o600
OWNER_ONLY_DIRECTORY = 0o700


def clock(start: int, step: int) -> Callable[[], int]:
    """Return a clock that starts at start and moves step nanoseconds on every read."""
    lock = threading.Lock()
    now = [start]

    def read() -> int:
        with lock:
            at = now[0]
            now[0] += step
            return at

    return read


class Kept(logging.Handler):
    """A handler keeping every record it is given."""

    def __init__(self) -> None:
        """Keep nothing yet."""
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        """Keep the record."""
        self.records.append(record)

    def messages(self) -> list[str]:
        """Return the message of each record."""
        return [r.getMessage() for r in self.records]


def kept_logger(kept: Kept) -> logging.Logger:
    """Return a logger of its own that hands every record to kept."""
    logger = logging.getLogger(f"test.trace.{id(kept)}")
    logger.propagate = False
    logger.addHandler(kept)
    return logger


def quiet(_name: str) -> str | None:
    """Return no setting for any name."""
    return None


@dataclass
class Harness:
    """A tracer writing to a buffer, with its log kept."""

    tracer: Tracer
    spans: io.BytesIO
    kept: Kept

    def written(self) -> list[str]:
        """Return the span lines written so far."""
        return self.spans.getvalue().decode().removesuffix("\n").split("\n")


def harness(writer: Writer | None = None, getenv: Callable[[str], str | None] = quiet) -> Harness:
    """Open a tracer on a buffer, with a clock stepping 1ms a read and OTLP off unless getenv sets it."""
    spans, kept = io.BytesIO(), Kept()
    tracer = open_tracer(
        "",
        "svc",
        "host",
        writer=spans if writer is None else writer,
        now=clock(START, MILLISECOND),
        logger=kept_logger(kept),
        getenv=getenv,
    )
    return Harness(tracer, spans, kept)


# COVERS FR-11.4 | positive
def test_span_is_written_once_when_it_ends() -> None:
    """A span writes one line at its first end, carrying its events; a second end and a late event change nothing."""
    h = harness()
    span = h.tracer.start("deliver", kind=KIND_PRODUCER)
    span.event("underrun", {"frames": 3})
    assert h.spans.getvalue() == b""

    span.end(STATUS_OK, "delivered", {"bytes": 10})
    span.end(STATUS_ERROR, "again")
    span.event("late")

    want = (
        f'{{"name":"deliver","kind":"producer","trace_id":"{span.trace_id}","span_id":"{span.span_id}",'
        '"parent_span_id":null,"service":"svc","host":"host",'
        '"start":"2026-12-10T18:00:00.000000000Z","end":"2026-12-10T18:00:00.002000000Z",'
        '"duration_ms":2.000,"status":"ok","reason":"delivered","attrs":{"bytes":10},'
        '"events":[{"name":"underrun","time":"2026-12-10T18:00:00.001000000Z","attrs":{"frames":3}}]}'
    )
    assert h.written() == [want]
    h.tracer.close()


# COVERS FR-11.5 | positive
def test_caller_chooses_ids_and_parent() -> None:
    """Ids and a parent given at start are the span's, in its traceparent and its line."""
    h = harness()
    span = h.tracer.start("x", trace_id="ab" * 16, span_id="cd" * 8, parent="ef" * 8)
    assert span.traceparent == f"00-{'ab' * 16}-{'cd' * 8}-01"

    span.end(STATUS_OK, "done")

    record = decode(h.written()[0])
    assert (record.trace_id, record.span_id, record.parent) == ("ab" * 16, "cd" * 8, "ef" * 8)


# COVERS FR-11.5 | edge
def test_ids_are_made_when_not_given() -> None:
    """An id not given, or given empty, is made new: 32 and 16 hex digits."""
    h = harness()
    a, b = h.tracer.start("a"), h.tracer.start("b", trace_id="", span_id="")
    assert parse_traceparent(a.traceparent) == (a.trace_id, a.span_id)
    assert a.trace_id != b.trace_id
    assert b.span_id
    assert len(new_trace_id()) == TRACE_DIGITS
    assert len(new_span_id()) == SPAN_DIGITS
    assert new_trace_id() != new_trace_id()


# COVERS FR-11.6 | negative
def test_missing_reason_is_written_unstated_and_logged() -> None:
    """A span ended with an empty reason is written as unstated, with an error line naming it."""
    h = harness()
    h.tracer.start("quiet").end(STATUS_OK, "")

    assert '"reason":"unstated"' in h.written()[0]
    (logged,) = h.kept.records
    assert (logged.levelno, logged.getMessage()) == (logging.ERROR, "span ended without a reason: quiet")


# COVERS FR-11.7 | positive
def test_append_keeps_lines_as_given() -> None:
    """A line of JSON, record or not, is written exactly as given, spacing and number form kept."""
    h = harness()
    h.tracer.append([b'{"span_id": "1",  "odd spacing": 20.0}', "[1, 2]"])

    assert h.spans.getvalue() == b'{"span_id": "1",  "odd spacing": 20.0}\n[1, 2]\n'
    assert h.kept.records == []


# COVERS FR-11.7 | negative
def test_append_drops_what_is_not_one_line_of_json() -> None:
    """A line that is not JSON, spans two lines, or holds NaN is dropped, each with an error line."""
    h = harness()
    dropped: list[bytes | str] = [
        b"not json",
        b"{\n}",
        b"{\r}",
        b'{"a": NaN}',
        b"\xff",
        b"\xef\xbb\xbf{}",
        "{}".encode("utf-16-le"),
        b"[" * 100_000,
        "\ud800",
    ]
    h.tracer.append(dropped)

    assert h.spans.getvalue() == b""
    assert h.kept.messages() == ["span line dropped: not one line of JSON"] * len(dropped)


# COVERS FR-11.7 | edge
def test_append_takes_lines_not_one_line() -> None:
    """A number of any length is kept; one str is refused rather than read a character at a time."""
    h = harness()
    long_number = b"[" + b"7" * 5000 + b"]"
    h.tracer.append([long_number])
    assert h.spans.getvalue() == long_number + b"\n"
    with pytest.raises(TypeError):
        h.tracer.append("[1,2]")
    assert h.spans.getvalue() == long_number + b"\n"


# COVERS FR-11.8 | negative
def test_unencodable_span_is_logged_not_written() -> None:
    """A span whose attrs or events hold a value with no JSON form is logged and not written."""
    h = harness()
    h.tracer.start("nan").end(STATUS_OK, "x", {"bad": float("nan")})
    h.tracer.start("object").end(STATUS_OK, "x", {"bad": object()})
    h.tracer.start("huge").end(STATUS_OK, "x", {"bad": 10**400})
    event = h.tracer.start("event")
    event.event("e", {"bad": float("inf")})
    event.end(STATUS_OK, "x")

    assert h.spans.getvalue() == b""
    for message, name in zip(h.kept.messages(), ["nan", "object", "huge", "event"], strict=True):
        assert message.startswith(f"span not written: {name}: "), message


# COVERS FR-11.8 | edge
def test_a_failed_write_is_logged() -> None:
    """A write the device refuses is logged, not raised to the caller of end."""
    with Path("/dev/full").open("wb", buffering=0) as full:
        h = harness(writer=full)
        h.tracer.start("x").end(STATUS_OK, "done")

    assert h.kept.messages() == ["span not written: [Errno 28] No space left on device"]


# COVERS FR-11.8 | edge
def test_a_span_ended_after_close_or_past_9999_is_logged(tmp_path: Path) -> None:
    """A span ended after its tracer closed its file, or at a time with no RFC 3339 form, is logged, not raised."""
    kept = Kept()
    tracer = open_tracer(tmp_path / "spans.jsonl", "s", "h", logger=kept_logger(kept), getenv=quiet)
    late = tracer.start("late")
    tracer.close()
    late.end(STATUS_OK, "done")

    spans, far_kept = io.BytesIO(), Kept()
    far = open_tracer("", "s", "h", writer=spans, now=lambda: PAST_9999_NS, logger=kept_logger(far_kept), getenv=quiet)
    far.start("far").end(STATUS_OK, "done")

    assert kept.messages() == ["span not written: I/O operation on closed file"]
    (far_message,) = far_kept.messages()
    assert far_message.startswith("span not written: far: "), far_message
    assert spans.getvalue() == b""


# COVERS FR-11.9 | positive
def test_parse_traceparent_reads_both_ids() -> None:
    """A version 00 traceparent gives its trace id and parent span id."""
    assert parse_traceparent(f"00-{'ab' * 16}-{'cd' * 8}-01") == ("ab" * 16, "cd" * 8)


# COVERS FR-11.9 | negative
@pytest.mark.parametrize(
    "traceparent",
    [
        "",
        f"01-{'ab' * 16}-{'cd' * 8}-01",
        f"00-{'AB' * 16}-{'cd' * 8}-01",
        f"00-{'0' * 32}-{'cd' * 8}-01",
        f"00-{'ab' * 16}-{'0' * 16}-01",
        f"00-{'ab' * 16}-{'cd' * 8}-1",
        f"00-{'ab' * 16}-{'cd' * 8}-01\n",
        f"00-{'ab' * 16}-{'cd' * 8}-01-00",
    ],
)
def test_parse_traceparent_refuses_others(traceparent: str) -> None:
    """Another version, upper case, an all-zero id, a short flags field or anything trailing is refused."""
    assert parse_traceparent(traceparent) is None


# COVERS FR-11.10 | positive
def test_open_appends_to_a_file_in_a_new_directory(tmp_path: Path) -> None:
    """open_tracer makes the directory owner-only, makes the file owner-only, and appends after what was there."""
    fresh = tmp_path / "new" / "logs" / "spans.jsonl"
    tracer = open_tracer(fresh, "svc", "host", getenv=quiet)
    tracer.start("x").end(STATUS_OK, "done")
    tracer.close()
    assert stat.S_IMODE(fresh.stat().st_mode) == OWNER_ONLY_FILE
    assert stat.S_IMODE(fresh.parent.stat().st_mode) == OWNER_ONLY_DIRECTORY
    assert stat.S_IMODE(fresh.parent.parent.stat().st_mode) == OWNER_ONLY_DIRECTORY
    assert fresh.read_bytes().startswith(b'{"name":"x"')

    tracer = open_tracer(fresh, "svc", "host", getenv=quiet)
    tracer.start("y").end(STATUS_OK, "done")
    tracer.close()
    lines = fresh.read_bytes().splitlines()
    assert [decode(line).name for line in lines] == ["x", "y"]


# COVERS FR-11.10 | negative
def test_open_refuses_a_path_it_cannot_append_to(tmp_path: Path) -> None:
    """A path under a file, or a path that is a directory, is refused at open."""
    blocked = tmp_path / "file"
    blocked.write_bytes(b"")
    with pytest.raises(OSError, match=r"exists|directory"):
        open_tracer(blocked / "spans.jsonl", "s", "h", getenv=quiet)
    with pytest.raises(IsADirectoryError):
        open_tracer(tmp_path, "s", "h", getenv=quiet)


# COVERS FR-11.11 | positive
def test_spans_are_safe_across_threads() -> None:
    """Events racing end from many threads still give one whole line per span."""
    h = harness()
    workers = []
    for _ in range(SPANS):
        span = h.tracer.start("s")
        workers += [threading.Thread(target=span.event, args=("e",)), threading.Thread(target=span.end, args=(STATUS_OK, "done"))]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()

    assert [decode(line).name for line in h.written()] == ["s"] * SPANS


# COVERS FR-11.15 | positive
def test_trace_imports_and_writes_without_the_extra(tmp_path: Path) -> None:
    """With no OpenTelemetry installed, the module imports and writes; asking for OTLP raises ImportError naming the extra."""
    site = tmp_path / "site" / "petstore-0.0.0.dist-info"
    site.mkdir(parents=True)
    (site / "METADATA").write_text("Metadata-Version: 2.1\nName: petstore\nVersion: 0.0.0\n", encoding="utf-8")
    src = Path(petstore.__file__).parent.parent
    child = (
        "import io, sys\n"
        f"sys.path[:0] = [{str(src)!r}, {str(site.parent)!r}]\n"
        "import petstore.trace as t\n"
        "try:\n"
        "    import opentelemetry\n"
        "    print('opentelemetry importable')\n"
        "except ImportError:\n"
        "    pass\n"
        "out = io.BytesIO()\n"
        "t.open_tracer('', 's', 'h', writer=out, getenv=lambda k: None).start('x').end('ok', 'done')\n"
        "print(t.decode(out.getvalue()).name)\n"
        "for call in (lambda: t.open_tracer('', 's', 'h', writer=out, getenv=lambda k: 'http://127.0.0.1:1'),\n"
        "             lambda: t.from_otlp(b'')):\n"
        "    try:\n"
        "        call()\n"
        "    except ImportError as e:\n"
        "        print(e)\n"
    )

    finished = capture([sys.executable, "-S", "-c", child], check=True)

    needs = "OTLP export needs the OpenTelemetry SDK: install petstore[trace]"
    assert finished.stdout.splitlines() == ["x", needs, needs]
