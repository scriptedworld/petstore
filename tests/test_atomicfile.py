"""Tests for atomicfile: whole replacement through real files and real threads."""

from __future__ import annotations

import io
import json
import os
import stat
import threading
from typing import TYPE_CHECKING

import pytest

from petstore import atomicfile
from petstore.trace import STATUS_OK, open_tracer

if TYPE_CHECKING:
    from pathlib import Path

    from petstore.trace import Span

WRITERS = 20
SIZE = 4096
GROUP_READABLE = 0o640
OWNER_ONLY = 0o600


def names(directory: Path) -> list[str]:
    """Return the names in directory, sorted."""
    return sorted(p.name for p in directory.iterdir())


def spanned() -> tuple[Span, io.BytesIO]:
    """Return a span and the buffer its tracer writes its line to."""
    out = io.BytesIO()
    tracer = open_tracer("", "s", "h", writer=out, getenv=lambda _name: None)
    return tracer.start("save"), out


def events(out: io.BytesIO) -> list[dict[str, object]]:
    """Return the events of the one span line written to out."""
    found: list[dict[str, object]] = json.loads(out.getvalue())["events"]
    return found


def open_root(directory: Path) -> int:
    """Open directory as a root for write_in."""
    return os.open(directory, os.O_RDONLY | os.O_DIRECTORY)


# COVERS FR-12.1 | positive
def test_write_replaces_the_file_with_its_mode(tmp_path: Path) -> None:
    """Verify a second write replaces the first, with the mode asked for and no temporary left."""
    path = tmp_path / "state.json"
    for data in (b"first", b"second"):
        atomicfile.write(path, data, GROUP_READABLE)
    assert path.read_bytes() == b"second"
    assert stat.S_IMODE(path.stat().st_mode) == GROUP_READABLE
    assert names(tmp_path) == ["state.json"]


# Go's Dir and Base, and Go's FileMode, which carries no setuid bit to the file.
#
# COVERS FR-12.1 | edge
def test_write_reads_a_path_and_a_mode_as_go_does(tmp_path: Path) -> None:
    """Verify a path ending in a slash names the last part inside itself, and setuid in perm is dropped."""
    (tmp_path / "sub").mkdir()
    atomicfile.write(f"{tmp_path}/sub/", b"x", 0o4000 | GROUP_READABLE)
    written = tmp_path / "sub" / "sub"
    assert written.read_bytes() == b"x"
    assert stat.S_IMODE(written.stat().st_mode) == GROUP_READABLE


# COVERS FR-12.2 | negative
def test_a_failed_write_leaves_nothing_behind(tmp_path: Path) -> None:
    """Verify a rename that fails leaves the target and removes the temporary, and a missing directory is not made."""
    taken = tmp_path / "taken"
    taken.mkdir()
    (taken / "x").write_bytes(b"")
    with pytest.raises(OSError, match="taken"):
        atomicfile.write(taken, b"x", OWNER_ONLY)
    assert names(tmp_path) == ["taken"]
    assert names(taken) == ["x"]
    with pytest.raises(FileNotFoundError):
        atomicfile.write(tmp_path / "missing" / "x", b"", OWNER_ONLY)
    assert names(tmp_path) == ["taken"]


# COVERS FR-12.3 | positive
def test_concurrent_writers_never_collide(tmp_path: Path) -> None:
    """Verify writers at once never share a temporary, and the file ends as one whole write."""
    path = tmp_path / "f"
    failures: list[BaseException] = []

    def one(i: int) -> None:
        try:
            atomicfile.write(path, str(i % 10).encode() * SIZE, OWNER_ONLY)
        except OSError as problem:
            failures.append(problem)

    threads = [threading.Thread(target=one, args=(i,)) for i in range(WRITERS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert failures == []
    got = path.read_bytes()
    assert len(got) == SIZE
    assert got.count(got[:1]) == SIZE
    assert names(tmp_path) == ["f"]


# COVERS FR-12.4 | positive
def test_write_in_writes_inside_its_root(tmp_path: Path) -> None:
    """Verify write_in writes a name in its root and one in a directory beneath it."""
    inside = tmp_path / "in"
    (inside / "sub").mkdir(parents=True)
    root = open_root(inside)
    try:
        atomicfile.write_in(root, "a", b"x", OWNER_ONLY)
        atomicfile.write_in(root, "sub/../sub/b", b"y", OWNER_ONLY)
    finally:
        os.close(root)
    assert (inside / "a").read_bytes() == b"x"
    assert (inside / "sub" / "b").read_bytes() == b"y"
    assert names(inside) == ["a", "sub"]


# COVERS FR-12.4 | negative
@pytest.mark.parametrize("name", ["../out", "sub/../../out", "/abs/out", "..", "link/out"])
def test_write_in_refuses_a_name_that_leaves_its_root(tmp_path: Path, name: str) -> None:
    """Verify a name that climbs out, or passes through a symlinked directory, writes nothing anywhere."""
    inside = tmp_path / "in"
    (inside / "sub").mkdir(parents=True)
    (tmp_path / "elsewhere").mkdir()
    (inside / "link").symlink_to(tmp_path / "elsewhere")
    root = open_root(inside)
    try:
        with pytest.raises(OSError, match=r"climbs out|'link'"):
            atomicfile.write_in(root, name, b"x", OWNER_ONLY)
    finally:
        os.close(root)
    assert names(tmp_path) == ["elsewhere", "in"]
    assert names(tmp_path / "elsewhere") == []
    assert names(inside) == ["link", "sub"]


# COVERS FR-12.5 | positive
def test_a_write_is_recorded_on_the_span(tmp_path: Path) -> None:
    """Verify a write adds atomicfile.written with its bytes, and each failure atomicfile.failed."""
    span, out = spanned()
    atomicfile.write(tmp_path / "f", b"abc", OWNER_ONLY, span=span)
    with pytest.raises(FileNotFoundError):
        atomicfile.write(tmp_path / "no" / "f", b"", OWNER_ONLY, span=span)
    root = open_root(tmp_path)
    try:
        with pytest.raises(atomicfile.RootEscapeError):
            atomicfile.write_in(root, "../f", b"", OWNER_ONLY, span=span)
    finally:
        os.close(root)
    span.end(STATUS_OK, "saved")
    got = [(e["name"], e["attrs"]) for e in events(out)]
    assert got == [
        ("atomicfile.written", {"bytes": 3}),
        ("atomicfile.failed", {}),
        ("atomicfile.failed", {}),
    ]
