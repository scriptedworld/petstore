"""A program's one source of time, so a limit that reads it can be tested by moving time by hand rather than by waiting.

    c: Clock = System()
    m = Manual(start)
    alarm = m.after(timedelta(minutes=1))
    m.advance(timedelta(minutes=1))   # alarm fires now
    sleep(c, timedelta(seconds=1), cancel=stop)

System is the wall clock. Manual moves only when advance is called, and every
alarm it hands out fires exactly when the time passes its deadline. Manual is
ordinary code, not a test double: a program can run on it.

An Alarm is what after returns in place of Go's channel: it fires once, with
the clock's time when it fired, and wait reads that time as often as asked;
stop calls it off, as Go's Timer.Stop does. A Cancel is what sleep ends on in place of Go's context.

The module takes no span: reading the time does no work to record.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ["Alarm", "Cancel", "Clock", "Manual", "SleepCancelledError", "System", "sleep"]

_CANCELLED = "clock: sleep: cancelled"


class SleepCancelledError(Exception):
    """A sleep ended because its Cancel was cancelled before the duration passed."""


class _Shot:
    """Something that happens once, with a time, and runs what was waiting for it."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._done = threading.Event()
        self._at: datetime | None = None
        self._called_off = False
        self._callbacks: list[Callable[[], None]] = []

    def happen(self, at: datetime | None) -> None:
        """Mark it happened at at and run what was waiting, unless it already had or was called off."""
        for callback in self.settle(at):
            callback()

    def settle(self, at: datetime | None) -> list[Callable[[], None]]:
        """Mark it happened at at, unless it already had or was called off, and return what was waiting, for the caller to run."""
        with self._lock:
            if self._done.is_set() or self._called_off:
                return []
            self._at = at
            self._done.set()
            callbacks, self._callbacks = self._callbacks, []
        return callbacks

    def call_off(self) -> bool:
        """Make sure it never happens; True when it had neither happened nor been called off already."""
        with self._lock:
            if self._done.is_set() or self._called_off:
                return False
            self._called_off = True
            self._callbacks = []
            return True

    def done(self) -> bool:
        """Say whether it has happened."""
        return self._done.is_set()

    def wait(self, timeout: float | None) -> datetime | None:
        """Wait up to timeout seconds and return when it happened, or None if it has not."""
        if not self._done.wait(timeout):
            return None
        return self._at

    def on(self, callback: Callable[[], None]) -> None:
        """Run callback when it happens, at once when it already has."""
        with self._lock:
            if not self._done.is_set():
                self._callbacks.append(callback)
                return
        callback()

    def off(self, callback: Callable[[], None]) -> None:
        """Stop waiting with callback, if it still is."""
        with self._lock:
            if callback in self._callbacks:
                self._callbacks.remove(callback)


class Alarm:
    """Fires once, with the clock's time at that moment. A clock makes one; safe to use from several threads."""

    def __init__(self, shot: _Shot, release: Callable[[], None] = lambda: None) -> None:
        """Read the alarm through shot, which only the clock that made it fires; release lets the clock go of it."""
        self._shot = shot
        self._release = release

    def stop(self) -> bool:
        """Call the alarm off: True when it had not fired, and then it never fires and the clock holds nothing for it."""
        if not self._shot.call_off():
            return False
        self._release()
        return True

    def fired(self) -> bool:
        """Say whether the alarm has fired, without waiting."""
        return self._shot.done()

    def wait(self, timeout: float | None = None) -> datetime | None:
        """Wait up to timeout seconds, or for ever when None, and return the time it fired; None if it has not."""
        return self._shot.wait(timeout)

    def add_done_callback(self, callback: Callable[[], None]) -> None:
        """Run callback when the alarm fires, at once when it already has."""
        self._shot.on(callback)

    def remove_done_callback(self, callback: Callable[[], None]) -> None:
        """Stop running callback when the alarm fires, if it has not yet."""
        self._shot.off(callback)


class Cancel:
    """What a sleep ends on early: the twin of a context's Done. Safe to use from several threads."""

    def __init__(self) -> None:
        """Make a Cancel not yet cancelled."""
        self._shot = _Shot()

    def cancel(self) -> None:
        """End every sleep waiting on this, and every later one at once."""
        self._shot.happen(None)

    @property
    def cancelled(self) -> bool:
        """Whether cancel has been called."""
        return self._shot.done()

    def add_done_callback(self, callback: Callable[[], None]) -> None:
        """Run callback when cancel is called, at once when it already was."""
        self._shot.on(callback)

    def remove_done_callback(self, callback: Callable[[], None]) -> None:
        """Stop running callback on cancel, if it has not run yet."""
        self._shot.off(callback)


class Clock(Protocol):
    """What a program asks of time."""

    def now(self) -> datetime:
        """Return the time."""

    def after(self, d: timedelta) -> Alarm:
        """Return an alarm that fires once d has passed."""


class System:
    """The wall clock."""

    def now(self) -> datetime:
        """Return the wall clock's time, in UTC."""
        return datetime.now(UTC)

    def after(self, d: timedelta) -> Alarm:
        """Return an alarm that fires once d has passed on the wall clock; zero or less fires at once."""
        shot = _Shot()
        seconds = d.total_seconds()
        if seconds <= 0:
            shot.happen(self.now())
            return Alarm(shot)
        timer = threading.Timer(seconds, lambda: shot.happen(self.now()))
        timer.daemon = True
        timer.start()
        return Alarm(shot, timer.cancel)


class Manual:
    """A clock that moves only when advance is called. Safe to use from several threads."""

    def __init__(self, start: datetime) -> None:
        """Start the clock at start."""
        self._lock = threading.Lock()
        self._now = start
        self._waiters: list[tuple[datetime, _Shot]] = []

    def now(self) -> datetime:
        """Return the clock's time."""
        with self._lock:
            return self._now

    def after(self, d: timedelta) -> Alarm:
        """Return an alarm that fires once the clock has been advanced by d or more; zero or less fires at once."""
        shot = _Shot()
        with self._lock:
            if d <= timedelta(0):
                shot.happen(self._now)
            else:
                self._waiters.append((self._now + d, shot))
        return Alarm(shot, lambda: self._release(shot))

    def _release(self, shot: _Shot) -> None:
        """Drop shot from the alarms still waiting, if it is there."""
        with self._lock:
            self._waiters = [(at, held) for at, held in self._waiters if held is not shot]

    def advance(self, d: timedelta) -> None:
        """Move the clock by d and fire every alarm whose time has come, earliest first, each with the new time.

        Every due alarm has fired before any callback runs, so a callback
        that raises stops the callbacks after it and no alarm.

        Raises:
            ValueError: When d is negative: a manual clock does not run
                backwards, and nothing changes.

        """
        if d < timedelta(0):
            message = f"clock: advance by {d.total_seconds():g}s: a manual clock does not run backwards"
            raise ValueError(message)
        with self._lock:
            self._now += d
            now = self._now
            self._waiters.sort(key=lambda waiter: waiter[0])
            due = [shot for at, shot in self._waiters if at <= now]
            self._waiters = [(at, shot) for at, shot in self._waiters if at > now]
        callbacks = [callback for shot in due for callback in shot.settle(now)]
        for callback in callbacks:
            callback()

    def waiting(self) -> int:
        """Return how many alarms have not fired yet."""
        with self._lock:
            return len(self._waiters)


def sleep(clock: Clock, d: timedelta, *, cancel: Cancel | None = None) -> None:
    """Wait on clock until d has passed.

    When the alarm has fired and cancel has been cancelled by the time
    sleep looks, it returns: Go's select picks one of the two at random.

    Raises:
        SleepCancelledError: When cancel is cancelled first, after stopping
            the alarm so nothing is left waiting on clock; and at once,
            without asking clock for an alarm, when it already was.

    """
    if cancel is not None and cancel.cancelled:
        raise SleepCancelledError(_CANCELLED)
    alarm = clock.after(d)
    if cancel is None:
        alarm.wait()
        return
    woke = threading.Event()
    cancel.add_done_callback(woke.set)
    alarm.add_done_callback(woke.set)
    woke.wait()
    cancel.remove_done_callback(woke.set)
    alarm.remove_done_callback(woke.set)
    if alarm.stop():
        raise SleepCancelledError(_CANCELLED)
