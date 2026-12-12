# Starting other programs

Module: `petstore.proc`

Public API: `capture`, `through`, `wait`, `spawn`, `become`, the names `Failed`,
`Error`, `Result`, `TimeoutExpired` and `Child`, and the stream choices `PIPE`
and `DEVNULL`, all from `petstore.proc`.

## Purpose

Every program a tool starts goes through this module, so bandit's judgement
about starting programs is made once, in petstore, and registered in
`SUPPRESSIONS/starting-another-program.md`. A tool or a test suite that starts
programs through it carries no pragma of its own.

A command is always a sequence of strings and no shell is involved, so each
element reaches the program as one argument. Build commands from literals and
paths you own; never from untrusted input.

## Usage

```python
import sys

from petstore.proc import Failed, become, capture, through, wait

finished = capture(["git", "status", "--short"], cwd="/srv/repo")
finished.returncode, finished.stdout, finished.stderr

capture(["git", "fetch"], check=True, timeout=30)  # raises Failed or TimeoutExpired
capture(["sort"], stdin="b\na\n").stdout  # 'a\nb\n'
capture(["xargs", "-0", "ls"], stdin=b"run.sh\0").stdout  # bytes in, bytes out

through(["make"], sys.stdout, sys.stderr)  # the child writes to these streams
wait(["less", "README.md"])  # the child uses this process's streams
become(["python3", "-m", "http.server"])  # replaces this process; never returns
```

`capture` runs to completion with both streams captured as text. `check=True`
raises `Failed` on a non-zero exit, `timeout` raises `TimeoutExpired` when it
passes first, and `env` replaces this process's environment rather than adding
to it.

`stdin` is written to the program's standard input, which is then closed, so a
filter such as `sort`, `fzf` or `rofi -dmenu` reads it to the end. A string
keeps text mode. Bytes run the program without it, so a NUL-separated list or
an undecodable byte reaches it unchanged, and `capture` returns stdout and
stderr as bytes. `wait` takes `stdin` too, in place of this process's own.

`through` hands its streams to the child when both have a file descriptor. A
stream with none, such as a `StringIO`, cannot be given to a child, so the
output is captured and written to it instead.

`wait` and `become` flush stdout first. `print()` is block-buffered when stdout
is a pipe, while the child writes straight to the descriptor, so without the
flush the child's output would arrive before whatever was printed ahead of it.
`become` finds its program on `PATH`.

### Holding a running child

`spawn` starts the program and returns at once with the standard library's own
running child, as zoidberg's `Program::spawn` does in Rust. The caller writes to
it, waits for it, signals it or leaves it running.

```python
import os
import signal

from petstore.proc import DEVNULL, PIPE, TimeoutExpired, spawn

# Killed after a minute, with everything it started.
with spawn(["make", "-j8"], timeout=60, stdin=DEVNULL, stdout=PIPE, process_group=0) as child:
    out, _ = child.communicate()

# The same, decided by the caller.
with spawn(["make", "-j8"], stdin=DEVNULL, stdout=PIPE, process_group=0) as child:
    try:
        out, _ = child.communicate(timeout=60)
    except TimeoutExpired:
        os.killpg(child.pid, signal.SIGKILL)
```

A stream left out is this process's own. `PIPE` streams carry text, or bytes
with `text=False`, and a piped stdin stays open until the caller closes it.
`process_group=0` puts the child in a group of its own and
`start_new_session=True` in a session of its own; either way `child.pid` is the
group's id. Kill the group only when the child was given one, and before the
child has been waited for: without its own group that id names no group, and
after a completed wait the system may have given it to another process.

`timeout` on `spawn` kills a child still running when it passes, whether or not
anyone is waiting: its whole group when it was given a group or session of its
own, the child alone otherwise. Nothing is raised; the exit status is
`-signal.SIGKILL`. A child that ended first is left as it is, and so is
anything it started. The deadline is kept by a thread of this process, so it
ends when this process does. It works on Linux only, where it holds the child by
a process descriptor, so it never signals a process that took over the child's number once the caller
had waited for it. Reaching a group that way needs Linux 6.9; on an older kernel
`spawn` raises `OSError` and leaves no child running.

A program that cannot be started raises the `OSError` the system gave. Leaving
a `with` block waits for the child; a child meant to outlive the caller is
started without one.

## Testing code that uses it

Start a real program. `sys.executable -c` runs a short Python script as the
child, which is what petstore's own tests do, and needs no mock and no seam.

## Requirements

[`docs/REQUIREMENTS/proc/`](../REQUIREMENTS/proc/) holds this module's
requirements, `FR-6.x`, one file each. Tests cite them with a
`# COVERS <ids> | <kind>` comment directly above the test.
