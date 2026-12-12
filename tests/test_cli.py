"""Tests for a program's entry point, through real files, real scripts on a PATH and a real child process for the signals."""

from __future__ import annotations

import io
import os
import signal
import socket
import sys
import sysconfig
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from petstore import cli, testpath
from petstore.clock import Cancel
from petstore.proc import PIPE, capture, spawn
from petstore.trace import STATUS_CANCELLED, STATUS_ERROR, STATUS_OK, Record, decode
from tests.test_trace_otlp import Collector

PARENT_TP = "00-" + "ab" * 16 + "-" + "cd" * 8 + "-01"
PARENT_TRACE = "ab" * 16
PARENT_SPAN = "cd" * 8
ROOT = Path(__file__).resolve().parent.parent
CHILD = ROOT / "tests" / "cli_child.py"
# Seconds an external program that left a program of its own holding its output may take: the copies are given two.
ABANDONED_WITHIN = 4.5
# What the child's wait command exits with once its Cancel is cancelled.
WAITED = 3
# Seconds a child is given before it is killed, so a broken test ends.
CHILD_DEADLINE = 60
# A child that hangs on a signal another thread took is killed by then, failing the test.
SIGNAL_ELSEWHERE_WITHIN = 15
KILLED = 128 + signal.SIGKILL
TERMINATED = 128 + signal.SIGTERM
SOME_CODE = 5
SCRIPT_CODE = 7
OWN_COMMAND_CODE = 3
NOT_ZERO = 4
FIVE_SECONDS = 5.0
FLUSH_LOWEST = 4.0
A_MINUTE = 60.0
HALF_A_MINUTE = 30.0
# Seconds a cancelled external program may take to be gone: it was asked to sleep sixty.
GONE_WITHIN = 30


@dataclass
class Harness:
    """An Env over buffers and a fixed environment whose XDG state directory is a directory of the test's own."""

    state: Path
    vars: dict[str, str]
    stdin: io.StringIO = field(default_factory=io.StringIO)
    stdout: io.StringIO = field(default_factory=io.StringIO)
    stderr: io.StringIO = field(default_factory=io.StringIO)

    def env(self) -> cli.Env:
        """Return the harness as an Env."""
        return cli.Env(self.stdin, self.stdout, self.stderr, self.vars.get)

    def spans(self, program: str = "p") -> Path:
        """Return the spans file of program in the state directory."""
        return self.state / program / cli.SPANS_FILE


def harness(tmp_path: Path) -> Harness:
    """Make a harness with a state directory of its own under tmp_path."""
    state = Path(tempfile.mkdtemp(prefix="state-", dir=tmp_path))
    return Harness(state, {"XDG_STATE_HOME": str(state)})


def records(path: Path) -> list[Record]:
    """Read every span record in path."""
    return [decode(line) for line in path.read_text(encoding="utf-8").splitlines()]


def only(path: Path) -> Record:
    """Return the one record in path, failing on any other count."""
    found = records(path)
    assert len(found) == 1, found
    return found[0]


def returning(code: int, got: list[list[str]] | None = None) -> cli.Func:
    """Return a command keeping its arguments in got and returning code."""

    def command(_ctx: cli.Context, _env: cli.Env, args: list[str]) -> int:
        if got is not None:
            got.append(list(args))
        return code

    return command


# COVERS FR-17.2 | positive
def test_exit_statuses() -> None:
    """The three statuses are 0, 1 and 2."""
    assert (cli.EXIT_OK, cli.EXIT_FAIL, cli.EXIT_USAGE) == (0, 1, 2)


# COVERS FR-17.1 | positive
def test_os_env_is_this_process() -> None:
    """os_env holds this process's streams and reads its environment."""
    env = cli.os_env()

    assert env.stdin is sys.stdin
    assert env.stdout is sys.stdout
    assert env.stderr is sys.stderr
    assert env.getenv("PATH") == os.environ.get("PATH")


# COVERS FR-17.1 | edge
def test_an_env_left_empty_is_filled() -> None:
    """An Env given nothing reads empty input and an empty environment, and drops what is written."""
    seen: list[str | None] = []

    def command(_ctx: cli.Context, env: cli.Env, _args: list[str]) -> int:
        seen.append(str(env.stdout.write("out")))
        env.stderr.write("err")
        seen.extend([env.stdin.read(), env.getenv("PATH")])
        return cli.EXIT_OK

    assert cli.Program("p", command).main(cli.Env(), []) == cli.EXIT_OK
    assert seen == ["3", "", None]


# COVERS FR-17.3 | positive
@pytest.mark.parametrize("args", [["help"], ["-h"], ["--help"], []])
def test_help_prints_the_usage(tmp_path: Path, args: list[str]) -> None:
    """help, -h, --help and no arguments print the usage and exit 0 in a span named for help."""
    h = harness(tmp_path)

    code = cli.Program("p", usage="usage text\n").main(h.env(), args)

    assert code == cli.EXIT_OK
    assert h.stdout.getvalue() == "usage text\n"
    assert only(h.spans()).name == "p help"


# COVERS FR-17.3 | edge
def test_no_arguments_reach_fn_when_there_is_one(tmp_path: Path) -> None:
    """With a fn, no arguments run it rather than print the usage."""
    h = harness(tmp_path)

    code = cli.Program("p", returning(SOME_CODE), usage="u").main(h.env(), [])

    assert code == SOME_CODE
    assert h.stdout.getvalue() == ""


# COVERS FR-17.3 | negative
def test_help_without_usage_reaches_fn(tmp_path: Path) -> None:
    """Without usage, --help is an argument like any other."""
    h = harness(tmp_path)
    got: list[list[str]] = []

    code = cli.Program("p", returning(0, got)).main(h.env(), ["--help"])

    assert code == cli.EXIT_OK
    assert got == [["--help"]]


# COVERS FR-17.4 | positive
def test_a_command_runs_with_the_rest(tmp_path: Path) -> None:
    """A command runs with the arguments after its name, in a span named for it, and its return is the status."""
    h = harness(tmp_path)
    got: list[list[str]] = []

    code = cli.Program("p", commands={"send": returning(OWN_COMMAND_CODE, got)}).main(h.env(), ["send", "a", "b"])

    assert code == OWN_COMMAND_CODE
    assert got == [["a", "b"]]
    assert only(h.spans()).name == "p send"


# COVERS FR-17.5 | positive
def test_fn_takes_what_nothing_else_matched(tmp_path: Path) -> None:
    """Arguments no command matched go whole to fn, in a span named for the program."""
    h = harness(tmp_path)
    got: list[list[str]] = []

    code = cli.Program("p", returning(0, got), commands={"x": returning(1)}).main(h.env(), ["file.txt", "-v"])

    assert code == cli.EXIT_OK
    assert got == [["file.txt", "-v"]]
    assert only(h.spans()).name == "p"


# COVERS FR-17.5 | negative
@pytest.mark.parametrize(("args", "said"), [(["nope"], "p: no command nope\n"), ([], "p: a command is needed\n")])
def test_no_fn_refuses_an_unknown_name(tmp_path: Path, args: list[str], said: str) -> None:
    """With no fn, a name nothing matched, or no name at all, is a usage error."""
    h = harness(tmp_path)

    code = cli.Program("p").main(h.env(), args)

    assert code == cli.EXIT_USAGE
    assert h.stderr.getvalue() == said


# COVERS FR-17.8 | positive
@pytest.mark.parametrize(("code", "status"), [(0, STATUS_OK), (1, STATUS_ERROR), (2, STATUS_ERROR), (7, STATUS_ERROR)])
def test_the_root_span_ends_with_the_exit_status(tmp_path: Path, code: int, status: str) -> None:
    """The span is the program's, on the given host, with the status, reason and attr the exit status gives."""
    h = harness(tmp_path)

    assert cli.Program("p", returning(code), host="h1").main(h.env(), []) == code

    record = only(h.spans())
    assert (record.status, record.reason, record.service, record.host) == (status, f"exit {code}", "p", "h1")
    assert record.attrs == {"exit": code}
    assert record.parent is None


# COVERS FR-17.8 | positive
def test_the_default_host_is_the_short_name(tmp_path: Path) -> None:
    """With no host given, the span records this machine's name up to its first dot."""
    h = harness(tmp_path)

    cli.Program("p", returning(0)).main(h.env(), [])

    assert only(h.spans()).host == socket.gethostname().partition(".")[0]


# COVERS FR-17.8 | edge
@pytest.mark.parametrize("code", [0, 1])
def test_a_cancel_before_the_return_is_cancelled(tmp_path: Path, code: int) -> None:
    """A Cancel cancelled before the command returned ends the span cancelled, whatever the status."""
    h = harness(tmp_path)
    cancel = Cancel()

    def command(_ctx: cli.Context, _env: cli.Env, _args: list[str]) -> int:
        cancel.cancel()
        return code

    cli.Program("p", command).main(h.env(), [], cancel=cancel)

    record = only(h.spans())
    assert (record.status, record.reason, record.attrs) == (STATUS_CANCELLED, f"exit {code}", {"exit": code})


# COVERS FR-17.9 | positive
def test_traceparent_is_the_parent(tmp_path: Path) -> None:
    """A valid TRACEPARENT puts the span in its trace as a child of its span."""
    h = harness(tmp_path)
    h.vars[cli.TRACEPARENT_ENV] = PARENT_TP

    cli.Program("p", returning(0)).main(h.env(), [])

    record = only(h.spans())
    assert (record.trace_id, record.parent) == (PARENT_TRACE, PARENT_SPAN)
    assert record.span_id != PARENT_SPAN
    assert record.events == ()


# COVERS FR-17.9 | negative
def test_a_bad_traceparent_starts_a_trace(tmp_path: Path) -> None:
    """A TRACEPARENT that is not valid leaves a new trace, with an event saying so."""
    h = harness(tmp_path)
    h.vars[cli.TRACEPARENT_ENV] = "00-zz-yy-01"

    cli.Program("p", returning(0)).main(h.env(), [])

    record = only(h.spans())
    assert record.parent is None
    assert [e.name for e in record.events] == ["cli.traceparent_refused"]


# COVERS FR-17.10 | positive
def test_the_span_is_in_the_context(tmp_path: Path) -> None:
    """The command's Context carries the root span, for the command's own events, and the run's Cancel."""
    h = harness(tmp_path)
    cancel = Cancel()
    given: list[Cancel] = []

    def command(ctx: cli.Context, _env: cli.Env, _args: list[str]) -> int:
        ctx.span.event("work.done", {"n": 2})
        given.append(ctx.cancel)
        return cli.EXIT_OK

    cli.Program("p", command).main(h.env(), [], cancel=cancel)

    assert given == [cancel]

    assert [(e.name, e.attrs) for e in only(h.spans()).events] == [("work.done", {"n": 2})]


# COVERS FR-17.11 | positive
def test_spans_path_wins(tmp_path: Path) -> None:
    """spans_path takes the lines, making its directory, and the state directory's file is not written."""
    h = harness(tmp_path)
    path = tmp_path / "deep" / "own.jsonl"

    cli.Program("p", returning(0), spans_path=path).main(h.env(), [])

    assert only(path).name == "p"
    assert not h.spans().exists()


# COVERS FR-17.11 | positive
def test_spans_go_to_the_state_directory(tmp_path: Path) -> None:
    """With no XDG_STATE_HOME, the spans go to spans.jsonl under HOME's .local/state/<program>."""
    h = harness(tmp_path)
    h.vars = {"HOME": str(tmp_path)}

    code = cli.Program("p", returning(0)).main(h.env(), [])

    assert code == cli.EXIT_OK
    assert h.stderr.getvalue() == ""
    assert only(tmp_path / ".local" / "state" / "p" / cli.SPANS_FILE).name == "p"


# COVERS FR-17.11 | negative
@pytest.mark.parametrize("state", ["", "blocker"])
def test_a_spans_path_that_fails_is_reported(tmp_path: Path, state: str) -> None:
    """No HOME, or a state directory that is a file, is reported on stderr and leaves the status alone."""
    h = harness(tmp_path)
    h.vars = {}
    if state:
        blocker = tmp_path / state
        blocker.write_bytes(b"")
        h.vars["XDG_STATE_HOME"] = str(blocker)

    code = cli.Program("p", returning(NOT_ZERO)).main(h.env(), [])

    assert code == NOT_ZERO
    assert h.stderr.getvalue().startswith("p: spans not written: ")
    assert h.stderr.getvalue().count("\n") == 1


# COVERS FR-17.12 | positive
def test_shutdowns_run_after_the_span_in_order(tmp_path: Path) -> None:
    """Each hook runs in the order given, after the span was written, given the seconds left."""
    h = harness(tmp_path)
    order: list[str] = []

    def hook(name: str) -> cli.Shutdown:
        def run(timeout: float) -> None:
            order.append(f"{name} {len(records(h.spans()))} {0 < timeout <= cli.DEFAULT_FLUSH}")

        return run

    cli.Program("p", returning(0), shutdown=[hook("a"), hook("b")]).main(h.env(), [])

    assert order == ["a 1 True", "b 1 True"]


# COVERS FR-17.12 | positive
def test_the_default_flush_is_five_seconds(tmp_path: Path) -> None:
    """With no flush_timeout, a hook is given about five seconds."""
    h = harness(tmp_path)
    left: list[float] = []

    cli.Program("p", returning(0), shutdown=[left.append]).main(h.env(), [])

    assert cli.DEFAULT_FLUSH == FIVE_SECONDS
    assert FLUSH_LOWEST < left[0] <= cli.DEFAULT_FLUSH


# COVERS FR-17.12 | negative
def test_a_shutdown_error_leaves_the_status(tmp_path: Path) -> None:
    """A hook that fails is reported on stderr, and the exit status is the command's."""
    h = harness(tmp_path)

    def refuse(_timeout: float) -> None:
        message = "flush refused"
        raise cli.ShutdownError(message)

    code = cli.Program("p", returning(0), shutdown=[refuse]).main(h.env(), [])

    assert code == cli.EXIT_OK
    assert h.stderr.getvalue() == "p: shutdown: flush refused\n"


# COVERS FR-17.12 | edge
def test_shutdown_runs_when_cancelled(tmp_path: Path) -> None:
    """A Cancel already cancelled still gives the hooks the whole flush timeout."""
    h = harness(tmp_path)
    cancel = Cancel()
    cancel.cancel()
    left: list[float] = []

    code = cli.Program("p", returning(1), flush_timeout=A_MINUTE, shutdown=[left.append]).main(h.env(), [], cancel=cancel)

    assert code == cli.EXIT_FAIL
    assert h.stderr.getvalue() == ""
    assert HALF_A_MINUTE < left[0] <= A_MINUTE


# COVERS FR-17.12 | positive
def test_the_tracer_closes_after_the_shutdowns(tmp_path: Path) -> None:
    """Nothing is exported before the hooks run, and the span is exported by the time main returns."""
    collector = Collector(200)
    serving = ThreadPoolExecutor(1)
    serving.submit(collector.serve_forever)
    try:
        h = harness(tmp_path)
        h.vars["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] = collector.url + "/v1/traces"
        seen: list[int] = []

        cli.Program("p", returning(0), shutdown=[lambda _timeout: seen.append(len(collector.records()))]).main(h.env(), [])

        assert seen == [0]
        assert [r.name for r in collector.records()] == ["p"]
    finally:
        collector.shutdown()
        collector.server_close()
        serving.shutdown()


# COVERS FR-17.13 | negative
def test_run_needs_the_main_thread() -> None:
    """Program.run sets signal handlers, so it refuses any thread but the main one, before it reads anything."""
    with ThreadPoolExecutor(1) as pool:
        problem = pool.submit(cli.Program("p", returning(0)).run).exception()

    assert isinstance(problem, ValueError)


def external_harness(tmp_path: Path) -> tuple[Harness, testpath.Dir]:
    """Return a harness whose PATH holds a directory of scripts, after an empty entry that is skipped."""
    h = harness(tmp_path)
    d = testpath.new(tmp_path)
    h.vars["PATH"] = os.pathsep + str(d.path)
    return h, d


def alb() -> cli.Program:
    """Return a program running alb-NAME, with one command of its own."""
    return cli.Program("alb", external="alb", commands={"own": returning(0)})


# COVERS FR-17.6, FR-17.14 | positive
def test_external_runs_prefix_name(tmp_path: Path) -> None:
    """alb-NAME runs with the rest of the arguments on the Env's streams, and its status is the exit status."""
    h, d = external_harness(tmp_path)
    d.script("alb-hello", """read line; printf 'got %s and %s\\n' "$line" "$1"; printf e >&2; exit 7""")
    h.stdin = io.StringIO("input\n")

    code = alb().main(h.env(), ["hello", "arg"])

    assert code == SCRIPT_CODE
    assert h.stdout.getvalue() == "got input and arg\n"
    assert h.stderr.getvalue() == "e"
    record = only(h.spans("alb"))
    assert (record.name, record.reason) == ("alb hello", "exit 7")
    assert [e.name for e in record.events] == ["cli.external_started"]


# COVERS FR-17.6 | positive
def test_external_writes_straight_to_a_stream_with_a_descriptor(tmp_path: Path) -> None:
    """A stream with a descriptor is the child's own, flushed first, so what was written before comes first."""
    h, d = external_harness(tmp_path)
    d.script("alb-say", 'read line; echo "$line"')
    (tmp_path / "in").write_text("from a file\n")
    with (tmp_path / "in").open() as stdin, (tmp_path / "out").open("w") as stdout:
        stdout.write("before\n")
        code = alb().main(cli.Env(stdin, stdout, h.stderr, h.vars.get), ["say"])

    assert code == cli.EXIT_OK
    assert (tmp_path / "out").read_text() == "before\nfrom a file\n"


# COVERS FR-17.6 | edge
def test_external_output_that_is_not_utf8_is_kept(tmp_path: Path) -> None:
    """Bytes that are not UTF-8 reach a text stream as surrogates, and discarded output goes nowhere."""
    h, d = external_harness(tmp_path)
    d.script("alb-raw", "printf 'a\\377b'; printf gone >&2")

    code = alb().main(cli.Env(h.stdin, h.stdout, getenv=h.vars.get), ["raw"])

    assert code == cli.EXIT_OK
    assert h.stdout.getvalue() == "a\udcffb"


# COVERS FR-17.6 | edge
def test_an_own_command_is_never_shadowed(tmp_path: Path) -> None:
    """A command of the program's own wins over alb-NAME of the same name."""
    h, d = external_harness(tmp_path)
    d.script("alb-own", "exit 9")

    assert alb().main(h.env(), ["own"]) == cli.EXIT_OK


# COVERS FR-17.6 | negative
@pytest.mark.parametrize("name", ["Up", "-x", "9a", "a_b", "a.b", "missing"])
def test_external_refuses_what_is_not_a_plain_name(tmp_path: Path, name: str) -> None:
    """A name that is not a plain lower-case name, or names nothing on PATH, is a usage error."""
    h, d = external_harness(tmp_path)
    if name != "missing":
        d.script(f"alb-{name}", "exit 0")

    code = alb().main(h.env(), [name])

    assert code == cli.EXIT_USAGE
    assert h.stderr.getvalue() == f"alb: no command {name}\n"


# COVERS FR-17.6 | negative
@pytest.mark.parametrize("name", ["a/b", "../x"])
def test_external_refuses_a_path(tmp_path: Path, name: str) -> None:
    """A name with a separator in it is never looked for, even where the path it names is executable."""
    h, d = external_harness(tmp_path)
    (d.path / "alb-a").mkdir()
    d.script("alb-x", "exit 0")
    (d.path / "alb-a" / "b").symlink_to(d.path / "alb-x")

    assert alb().main(h.env(), [name]) == cli.EXIT_USAGE


# COVERS FR-17.6 | negative
def test_external_not_executable_is_not_found(tmp_path: Path) -> None:
    """A plain file and a directory named alb-NAME are not programs."""
    h, d = external_harness(tmp_path)
    (d.path / "alb-plain").write_text("x")
    (d.path / "alb-dir").mkdir()

    assert alb().main(h.env(), ["plain"]) == cli.EXIT_USAGE
    assert alb().main(h.env(), ["dir"]) == cli.EXIT_USAGE


# COVERS FR-17.6 | edge
def test_external_ended_by_a_signal(tmp_path: Path) -> None:
    """A program a signal ended exits 128 plus the signal."""
    h, d = external_harness(tmp_path)
    d.script("alb-die", "kill -TERM $$")

    assert alb().main(h.env(), ["die"]) == TERMINATED


# COVERS FR-17.6, FR-17.14 | negative
def test_external_already_cancelled_does_not_start(tmp_path: Path) -> None:
    """A Cancel already cancelled refuses the start: exit 1, the reason on stderr and the failed event."""
    h, d = external_harness(tmp_path)
    d.script("alb-late", "exit 0")
    cancel = Cancel()
    cancel.cancel()

    code = alb().main(h.env(), ["late"], cancel=cancel)

    assert code == cli.EXIT_FAIL
    assert h.stderr.getvalue() == "alb-late: cancelled before it started\n"
    assert [e.name for e in only(h.spans("alb")).events] == ["cli.external_failed"]


# COVERS FR-17.6, FR-17.14 | negative
def test_external_that_cannot_start(tmp_path: Path) -> None:
    """A program the system will not start exits 1 with the system's reason on stderr."""
    h, d = external_harness(tmp_path)
    script = d.path / "alb-broken"
    script.write_text("#!/nonexistent/interpreter\n")
    script.chmod(0o700)

    code = alb().main(h.env(), ["broken"])

    assert code == cli.EXIT_FAIL
    assert h.stderr.getvalue().startswith("alb-broken: ")
    assert [e.name for e in only(h.spans("alb")).events] == ["cli.external_failed"]


class CancelOnWrite(io.StringIO):
    """Output that cancels a Cancel at the first write: the child has started."""

    def __init__(self, cancel: Cancel) -> None:
        """Cancel cancel on the first write."""
        super().__init__()
        self._cancel = cancel

    def write(self, s: str, /) -> int:
        """Keep s and cancel."""
        self._cancel.cancel()
        return super().write(s)


# COVERS FR-17.6 | edge
def test_a_cancel_kills_the_external_program(tmp_path: Path) -> None:
    """A Cancel cancelled while the program runs kills it, and the span says cancelled."""
    h, d = external_harness(tmp_path)
    d.script("alb-sleep", "echo up; exec sleep 60")
    cancel = Cancel()
    began = time.monotonic()

    code = alb().main(cli.Env(h.stdin, CancelOnWrite(cancel), h.stderr, h.vars.get), ["sleep"], cancel=cancel)

    assert code == KILLED
    assert time.monotonic() - began < GONE_WITHIN
    assert only(h.spans("alb")).status == STATUS_CANCELLED


# COVERS FR-17.6 | edge
def test_a_program_left_holding_the_output_is_not_waited_for(tmp_path: Path) -> None:
    """A program the external one started, still holding its output, holds main up for the wait delay alone."""
    h, d = external_harness(tmp_path)
    d.script("alb-leave", "sleep 8 & echo left")
    began = time.monotonic()

    code = alb().main(h.env(), ["leave"])

    assert code == cli.EXIT_OK
    assert time.monotonic() - began < ABANDONED_WITHIN
    assert h.stdout.getvalue() == "left\n"


class EndlessInput(io.StringIO):
    """Input whose read waits until released."""

    def __init__(self) -> None:
        """Hold every read."""
        super().__init__()
        self.released = threading.Event()

    def read(self, size: int | None = -1, /) -> str:
        """Wait for release, then read nothing."""
        self.released.wait()
        return super().read(size)


# COVERS FR-17.6 | edge
def test_input_that_never_ends_is_not_waited_for(tmp_path: Path) -> None:
    """A program that ends without reading input that never ends holds main up for the wait delay alone."""
    h, d = external_harness(tmp_path)
    d.script("alb-quiet", "exit 3")
    stdin = EndlessInput()
    began = time.monotonic()
    try:
        code = alb().main(cli.Env(stdin, h.stdout, h.stderr, h.vars.get), ["quiet"])
    finally:
        stdin.released.set()

    assert code == OWN_COMMAND_CODE
    assert time.monotonic() - began < ABANDONED_WITHIN


# COVERS FR-17.6 | edge
def test_a_text_stream_over_bytes_takes_the_bytes_as_they_are(tmp_path: Path) -> None:
    """A text stream with a binary buffer and strict errors gets the program's bytes unchanged, after its own text."""
    h, d = external_harness(tmp_path)
    d.script("alb-raw", "printf 'a\\377b'")
    raw = io.BytesIO()
    stdout = io.TextIOWrapper(raw, encoding="utf-8", errors="strict")
    stdout.write("mine ")

    code = alb().main(cli.Env(h.stdin, stdout, h.stderr, h.vars.get), ["raw"])

    assert code == cli.EXIT_OK
    assert raw.getvalue() == b"mine a\xffb"


def child_argv(*args: str, no_site: bool = False) -> list[str]:
    """Return the command running the child program, under coverage when this process is, so its lines are measured.

    The coverage settings and data are named from this tree, so a child run
    from another directory is measured too. no_site runs the interpreter
    without site-packages, so only what PYTHONPATH names imports.
    """
    python = [sys.executable, "-S"] if no_site else [sys.executable]
    if "coverage" in sys.modules:
        measured = ["-m", "coverage", "run", "--parallel-mode", f"--rcfile={ROOT / 'pyproject.toml'}", f"--data-file={ROOT / '.coverage'}"]
        return [*python, *measured, str(CHILD), *args]
    return [*python, str(CHILD), *args]


# COVERS FR-17.6 | edge
def test_a_relative_path_entry_runs_the_file_it_found(tmp_path: Path) -> None:
    """A PATH entry of . finds child-NAME in the working directory, and that file is the one run."""
    d = testpath.new(tmp_path)
    d.script("child-here", "echo ran")

    finished = capture(child_argv("here"), env=child_env(tmp_path, PATH="."), cwd=d.path)

    assert (finished.returncode, finished.stdout) == (cli.EXIT_OK, "ran\n"), finished.stderr


# COVERS FR-17.11 | negative
def test_export_without_the_trace_extra_writes_lines_alone(tmp_path: Path) -> None:
    """An OTLP endpoint set where petstore[trace] does not import is reported, and the spans still reach the file."""
    lib = tmp_path / "lib"
    lib.mkdir()
    # petstore reads its version from its installed metadata.
    for metadata in Path(sysconfig.get_paths()["purelib"]).glob("petstore-*.dist-info"):
        (lib / metadata.name).symlink_to(metadata)
    if "coverage" in sys.modules:
        (lib / "coverage").symlink_to(Path(sys.modules["coverage"].__file__ or "").parent)
    env = child_env(tmp_path, PYTHONPATH=os.pathsep.join([str(ROOT / "src"), str(lib)]), OTEL_EXPORTER_OTLP_ENDPOINT="http://127.0.0.1:9")

    finished = capture(child_argv("code", "0", no_site=True), env=env)

    assert finished.returncode == cli.EXIT_OK, finished.stderr
    assert finished.stderr.startswith("child: spans not exported: ")
    assert only(tmp_path / "child" / cli.SPANS_FILE).name == "child code"


def child_env(state: Path, **more: str) -> dict[str, str]:
    """Return this process's environment with state as the XDG state directory, no OTLP endpoint and no TRACEPARENT, then more."""
    kept = {k: v for k, v in os.environ.items() if not k.startswith("OTEL_") and k != cli.TRACEPARENT_ENV}
    return kept | {"XDG_STATE_HOME": str(state)} | more


def signalled(state: Path, sig: signal.Signals) -> tuple[int, str]:
    """Start the child waiting, send it sig once it is ready, and return its status and what it printed after."""
    child = spawn(child_argv("wait"), stdout=PIPE, env=child_env(state), timeout=CHILD_DEADLINE)
    assert child.stdout is not None
    with child:
        assert child.stdout.readline() == "ready\n"
        child.send_signal(sig)
        rest = child.stdout.read()
    return child.returncode, rest


# COVERS FR-17.13, FR-17.8 | positive
@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_run_cancels_on_a_signal(tmp_path: Path, sig: signal.Signals) -> None:
    """SIGTERM or SIGINT cancels the command's Cancel; the command returns, and the span is flushed as cancelled."""
    code, rest = signalled(tmp_path, sig)

    assert (code, rest) == (WAITED, "ended\n")
    record = only(tmp_path / "child" / cli.SPANS_FILE)
    assert (record.name, record.reason, record.status) == ("child wait", "exit 3", STATUS_CANCELLED)


# COVERS FR-17.13, FR-17.8 | edge
def test_run_cancels_on_a_signal_another_thread_took(tmp_path: Path) -> None:
    """A signal the kernel hands to a thread other than the main one still cancels, while the main thread waits on a lock."""
    finished = capture(child_argv("elsewhere"), env=child_env(tmp_path), timeout=SIGNAL_ELSEWHERE_WITHIN)

    assert (finished.returncode, finished.stdout) == (WAITED, "ready\nended\n"), finished.stderr
    record = only(tmp_path / "child" / cli.SPANS_FILE)
    assert (record.name, record.status) == ("child elsewhere", STATUS_CANCELLED)


# COVERS FR-17.13 | positive
def test_run_reads_the_process(tmp_path: Path) -> None:
    """The child's run reads its arguments and environment and returns the status for sys.exit."""
    env = child_env(tmp_path, TRACEPARENT=PARENT_TP)

    finished = capture(child_argv("code", "0"), env=env)

    assert finished.returncode == cli.EXIT_OK, finished.stderr
    record = only(tmp_path / "child" / cli.SPANS_FILE)
    assert (record.name, record.parent, record.status) == ("child code", PARENT_SPAN, STATUS_OK)
    assert capture(child_argv("code", "x"), env=env).returncode == cli.EXIT_USAGE


# COVERS FR-17.7 | positive
def test_external_gets_the_traceparent_of_the_root_span(tmp_path: Path) -> None:
    """The external program gets this process's environment with TRACEPARENT naming the root span in place of the one given."""
    d = testpath.new(tmp_path)
    d.script("child-tp", 'printf "%s %s\\n" "$TRACEPARENT" "$CLI_TEST_INHERITED"')
    env = child_env(tmp_path, PATH=str(d.path), TRACEPARENT="00-stale-stale-01", CLI_TEST_INHERITED="kept")

    finished = capture(child_argv("tp"), env=env)

    assert finished.returncode == cli.EXIT_OK, finished.stderr
    record = only(tmp_path / "child" / cli.SPANS_FILE)
    assert finished.stdout == f"00-{record.trace_id}-{record.span_id}-01 kept\n"
