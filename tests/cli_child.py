"""A program on petstore.cli.run, for the cli tests to start as a process of its own.

Its command wait prints ready, waits for its Cancel, prints ended and exits
3; elsewhere does the same after a thread other than the main one sends
itself SIGTERM; code N exits N; any other plain NAME runs child-NAME from PATH. Where
run leaves its signal handlers in place, it exits 99 whatever the command
returned.
"""

from __future__ import annotations

import signal
import sys
import threading
import time

from petstore import cli

WAITED = 3
# The status in place of the program's when run left its signal handlers in place.
NOT_RESTORED = 99
# Long enough for the main thread to be waiting on its Cancel when the signal comes.
MAIN_THREAD_WAITING = 0.5


def wait(ctx: cli.Context, env: cli.Env, _args: list[str]) -> int:
    """Report it is ready, then wait for the Cancel."""
    env.stdout.write("ready\n")
    env.stdout.flush()
    ended = threading.Event()
    ctx.cancel.add_done_callback(ended.set)
    ended.wait()
    env.stdout.write("ended\n")
    env.stdout.flush()
    return WAITED


def elsewhere(ctx: cli.Context, env: cli.Env, args: list[str]) -> int:
    """Have a thread that is not the main one take SIGTERM itself, then wait for the Cancel as wait does."""

    def signal_this_thread() -> None:
        time.sleep(MAIN_THREAD_WAITING)
        signal.pthread_kill(threading.get_ident(), signal.SIGTERM)

    threading.Thread(target=signal_this_thread, daemon=True).start()
    return wait(ctx, env, args)


def code(_ctx: cli.Context, _env: cli.Env, args: list[str]) -> int:
    """Exit with the argument."""
    try:
        return int(args[0])
    except ValueError:
        return cli.EXIT_USAGE


def main() -> int:
    """Run the program, and exit NOT_RESTORED in place of its status when the signal handlers were not put back."""
    before = [signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM)]
    status = cli.run("child", commands={"wait": wait, "elsewhere": elsewhere, "code": code}, external="child")
    after = [signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM)]
    return status if after == before else NOT_RESTORED


if __name__ == "__main__":
    sys.exit(main())
