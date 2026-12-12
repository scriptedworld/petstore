"""A program's entry point: its streams and environment, its commands, its exit status, and one root span for the command it runs.

    def main() -> None:
        sys.exit(cli.run("alb", commands={"send": send}, usage=USAGE, external="alb"))

Program.main is the whole program with every input a parameter, so a test
calls it with an Env of its own:

    code = cli.Program("alb", None, **options).main(env, ["send", "x"])

run builds the Env from this process, cancels the command's Cancel on SIGINT
or SIGTERM, and returns the status for the caller to pass to sys.exit. It
returns rather than exiting so that the flush runs first and the caller stays
the one place a program exits.

The arguments are routed in this order: given usage, help, -h, --help, or no
arguments where there is no fn, print the usage and exit 0; a name commands
holds runs that command with the rest; given external, a name for which
prefix-NAME is on the Env's PATH runs that program with the rest, on the
Env's streams, and its status is the program's; otherwise fn runs with every
argument. With no fn, a name nothing matched is a usage error.

A command is called as fn(ctx, env, args) and returns the exit status. ctx
carries the root span, for the command's own events, and the Cancel that a
signal cancels under run, petstore.clock's Cancel, which a command checks or
waits on as Go's code waits on its context.

Every run is one span, named for the program, and for the command where one
matched, from a tracer opened from the Env: spans go to spans_path, else to
spans.jsonl in the program's XDG state directory, and over OTLP when the OTLP
endpoint variables are set. A valid TRACEPARENT makes the span its child. The
span ends with status ok for exit 0, cancelled where the Cancel was cancelled
before the command returned, and error otherwise, with the reason "exit N"
and the attr exit. Then each shutdown hook runs and the tracer is closed, all
within flush_timeout seconds. A program prefix-NAME is given TRACEPARENT
naming the span.

The output module's flush, which owns logging, is a shutdown hook: it is
passed in shutdown, so its lines are written before the tracer closes.
"""

from __future__ import annotations

import codecs
import contextlib
import functools
import io
import os
import re
import signal
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, TYPE_CHECKING, TextIO, TypedDict, Unpack

from petstore.clock import Cancel
from petstore.proc import DEVNULL, PIPE, Child, spawn
from petstore.trace import STATUS_CANCELLED, STATUS_ERROR, STATUS_OK, open_tracer, parse_traceparent
from petstore.xdg import XdgError, state_home

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence
    from types import FrameType

    from petstore.trace import Span, Tracer

__all__ = [
    "DEFAULT_FLUSH",
    "EXIT_FAIL",
    "EXIT_OK",
    "EXIT_USAGE",
    "SPANS_FILE",
    "TRACEPARENT_ENV",
    "Context",
    "Env",
    "Func",
    "Options",
    "Program",
    "Shutdown",
    "ShutdownError",
    "os_env",
    "run",
]

# A command that did what it was asked.
EXIT_OK = 0
# A command asked properly that could not do it.
EXIT_FAIL = 1
# A command line the program refuses.
EXIT_USAGE = 2

# The spans file's name in the program's XDG state directory.
SPANS_FILE = "spans.jsonl"

# The W3C variable carrying a parent span between programs.
TRACEPARENT_ENV = "TRACEPARENT"

# Seconds bounding the shutdown hooks and the tracer's close together.
DEFAULT_FLUSH = 5.0

# The status of a program a signal ended is this plus the signal's number, as a shell reports one.
_SIGNAL_BASE = 128
_HELP = frozenset({"help", "-h", "--help"})
# A lower-case letter followed by lower-case letters, digits and hyphens: never a path or a flag.
_PLAIN = re.compile(r"[a-z][a-z0-9-]*")
_CHUNK = 65536
# Seconds the copies of an external program's streams are given once it has ended: Go's proc WaitDelay.
_WAIT_DELAY = 2.0
_SIGNALS = (signal.SIGINT, signal.SIGTERM)


class _Discard(io.StringIO):
    """Output nobody reads: written and dropped."""

    def write(self, s: str, /) -> int:
        """Drop s."""
        return len(s)


class _Nowhere:
    """Span lines nobody reads, for a tracer whose file could not be opened."""

    def write(self, data: bytes, /) -> int:
        """Drop data."""
        return len(data)


def _unset(_name: str) -> str | None:
    """Read an empty environment."""
    return None


@dataclass(frozen=True)
class Env:
    """Everything a program reads from its process. A stream left out is empty input or discarded output; getenv left out is an empty environment."""

    stdin: TextIO = field(default_factory=io.StringIO)
    stdout: TextIO = field(default_factory=_Discard)
    stderr: TextIO = field(default_factory=_Discard)
    getenv: Callable[[str], str | None] = _unset


def os_env() -> Env:
    """Return this process's own streams and environment."""
    return Env(sys.stdin, sys.stdout, sys.stderr, os.environ.get)


@dataclass(frozen=True)
class Context:
    """What a command is given beside its Env: the root span, and the Cancel that ends it."""

    span: Span
    cancel: Cancel


type Func = Callable[[Context, Env, list[str]], int]
"""A program, or one of its commands: it returns the exit status."""

type Shutdown = Callable[[float], None]
"""A hook run after the span ends, given the seconds left of the flush; it reports a failure by raising ShutdownError or OSError."""


class ShutdownError(Exception):
    """A shutdown hook could not do its work; written on stderr, and the exit status is left alone."""


class Options(TypedDict, total=False):
    """What Program and run take by keyword, each optional.

    commands are the program's own commands by name. usage is the help text,
    printed on stdout for help, -h and --help, and for no arguments where the
    program has no fn. external runs prefix-NAME from PATH for a name no
    command matched, as git runs git-NAME. spans_path takes the span lines in
    place of spans.jsonl in the state directory. host names the host the
    spans record, this machine's name up to its first dot by default.
    flush_timeout bounds the shutdown hooks and the tracer's close together,
    in seconds. shutdown hooks run in the order given.
    """

    commands: Mapping[str, Func]
    usage: str
    external: str
    spans_path: str | os.PathLike[str]
    host: str
    flush_timeout: float
    shutdown: Sequence[Shutdown]


class Program:
    """A named program: fn, which may be None, for the arguments nothing else routes, and its options."""

    def __init__(self, name: str, fn: Func | None = None, **options: Unpack[Options]) -> None:
        """Name the program, running fn for arguments no option routes."""
        self._name = name
        self._fn = fn
        self._commands = dict(options.get("commands") or {})
        self._usage = options.get("usage")
        self._external = options.get("external", "")
        self._spans_path = options.get("spans_path")
        self._host = options.get("host", "")
        self._flush = options.get("flush_timeout", DEFAULT_FLUSH)
        self._shutdown = tuple(options.get("shutdown", ()))

    def run(self) -> int:
        """Run main on this process's streams, environment and arguments, with a Cancel that SIGINT or SIGTERM cancels.

        The signal handlers are this program's until main returns, the spans
        flushed, and the ones before are then put back. It returns the exit
        status, for the caller to pass to sys.exit.

        Raises:
            ValueError: When called from any thread but the main one, which
                alone may set a signal handler.

        """
        cancel = Cancel()
        with _cancelled_by_signals(cancel):
            return self.main(os_env(), sys.argv[1:], cancel=cancel)

    def main(self, env: Env, args: Sequence[str], *, cancel: Cancel | None = None) -> int:
        """Run the program with args, the words after its name, and return its exit status.

        cancel is what the command is ended with; one nobody cancels by default.
        """
        if cancel is None:
            cancel = Cancel()
        span_name, fn, rest = self._route(env, list(args))
        tracer = self._open(env)
        trace_id, parent, refused = _parent(env)
        span = tracer.start(span_name, trace_id=trace_id, parent=parent)
        if refused:
            span.event("cli.traceparent_refused")
        code = fn(Context(span, cancel), env, rest)
        span.end(_status(cancel, code), f"exit {code}", {"exit": code})
        self._finish(tracer, env)
        return code

    def _route(self, env: Env, args: list[str]) -> tuple[str, Func, list[str]]:
        """Return the span's name, the function to run and its arguments."""
        name = self._name
        if self._usage is not None and _wants_help(args, self._fn):
            return f"{name} help", self._help, []
        if args:
            if args[0] in self._commands:
                return f"{name} {args[0]}", self._commands[args[0]], args[1:]
            program = self._find(args[0], env)
            if program is not None:
                return f"{name} {args[0]}", functools.partial(_run_external, program), args[1:]
        if self._fn is not None:
            return name, self._fn, args
        return name, self._refuse, args

    def _help(self, _ctx: Context, env: Env, _args: list[str]) -> int:
        """Print the usage."""
        env.stdout.write(self._usage or "")
        return EXIT_OK

    def _refuse(self, _ctx: Context, env: Env, args: list[str]) -> int:
        """Refuse a name nothing matched, for a program with no fn."""
        if args:
            env.stderr.write(f"{self._name}: no command {args[0]}\n")
        else:
            env.stderr.write(f"{self._name}: a command is needed\n")
        return EXIT_USAGE

    def _find(self, name: str, env: Env) -> str | None:
        """Return the executable file prefix-name on the Env's PATH, or None where external is not given, name is not plain, or nothing is found."""
        if not self._external or not _PLAIN.fullmatch(name):
            return None
        want = f"{self._external}-{name}"
        for directory in (env.getenv("PATH") or "").split(os.pathsep):
            if not directory:
                continue
            # Absolute, so the file run is the file checked, even from a relative PATH entry.
            candidate = (Path(directory) / want).absolute()
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
        return None

    def _open(self, env: Env) -> Tracer:
        """Open the tracer to spans_path, else to SPANS_FILE in the state directory; one not opened is reported and spans go only to OTLP."""
        host = self._host or socket.gethostname().partition(".")[0]
        try:
            path = self._spans_path or state_home(env.getenv, self._name) / SPANS_FILE
            return self._open_tracer(path, host, env)
        except (XdgError, OSError) as problem:
            env.stderr.write(f"{self._name}: spans not written: {problem}\n")
        return self._open_tracer("", host, env, writer=_Nowhere())

    def _open_tracer(self, path: str | os.PathLike[str], host: str, env: Env, writer: _Nowhere | None = None) -> Tracer:
        """Open a tracer exporting as the Env says; where export is set and petstore[trace] is not installed, report it and write lines alone."""
        try:
            return open_tracer(path, self._name, host, getenv=env.getenv, writer=writer)
        except ImportError as problem:
            env.stderr.write(f"{self._name}: spans not exported: {problem}\n")
        return open_tracer(path, self._name, host, getenv=_unset, writer=writer)

    def _finish(self, tracer: Tracer, env: Env) -> None:
        """Run the shutdown hooks in order, then close the tracer, all within the flush timeout."""
        deadline = time.monotonic() + self._flush
        try:
            for hook in self._shutdown:
                try:
                    hook(_left(deadline))
                except (ShutdownError, OSError) as problem:
                    env.stderr.write(f"{self._name}: shutdown: {problem}\n")
        finally:
            tracer.close(_left(deadline))


def run(name: str, fn: Func | None = None, **options: Unpack[Options]) -> int:
    """Return Program(name, fn, **options).run()."""
    return Program(name, fn, **options).run()


def _wants_help(args: list[str], fn: Func | None) -> bool:
    """Say whether args ask for the usage."""
    if not args:
        return fn is None
    return args[0] in _HELP


def _parent(env: Env) -> tuple[str | None, str | None, bool]:
    """Return the trace id and parent span id TRACEPARENT names, and whether one was set that is not valid."""
    given = env.getenv(TRACEPARENT_ENV) or ""
    ids = parse_traceparent(given)
    if ids is None:
        return None, None, given != ""
    return ids[0], ids[1], False


def _status(cancel: Cancel, code: int) -> str:
    """Return the span status for an exit status, cancelled where cancel was cancelled before the command returned."""
    if cancel.cancelled:
        return STATUS_CANCELLED
    return STATUS_OK if code == EXIT_OK else STATUS_ERROR


def _left(deadline: float) -> float:
    """Return the seconds until deadline, never less than none."""
    return max(0.0, deadline - time.monotonic())


@contextlib.contextmanager
def _cancelled_by_signals(cancel: Cancel) -> Iterator[None]:
    """Cancel cancel on SIGINT or SIGTERM for the with block, then put the handlers back.

    The pipe is the interpreter's wakeup fd: the C-level handler writes a byte
    to it in whichever thread the kernel hands the signal to, and a thread
    reading the pipe does the cancelling. A Python handler alone runs only on
    the main thread between two of its steps, so a signal another thread took
    while the main thread waits on a lock would never run it; and it may run
    while the main thread holds the very lock cancelling takes. The Python
    handler is still installed, since the wakeup fd is written only for a
    signal that has one, and does nothing more.
    """
    if threading.current_thread() is not threading.main_thread():
        message = "cli: run sets signal handlers, which only the main thread may"
        raise ValueError(message)
    before = [(number, signal.getsignal(number)) for number in _SIGNALS]
    wake_read, wake_write = os.pipe()
    os.set_blocking(wake_write, False)
    watcher = threading.Thread(target=_cancel_on_wake, args=(wake_read, cancel), daemon=True)
    watcher.start()

    def wake(_signum: int, _frame: FrameType | None) -> None:
        """Do nothing: the wakeup fd has already carried the signal to the watcher."""

    # A full pipe already holds a wake the watcher has not read, so no warning.
    wakeup_before = signal.set_wakeup_fd(wake_write, warn_on_full_buffer=False)
    try:
        for number in _SIGNALS:
            signal.signal(number, wake)
        yield
    finally:
        for number, handler in before:
            # None is a handler C code set, which Python cannot put back; the default is the nearest.
            signal.signal(number, signal.SIG_DFL if handler is None else handler)
        signal.set_wakeup_fd(wakeup_before)
        os.close(wake_write)
        watcher.join()
        os.close(wake_read)


def _cancel_on_wake(wake_read: int, cancel: Cancel) -> None:
    """Cancel cancel on every byte read from wake_read, until the pipe is closed."""
    while os.read(wake_read, 64):
        cancel.cancel()


def _run_external(program: str, ctx: Context, env: Env, args: list[str]) -> int:
    """Run program on env's streams with this process's environment and TRACEPARENT naming the root span.

    Returns the program's own status, 128 plus the signal that ended it, or
    EXIT_FAIL with the error on stderr when it could not be started. The
    child is killed when ctx's Cancel is cancelled.
    """
    span, label = ctx.span, Path(program).name
    why = "cancelled before it started" if ctx.cancel.cancelled else ""
    child = None
    if not why:
        try:
            child = spawn(
                [program, *args],
                text=False,
                stdin=_child_stream(env.stdin),
                stdout=_child_stream(env.stdout),
                stderr=_child_stream(env.stderr),
                env=_child_environment(span),
            )
        except OSError as problem:
            why = str(problem)
    if child is None:
        span.event("cli.external_failed")
        env.stderr.write(f"{label}: {why}\n")
        return EXIT_FAIL
    span.event("cli.external_started")
    return _wait(child, ctx.cancel, env)


def _child_stream(stream: TextIO) -> TextIO | int:
    """Return what a child is given for stream: its own descriptor, the null device for discarded output, else a pipe this process copies through."""
    if isinstance(stream, _Discard):
        return DEVNULL
    try:
        stream.fileno()
    except AttributeError, OSError, ValueError:  # io.UnsupportedOperation is both of the last two
        return PIPE
    if stream.writable():
        # What this process wrote before the child starts comes before what the child writes.
        stream.flush()
    return stream


def _child_environment(span: Span) -> dict[str, str]:
    """Return this process's environment with TRACEPARENT naming span."""
    environment = {key: value for key, value in os.environ.items() if key != TRACEPARENT_ENV}
    environment[TRACEPARENT_ENV] = span.traceparent
    return environment


def _wait(child: Child[bytes], cancel: Cancel, env: Env) -> int:
    """Copy the piped streams, kill child if cancel is cancelled, and return its status once it has ended.

    The copies are given two seconds after the child ends, as Go's
    proc gives them, since a program it started may still hold a pipe, or
    the Env's stdin may never end. A copy still going then is abandoned and
    writes nothing more.
    """
    abandoned = threading.Event()
    copies = []
    if child.stdin is not None:
        copies.append(threading.Thread(target=_feed, args=(env.stdin, child.stdin, abandoned), daemon=True))
    for source, sink in ((child.stdout, env.stdout), (child.stderr, env.stderr)):
        if source is not None:
            copies.append(threading.Thread(target=_drain, args=(source, sink, abandoned), daemon=True))
    for copy in copies:
        copy.start()
    kill = functools.partial(_kill, child)
    cancel.add_done_callback(kill)
    try:
        status = child.wait()
    finally:
        cancel.remove_done_callback(kill)
    deadline = time.monotonic() + _WAIT_DELAY
    for copy in copies:
        copy.join(_left(deadline))
    abandoned.set()
    return _SIGNAL_BASE - status if status < 0 else status


def _kill(child: Child[bytes]) -> None:
    """Kill child, if it is still there."""
    with contextlib.suppress(ProcessLookupError):
        child.kill()


def _feed(source: TextIO, sink: IO[bytes], abandoned: threading.Event) -> None:
    """Copy source into a child's standard input, then close it; a child that stops reading, or an abandoned copy, ends it."""
    with contextlib.suppress(BrokenPipeError), sink:
        while (chunk := source.read(_CHUNK)) and not abandoned.is_set():
            sink.write(chunk.encode("utf-8", "surrogateescape"))
            sink.flush()


def _drain(source: IO[bytes], sink: TextIO, abandoned: threading.Event) -> None:
    """Copy a child's output into sink until the child closes it or the copy is abandoned.

    A sink over a binary buffer, as a TextIOWrapper is, takes the bytes as
    they are; any other takes them as text, bytes that are not UTF-8 kept as
    surrogates.
    """
    raw: IO[bytes] | None = getattr(sink, "buffer", None)
    decoder = codecs.getincrementaldecoder("utf-8")("surrogateescape")
    with source:
        while (chunk := os.read(source.fileno(), _CHUNK)) and not abandoned.is_set():
            if raw is None:
                sink.write(decoder.decode(chunk))
                continue
            sink.flush()
            raw.write(chunk)
            raw.flush()
        if raw is None and not abandoned.is_set():
            sink.write(decoder.decode(b"", final=True))
