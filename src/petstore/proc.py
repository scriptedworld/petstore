"""The one place a program using petstore starts another program.

Running a named program is what many tools are for, and bandit cannot tell
that from injection. Collecting every start in this module makes that one
judgement, registered once in ``SUPPRESSIONS/starting-another-program.md``,
not one per call site in every tool that needs it. A test suite starts its
programs through ``capture`` too, so it carries no pragma of its own.

What keeps a caller safe is upstream of here: pass commands built from
literals and paths the caller owns, never from untrusted input. A list is
passed, never a string, and no shell is involved, so a value carrying a space
or a semicolon is one argument, not two commands.
"""

from __future__ import annotations

import contextlib
import os
import select
import signal
import subprocess  # nosec B404
import sys
import threading
from typing import IO, TYPE_CHECKING, Any, Literal, NamedTuple, NoReturn, TypedDict, Unpack, overload

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

__all__ = [
    "DEVNULL",
    "PIPE",
    "Child",
    "Error",
    "Failed",
    "Result",
    "TimeoutExpired",
    "become",
    "capture",
    "spawn",
    "through",
    "wait",
]

# What a caller names, so using one does not mean importing subprocess
# somewhere else.
PIPE = subprocess.PIPE
DEVNULL = subprocess.DEVNULL
Child = subprocess.Popen
Failed = subprocess.CalledProcessError
Error = subprocess.SubprocessError
Result = subprocess.CompletedProcess
TimeoutExpired = subprocess.TimeoutExpired

_Stream = IO[str] | int | None

# How far a signal sent through a process descriptor reaches. The second is
# the kernel's PIDFD_SIGNAL_PROCESS_GROUP, which signal does not name.
_ALONE = 0
_GROUP = 1 << 2


class _Where(NamedTuple):
    """Where and for how long a program runs."""

    timeout: float | None = None
    cwd: str | Path | None = None
    env: Mapping[str, str] | None = None


_HERE = _Where()


def _run(
    cmd: Sequence[str],
    *,
    stdout: _Stream = None,
    stderr: _Stream = None,
    stdin: str | bytes | None = None,
    where: _Where = _HERE,
) -> subprocess.CompletedProcess[Any]:
    """Run cmd to completion, killing it when where's timeout passes first.

    The exit status is never checked here; a caller that wants a failure
    raised asks the result for it. Bytes for stdin run the program without
    text mode, so a NUL or an undecodable byte reaches it unchanged and its
    output comes back as bytes.
    """
    pipe = None if stdin is None else PIPE
    text = not isinstance(stdin, bytes)
    with _start(cmd, text=text, stdin=pipe, stdout=stdout, stderr=stderr, cwd=where.cwd, env=where.env) as child:
        try:
            out, err = child.communicate(stdin, timeout=where.timeout)
        except BaseException:
            # Leaving the with block waits for the child, so whatever ended
            # the wait, an interrupt included, has to end the child first.
            child.kill()
            raise
    return Result(child.args, child.returncode, out, err)


class _StartArgs(TypedDict, total=False):
    """The keywords saying how a program starts, as spawn takes them."""

    stdin: _Stream | IO[bytes]
    stdout: _Stream | IO[bytes]
    stderr: _Stream | IO[bytes]
    cwd: str | Path | None
    env: Mapping[str, str] | None
    process_group: int | None
    start_new_session: bool


def _start(cmd: Sequence[str], *, text: bool, **start: Unpack[_StartArgs]) -> Child[Any]:
    """Start cmd as a list, never through a shell. Every child comes from here."""
    return subprocess.Popen(  # noqa: S603
        list(cmd),  # nosec B603
        text=text,
        **start,
    )


def _set_deadline(child: Child[Any], timeout: float, reach: int) -> None:
    """Have a thread kill child, as far as reach says, if it still runs after timeout.

    The child is held by a descriptor, not by its number: the caller may wait
    for it at any moment, after which the number can be another process's.
    """
    try:
        held = os.pidfd_open(child.pid)
        try:
            # Signal 0 does nothing, and fails here if the kernel lacks reach.
            signal.pidfd_send_signal(held, 0, None, reach)
        except OSError:
            os.close(held)
            raise
    except OSError:
        child.kill()
        child.wait()
        raise
    threading.Thread(target=_end_at_deadline, args=(held, timeout, reach), daemon=True).start()


def _end_at_deadline(held: int, timeout: float, reach: int) -> None:
    """Kill the process held, unless it ends before timeout has passed."""
    try:
        ended = select.poll()
        ended.register(held, select.POLLIN)
        if not ended.poll(timeout * 1000):
            # It can still end between the look and the kill.
            with contextlib.suppress(ProcessLookupError):
                signal.pidfd_send_signal(held, signal.SIGKILL, None, reach)
    finally:
        os.close(held)


@overload
def spawn(cmd: Sequence[str], *, text: Literal[False], timeout: float | None = None, **start: Unpack[_StartArgs]) -> Child[bytes]: ...


@overload
def spawn(cmd: Sequence[str], *, text: Literal[True] = True, timeout: float | None = None, **start: Unpack[_StartArgs]) -> Child[str]: ...


def spawn(cmd: Sequence[str], *, text: bool = True, timeout: float | None = None, **start: Unpack[_StartArgs]) -> Child[str] | Child[bytes]:
    """Start cmd and return the running child at once, without waiting for it.

    The child is the caller's: to write to while it runs, to wait for, to
    signal, or to leave running. Only a timeout ends it from here.

    Args:
        cmd: The program and its arguments.
        text: Whether the piped streams carry text or, when false, bytes.
        timeout: The seconds after which a child still running is killed,
            with its whole group when it was given a group or session of its
            own, whether or not anyone is waiting for it. Its exit status
            then says SIGKILL; nothing is raised. The deadline is kept by
            this process and ends with it.
        **start: Any of ``stdin``, ``stdout`` and ``stderr``, each ``PIPE``,
            ``DEVNULL`` or an open file, and this process's own when left
            out; ``cwd`` and ``env``, as ``capture`` takes them;
            ``process_group``, 0 for a group of the child's own; and
            ``start_new_session``, true for a session of its own.

    Returns:
        The running child. A child leading its own group or session has its
        ``pid`` as the group's id, so ``os.killpg(child.pid, signal.SIGKILL)``
        ends it and everything it started in that group.

    Raises:
        OSError: When the program cannot be started, as the system said it,
            or when the kernel cannot keep the timeout: reaching a group
            needs Linux 6.9. No child is left running.

    """
    child = _start(cmd, text=text, **start)
    if timeout is not None:
        leads_group = start.get("process_group") == 0 or start.get("start_new_session", False)
        _set_deadline(child, timeout, _GROUP if leads_group else _ALONE)
    return child


class _WhereArgs(TypedDict, total=False):
    """The keywords naming where and for how long, as capture takes them."""

    timeout: float | None
    cwd: str | Path | None
    env: Mapping[str, str] | None


@overload
def capture(
    cmd: Sequence[str],
    *,
    stdin: bytes,
    check: bool = False,
    **where: Unpack[_WhereArgs],
) -> subprocess.CompletedProcess[bytes]: ...


@overload
def capture(
    cmd: Sequence[str],
    *,
    stdin: str | None = None,
    check: bool = False,
    **where: Unpack[_WhereArgs],
) -> subprocess.CompletedProcess[str]: ...


def capture(
    cmd: Sequence[str],
    *,
    stdin: str | bytes | None = None,
    check: bool = False,
    **where: Unpack[_WhereArgs],
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
    """Run to completion with stdout and stderr captured, as text unless stdin is bytes.

    Args:
        cmd: The program and its arguments.
        stdin: Written to the program's standard input, which is then closed.
            Bytes run it without text mode and return its output as bytes.
        check: Raise ``Failed`` on a non-zero exit.
        **where: Any of ``timeout``, the seconds to wait before giving up;
            ``cwd``, the directory the program runs in; and ``env``, the
            program's whole environment, in place of this process's.

    Returns:
        The finished program, with its exit status and output.

    Raises:
        Failed: When check is true and the program exits non-zero.
        TimeoutExpired: When timeout passes first.

    """
    finished = _run(cmd, stdout=PIPE, stderr=PIPE, stdin=stdin, where=_Where(**where))
    if check:
        finished.check_returncode()
    return finished


def through(cmd: Sequence[str], stdout: IO[str], stderr: IO[str], *, timeout: float | None = None) -> int:
    """Run with the child writing to these streams, and return its exit status.

    A stream with no file descriptor, such as a ``StringIO``, cannot be handed
    to a child, so the output is captured and written to it instead; it
    reaches the stream it was given either way.
    """
    if _has_descriptor(stdout) and _has_descriptor(stderr):
        return _run(cmd, stdout=stdout, stderr=stderr, where=_Where(timeout)).returncode
    finished = capture(cmd, timeout=timeout)
    stdout.write(finished.stdout)
    stderr.write(finished.stderr)
    return finished.returncode


def wait(cmd: Sequence[str], *, stdin: str | bytes | None = None) -> int:
    """Run with this process's own streams, and return its exit status.

    stdout is flushed first: ``print()`` is block-buffered when piped, while
    the child writes straight to the descriptor, so without the flush its
    output arrives before the heading that introduces it. Given stdin, the
    child reads that instead of this process's standard input.
    """
    sys.stdout.flush()
    return _run(cmd, stdin=stdin).returncode


def become(cmd: Sequence[str]) -> NoReturn:
    """Replace this process with cmd, found on PATH. It does not return."""
    sys.stdout.flush()
    os.execvp(  # noqa: S606
        cmd[0],
        list(cmd),  # nosec B606
    )


def _has_descriptor(stream: IO[str]) -> bool:
    """Whether a child process can write to stream directly."""
    try:
        stream.fileno()
    except AttributeError, OSError, ValueError:
        return False
    return True
