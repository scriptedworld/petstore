"""Tests for span records in the canonical O3 line."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from petstore.trace import Event, Record, TraceError, decode, encode, format_time, parse_time

DATA = Path(__file__).parent / "data"
SECOND = 10**9


def _lines(name: str) -> list[str]:
    """Read a fixture file as its lines, split on newline alone: splitlines also splits on U+2028."""
    return (DATA / name).read_text(encoding="utf-8").removesuffix("\n").split("\n")


BASE = Record(
    name="x",
    kind="internal",
    trace_id="ab" * 16,
    span_id="cd" * 8,
    parent=None,
    service="s",
    host="h",
    start_ns=0,
    end_ns=0,
    status="ok",
    reason="done",
)


# COVERS FR-11.1 | positive
def test_conformance_fixture() -> None:
    """Each input, decoded and encoded again, is its expected line byte for byte, as spackler's is."""
    inputs, expected = _lines("conformance-in.jsonl"), _lines("conformance-out.jsonl")
    assert len(inputs) == len(expected)
    for given, want in zip(inputs, expected, strict=True):
        assert encode(decode(given)) == want


# COVERS FR-11.1 | edge
@pytest.mark.parametrize(
    ("value", "written"),
    [
        (20.0, "20"),
        (0.25, "0.25"),
        (1e-7, "1e-7"),
        (1e21, "1e+21"),
        (-3.5, "-3.5"),
        (2**53, "9007199254740992"),
        (2**64, "18446744073709552000"),
        (1e-6, "0.000001"),
        (-0.0, "-0"),
        (1.5e300, "1.5e+300"),
        (True, "true"),
        ((1, "a"), '[1,"a"]'),
        ("<&>" + chr(0x2029), '"<&>\\u2029"'),
    ],
)
def test_values_take_the_canonical_form(value: object, written: str) -> None:
    """A value is written as Go's encoding/json writes it."""
    assert encode(replace(BASE, attrs={"x": value})).endswith(f'"attrs":{{"x":{written}}}}}')


# COVERS FR-11.1 | negative
@pytest.mark.parametrize("value", [float("nan"), float("inf"), object()])
def test_values_with_no_json_form_are_refused(value: object) -> None:
    """NaN, Inf and anything that is not JSON are refused."""
    with pytest.raises(TraceError):
        encode(replace(BASE, attrs={"x": value}))


# COVERS FR-11.2 | negative
@pytest.mark.parametrize(
    "line",
    [
        "not json",
        '{"name":"x"}',
        "[1]",
        '{"span_id":"a","start":"yesterday","end":"2026-12-10T18:00:00Z"}',
        '{"span_id":"a","start":"2026-13-10T18:00:00Z","end":"2026-12-10T18:00:00Z"}',
        '{"span_id":"a","start":"2026-12-10T18:00:00Z","end":"2026-12-10T18:00:00Z","attrs":[1]}',
        '{"span_id":"a","start":"2026-12-10T18:00:00Z","end":"2026-12-10T18:00:00Z","attrs":{"a":NaN}}',
        '{"span_id":"a","start":"2026-12-10T18:00:00Z","end":"2026-12-10T18:00:00Z","events":[1]}',
        '{"span_id":"a","start":"2026-12-10T18:00:00Z","end":"2026-12-10T18:00:00Z","events":{"a":{}}}',
    ],
)
def test_lines_that_are_not_records_are_refused(line: str) -> None:
    """A line with no span_id, bad times, or attrs that are not an object is not a record."""
    with pytest.raises(TraceError):
        decode(line)


# COVERS FR-11.2 | positive
def test_decode_reads_every_field() -> None:
    """Decode keeps ids, parent, times to the nanosecond, and events."""
    record = decode(_lines("conformance-in.jsonl")[1])
    assert record.parent == "cd" * 8
    assert record.start_ns == parse_time("2026-12-10T17:00:00.123456789Z")
    assert record.events[1] == Event("gave-up", parse_time("2026-12-10T17:00:00.22Z"), {})


# COVERS FR-11.3 | positive
def test_times_keep_nanoseconds_and_offsets() -> None:
    """A time is whole nanoseconds, read with any offset and written in UTC with nine digits."""
    at = parse_time("2026-12-10T18:00:00.000000001+01:00")
    assert format_time(at) == "2026-12-10T17:00:00.000000001Z"
    assert parse_time("2026-12-10T17:00:00-00:30") == parse_time("2026-12-10T17:30:00Z")


# COVERS FR-11.3 | edge
@pytest.mark.parametrize(
    ("start", "end", "written"),
    [(0, 999, "0.000"), (0, 1_500_001_500, "1500.001"), (2 * SECOND, SECOND, "-1000.000"), (1000, 0, "-0.001")],
)
def test_duration_is_truncated_microseconds(start: int, end: int, written: str) -> None:
    """duration_ms is whole microseconds over 1000, truncated toward zero, with three decimals."""
    assert f'"duration_ms":{written},' in encode(replace(BASE, start_ns=start, end_ns=end))


TIMES = '"start":"2026-12-10T18:00:00Z","end":"2026-12-10T18:00:00Z"'


# COVERS FR-11.16 | negative
@pytest.mark.parametrize(
    "fields",
    [
        '"span_id":5',
        '"span_id":"a","name":5',
        '"span_id":"a","kind":true',
        '"span_id":"a","trace_id":[]',
        '"span_id":"a","parent_span_id":7',
        '"span_id":"a","service":{}',
        '"span_id":"a","host":1.5',
        '"span_id":"a","status":false',
        '"span_id":"a","reason":0',
        '"span_id":"a","events":[{"name":1,"time":"2026-12-10T18:00:00Z"}]',
    ],
)
def test_decode_refuses_wrongly_typed_fields(fields: str) -> None:
    """A string field holding another type is refused, as Go's Decode refuses it."""
    with pytest.raises(TraceError, match="not a string"):
        decode(f"{{{fields},{TIMES}}}")


# COVERS FR-11.16 | negative
@pytest.mark.parametrize("times", ['"start":5,"end":"2026-12-10T18:00:00Z"', '"start":"2026-12-10T18:00:00Z","end":null'])
def test_decode_refuses_times_that_are_not_strings(times: str) -> None:
    """A start or end that is not a string is refused; null reads as empty, which is no time."""
    with pytest.raises(TraceError):
        decode(f'{{"span_id":"a",{times}}}')


# COVERS FR-11.16 | edge
def test_decode_reads_null_string_fields_as_empty() -> None:
    """A null string field reads as empty, and a null parent as a root, as Go reads them."""
    record = decode(f'{{"span_id":"a","name":null,"parent_span_id":null,{TIMES}}}')
    assert (record.name, record.parent) == ("", None)


# COVERS FR-11.17 | negative
@pytest.mark.parametrize("attrs", [{1: "a"}, {"a": 1, 2: "b"}, {"nested": {"ok": [{None: 1}]}}])
def test_encode_refuses_keys_that_are_not_strings(attrs: dict[Any, object]) -> None:
    """An attrs key that is not a str, at any depth, is refused rather than written as a line that is not JSON."""
    with pytest.raises(TraceError, match="key is not a string"):
        encode(replace(BASE, attrs=attrs))
