"""Tests for starting other programs, run against real child processes."""

from __future__ import annotations

import io
import os
import signal
import sys
import time
from pathlib import Path
from typing import assert_type

import pytest

import petstore.proc
from petstore.proc import DEVNULL, PIPE, Child, Error, Failed, Result, TimeoutExpired, _set_deadline, capture, spawn, through

PYTHON = sys.executable
EXITED = 3
# Seconds a killed 60-second program is given to be gone.
LONG_BEFORE_IT_ENDS = 30
# Seconds a child is given, long enough for it to start one of its own.
DEADLINE = 2.0
SLEEP = "import time; time.sleep(60)"


def _python(code: str) -> list[str]:
    """Return a command running code in this interpreter."""
    return [PYTHON, "-c", code]


# COVERS FR-6.1 | positive
def test_capture_returns_the_exit_status_and_both_streams_as_text() -> None:
    """Verify capture collects stdout, stderr and the status of a finished program."""
    finished = capture(_python(f"import sys; print('out'); print('err', file=sys.stderr); sys.exit({EXITED})"))

    assert finished.returncode == EXITED
    assert finished.stdout == "out\n"
    assert finished.stderr == "err\n"


# COVERS FR-6.2 | negative
def test_capture_with_check_raises_on_a_non_zero_exit() -> None:
    """Verify check=True turns a failing exit into Failed carrying the status."""
    with pytest.raises(Failed) as failure:
        capture(_python(f"import sys; sys.exit({EXITED})"), check=True)

    assert failure.value.returncode == EXITED
    assert capture(_python("pass"), check=True).returncode == 0


# COVERS FR-6.2 | edge
def test_capture_raises_when_the_timeout_passes_first() -> None:
    """Verify a program outliving its timeout raises TimeoutExpired."""
    with pytest.raises(TimeoutExpired):
        capture(_python("import time; time.sleep(5)"), timeout=0.2)


# COVERS FR-6.2 | edge
def test_capture_kills_the_program_whose_timeout_passed() -> None:
    """Verify giving up ends the program, so the caller is not held until it finishes."""
    start = time.monotonic()
    with pytest.raises(TimeoutExpired):
        capture(_python("import time; time.sleep(60)"), timeout=0.2)

    assert time.monotonic() - start < LONG_BEFORE_IT_ENDS


# COVERS FR-6.3 | positive
def test_through_hands_streams_with_a_descriptor_to_the_child(tmp_path: Path) -> None:
    """Verify the child writes straight into real files and its status comes back."""
    out_path, err_path = tmp_path / "out", tmp_path / "err"
    with out_path.open("w") as out, err_path.open("w") as err:
        status = through(_python(f"import sys; print('o'); print('e', file=sys.stderr); sys.exit({EXITED})"), out, err)

    assert status == EXITED
    assert out_path.read_text() == "o\n"
    assert err_path.read_text() == "e\n"


# COVERS FR-6.3 | edge
def test_through_writes_captured_output_to_streams_without_a_descriptor() -> None:
    """Verify output still reaches a StringIO, which a child cannot write to."""
    out, err = io.StringIO(), io.StringIO()

    status = through(_python("import sys; print('o'); print('e', file=sys.stderr)"), out, err)

    assert status == 0
    assert out.getvalue() == "o\n"
    assert err.getvalue() == "e\n"


# COVERS FR-6.4 | positive
def test_wait_flushes_stdout_before_the_child_writes() -> None:
    """Verify a buffered heading reaches the pipe before the child's own output."""
    parent = (
        "import sys; from petstore.proc import wait; "
        "sys.stdout.write('heading\\n'); "
        f"status = wait([{PYTHON!r}, '-c', 'print(\"child\"); raise SystemExit(5)']); "
        "print(status)"
    )

    assert capture(_python(parent), check=True).stdout == "heading\nchild\n5\n"


# COVERS FR-6.5 | positive
def test_become_flushes_then_replaces_the_process_with_a_program_on_path() -> None:
    """Verify become flushes, then runs a program from PATH in this process's place."""
    executable = Path(PYTHON)
    parent = (
        "import sys; from petstore.proc import become; "
        "sys.stdout.write('before\\n'); "
        f"become([{executable.name!r}, '-c', 'print(\"after\")']); "
        "print('returned')"
    )

    finished = capture(_python(parent), env={"PATH": str(executable.parent)}, check=True)

    assert finished.stdout == "before\nafter\n"


# COVERS FR-6.6 | property
@pytest.mark.parametrize(
    "argument",
    ["two words", "; echo injected", "$(echo expanded)", "`echo ticked`", "a | b > c", "'\"", "*", ""],
)
def test_an_argument_reaches_the_child_as_one_argument(argument: str) -> None:
    """Verify no shell splits, expands or interprets an argument."""
    finished = capture([*_python("import sys; print(repr(sys.argv[1:]))"), argument], check=True)

    assert finished.stdout == f"{[argument]!r}\n"


# COVERS FR-6.7 | positive
def test_a_caller_names_every_outcome_from_petstore_proc() -> None:
    """Verify results and failures are named here, so a caller needs no subprocess import."""
    assert isinstance(capture(_python("pass")), Result)
    assert issubclass(Failed, Error)
    assert issubclass(TimeoutExpired, Error)
    with pytest.raises(Error):
        capture(_python(f"raise SystemExit({EXITED})"), check=True)
    with spawn(_python("pass"), stdin=DEVNULL, stdout=PIPE) as child:
        assert isinstance(child, Child)
    assert set(petstore.proc.__all__) >= {"DEVNULL", "PIPE", "Child", "Error", "Failed", "Result", "TimeoutExpired"}


# COVERS FR-6.8 | positive
def test_capture_runs_in_the_given_directory_with_only_the_given_environment(tmp_path: Path) -> None:
    """Verify cwd and env reach the child, and env replaces this process's environment."""
    code = "import os; print(os.getcwd()); print(os.environ.get('PROBE')); print('HOME' in os.environ)"

    finished = capture(_python(code), cwd=tmp_path, env={"PROBE": "set"}, check=True)

    assert finished.stdout.splitlines() == [str(tmp_path.resolve()), "set", "False"]


# COVERS FR-6.9 | positive
def test_capture_writes_a_string_to_standard_input_and_returns_text() -> None:
    """Verify a string reaches the child's stdin, which is closed after it, and output stays text."""
    finished = capture(_python("import sys; print(repr(sys.stdin.read()))"), stdin="one\ntwo\n", check=True)

    assert_type(finished, Result[str])
    assert finished.stdout == "'one\\ntwo\\n'\n"


# COVERS FR-6.9 | edge
def test_an_empty_string_gives_the_child_an_empty_closed_stdin() -> None:
    """Verify stdin='' is an input of nothing, so a child reading to the end gets no line."""
    finished = capture(_python("import sys; print(repr(sys.stdin.read()))"), stdin="", check=True)

    assert finished.stdout == "''\n"


# COVERS FR-6.9 | positive
def test_wait_writes_a_string_to_the_child_in_place_of_this_process_stdin() -> None:
    """Verify wait feeds the child the given string, not the parent's own standard input."""
    parent = (
        "from petstore.proc import wait; "
        f"status = wait([{PYTHON!r}, '-c', 'import sys; print(sys.stdin.read().upper())'], stdin='fed'); "
        "print(status)"
    )

    assert capture(_python(parent), stdin="parent's own", check=True).stdout == "FED\n0\n"


# COVERS FR-6.10 | positive
def test_bytes_reach_the_child_unchanged_and_output_returns_as_bytes() -> None:
    """Verify a NUL and a byte no codec decodes pass through, and both streams come back as bytes."""
    reverse = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read()[::-1]); sys.stderr.buffer.write(b'\\xfe')"

    finished = capture(_python(reverse), stdin=b"run.sh\0\xff", check=True)

    assert_type(finished, Result[bytes])
    assert finished.stdout == b"\xff\0hs.nur"
    assert finished.stderr == b"\xfe"


# COVERS FR-6.11 | positive
def test_spawn_returns_a_running_child_whose_piped_input_stays_open() -> None:
    """Verify a caller can write, read the reply and write again before the child ends."""
    echo = "import sys\nfor line in sys.stdin: print(line.upper(), end='', flush=True)"

    with spawn(_python(echo), stdin=PIPE, stdout=PIPE) as child:
        assert_type(child, Child[str])
        assert child.stdin is not None
        assert child.stdout is not None
        for said in ("one\n", "two\n"):
            child.stdin.write(said)
            child.stdin.flush()
            assert child.stdout.readline() == said.upper()
        assert child.poll() is None
        child.stdin.close()
        assert child.wait() == 0


# COVERS FR-6.11 | positive
def test_spawn_starts_the_program_where_and_with_the_streams_it_was_given(tmp_path: Path) -> None:
    """Verify the pid, cwd, env, a null stdin and an open file all reach the child."""
    code = "import os, sys; print(os.getpid(), os.getcwd(), os.environ.get('PROBE'), 'HOME' in os.environ, repr(sys.stdin.read()))"
    written = tmp_path / "out"

    with written.open("w") as out, spawn(_python(code), stdin=DEVNULL, stdout=out, cwd=tmp_path, env={"PROBE": "set"}) as child:
        assert child.wait() == 0

    assert written.read_text() == f"{child.pid} {tmp_path.resolve()} set False ''\n"


# COVERS FR-6.11 | edge
def test_spawn_carries_bytes_when_text_is_false() -> None:
    """Verify a NUL and an undecodable byte pass through the child's pipes unchanged."""
    reverse = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read()[::-1])"

    with spawn(_python(reverse), text=False, stdin=PIPE, stdout=PIPE) as child:
        assert_type(child, Child[bytes])
        out, _ = child.communicate(b"a\0\xff")

    assert out == b"\xff\0a"


# COVERS FR-6.11 | negative
def test_spawn_raises_what_the_system_said_when_nothing_starts(tmp_path: Path) -> None:
    """Verify a missing program and one that may not run are each the OSError they are."""
    not_executable = tmp_path / "plain"
    not_executable.write_text("")

    with pytest.raises(FileNotFoundError):
        spawn(["no-such-program-petstore"])
    with pytest.raises(PermissionError):
        spawn([str(not_executable)])


# COVERS FR-6.12 | positive
def test_spawn_gives_the_child_its_own_group_or_session() -> None:
    """Verify the child's pid is its group's id, and its session's only when asked for one."""
    code = "import os; print(os.getpgid(0), os.getsid(0))"

    with spawn(_python(code), stdout=PIPE, process_group=0) as grouped:
        group, _ = grouped.communicate()
    with spawn(_python(code), stdout=PIPE, start_new_session=True) as apart:
        session, _ = apart.communicate()

    assert group == f"{grouped.pid} {os.getsid(0)}\n"
    assert session == f"{apart.pid} {apart.pid}\n"


# COVERS FR-6.12 | positive
@pytest.mark.parametrize("own", ["group", "session"])
def test_a_caller_past_its_deadline_kills_the_child_and_what_it_started(own: str) -> None:
    """Verify a timed wait gives up, and the group kill reaches a grandchild too.

    The grandchild holds the same pipe, so reading it to the end returns only
    once both are gone.
    """
    parent = f"from petstore.proc import spawn; print(spawn([{PYTHON!r}, '-c', {SLEEP!r}]).pid, flush=True); {SLEEP}"
    start = time.monotonic()

    child = spawn(_python(parent), stdout=PIPE, process_group=0) if own == "group" else spawn(_python(parent), stdout=PIPE, start_new_session=True)
    with child:
        assert child.stdout is not None
        grandchild = int(child.stdout.readline())
        assert os.getpgid(grandchild) == child.pid
        with pytest.raises(TimeoutExpired):
            child.wait(timeout=0.2)
        os.killpg(child.pid, signal.SIGKILL)
        assert child.stdout.read() == ""
        assert child.wait() == -signal.SIGKILL

    assert time.monotonic() - start < LONG_BEFORE_IT_ENDS


# COVERS FR-6.13 | positive
@pytest.mark.parametrize("own", ["group", "session"])
def test_the_deadline_kills_the_child_and_its_group_with_nobody_waiting(own: str) -> None:
    """Verify reading the shared pipe ends, which takes the grandchild's death as well as the child's."""
    code = f"from petstore.proc import spawn; spawn([{PYTHON!r}, '-c', {SLEEP!r}]); print('started', flush=True); {SLEEP}"
    start = time.monotonic()

    group = 0 if own == "group" else None
    with spawn(_python(code), timeout=DEADLINE, stdout=PIPE, process_group=group, start_new_session=own == "session") as child:
        assert child.stdout is not None
        assert child.stdout.read() == "started\n"
        assert child.wait() == -signal.SIGKILL

    assert DEADLINE <= time.monotonic() - start < LONG_BEFORE_IT_ENDS


# COVERS FR-6.13 | edge
def test_the_deadline_kills_a_child_in_the_callers_group_alone() -> None:
    """Verify the kill does not reach the caller, whose group the child shares."""
    parent = f"from petstore.proc import spawn; print(spawn([{PYTHON!r}, '-c', {SLEEP!r}], timeout=0.2).wait())"

    with spawn(_python(parent), stdout=PIPE, process_group=0) as caller:
        out, _ = caller.communicate(timeout=LONG_BEFORE_IT_ENDS)

    assert (out, caller.returncode) == (f"{-signal.SIGKILL}\n", 0)


# COVERS FR-6.13 | negative
def test_a_child_that_ends_before_the_deadline_leaves_its_group_alone() -> None:
    """Verify a grandchild outliving its parent is still there after the deadline has passed."""
    code = f"from petstore.proc import spawn; print(spawn([{PYTHON!r}, '-c', {SLEEP!r}]).pid, flush=True)"

    with spawn(_python(code), timeout=DEADLINE, stdout=PIPE, process_group=0) as child:
        assert child.stdout is not None
        grandchild = int(child.stdout.readline())
        try:
            assert child.wait() == 0
            time.sleep(DEADLINE + 0.5)
            assert os.getpgid(grandchild) == child.pid
        finally:
            os.kill(grandchild, signal.SIGKILL)


# COVERS FR-6.13 | negative
def test_a_deadline_the_kernel_refuses_leaves_no_child_running() -> None:
    """Verify a reach this kernel does not know, as an older one does not know a group, ends the child."""
    with spawn(_python(SLEEP)) as child:
        with pytest.raises(OSError, match="Invalid argument"):
            _set_deadline(child, DEADLINE, 1 << 30)
        assert child.returncode == -signal.SIGKILL
