"""Tests for clock: the wall clock, a manual clock moved by hand, and sleep on either."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta

import pytest

from petstore.clock import Cancel, Clock, Manual, SleepCancelledError, System, sleep

EPOCH = datetime(2026, 12, 4, 9, 0, 0, tzinfo=UTC)
PATIENCE = 5.0
SECOND = timedelta(seconds=1)
MINUTE = timedelta(minutes=1)


def sleeping(clock: Clock, d: timedelta, cancel: Cancel | None = None) -> tuple[threading.Thread, list[BaseException | None]]:
    """Start sleep on a thread of its own and return it with a list that will hold what it raised, or None."""
    outcome: list[BaseException | None] = []

    def run() -> None:
        try:
            sleep(clock, d, cancel=cancel)
        except SleepCancelledError as raised:
            outcome.append(raised)
            return
        outcome.append(None)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, outcome


def until_waiting(clock: Manual, count: int) -> None:
    """Wait until clock holds count alarms, failing after PATIENCE seconds."""
    deadline = threading.Event()
    timer = threading.Timer(PATIENCE, deadline.set)
    timer.start()
    while clock.waiting() < count:
        assert not deadline.wait(0.001), "the sleep never asked the clock for an alarm"
    timer.cancel()


# COVERS FR-14.1 | positive
def test_system_clock_is_the_wall_clock() -> None:
    """System reads the wall clock in UTC, and its alarm fires on the wall clock; zero fires at once."""
    c: Clock = System()
    before = datetime.now(UTC)
    now = c.now()
    assert now >= before
    assert now.tzinfo is UTC
    fired = c.after(timedelta(milliseconds=1)).wait(PATIENCE)
    assert fired is not None
    assert fired >= now
    assert c.after(timedelta(0)).fired()
    assert c.after(-SECOND).fired()
    assert not c.after(timedelta(hours=1)).fired()


# COVERS FR-14.2 | positive
def test_manual_fires_only_when_advanced_past_the_deadline() -> None:
    """An alarm stays quiet until the clock reaches its deadline, then fires with the clock's time."""
    c = Manual(EPOCH)
    alarm = c.after(60 * SECOND)
    c.advance(59 * SECOND)
    assert not alarm.fired()
    assert alarm.wait(0) is None
    assert c.waiting() == 1

    c.advance(SECOND)
    assert alarm.wait(0) == EPOCH + MINUTE
    assert alarm.wait() == EPOCH + MINUTE
    assert c.now() == EPOCH + MINUTE
    assert c.waiting() == 0

    past = c.after(SECOND)
    c.advance(MINUTE)
    assert past.wait(0) == EPOCH + 2 * MINUTE


# COVERS FR-14.2 | edge
def test_manual_zero_duration_fires_at_once_and_order_is_kept() -> None:
    """Zero or less fires at once; advancing past one deadline fires that alarm alone, earliest first."""
    c = Manual(EPOCH)
    assert c.after(timedelta(0)).wait(0) == EPOCH
    assert c.after(-SECOND).fired()
    order: list[str] = []
    late = c.after(timedelta(hours=3))
    middle = c.after(timedelta(minutes=30))
    early = c.after(SECOND)
    middle.add_done_callback(lambda: order.append("middle"))
    early.add_done_callback(lambda: order.append("early"))
    c.advance(timedelta(hours=2))
    assert early.fired()
    assert middle.fired()
    assert not late.fired()
    assert order == ["early", "middle"]
    assert c.waiting() == 1


# COVERS FR-14.2 | edge
def test_a_callback_on_a_fired_alarm_runs_at_once_and_a_removed_one_never() -> None:
    """A callback added after the alarm fired runs at once; one removed before it fires does not run."""
    c = Manual(EPOCH)
    ran: list[str] = []
    alarm = c.after(SECOND)
    alarm.add_done_callback(lambda: ran.append("kept"))

    def gone() -> None:
        ran.append("removed")

    alarm.add_done_callback(gone)
    alarm.remove_done_callback(gone)
    alarm.remove_done_callback(gone)
    c.advance(SECOND)
    alarm.add_done_callback(lambda: ran.append("late"))
    assert ran == ["kept", "late"]


# COVERS FR-14.2 | negative
def test_a_callback_that_raises_stops_no_alarm() -> None:
    """Every due alarm has fired before any callback runs, so one that raises leaves the later alarms fired."""
    c = Manual(EPOCH)
    first, second = c.after(SECOND), c.after(2 * SECOND)

    def broken() -> None:
        raise RuntimeError

    first.add_done_callback(broken)
    with pytest.raises(RuntimeError):
        c.advance(MINUTE)
    assert first.fired()
    assert second.wait(0) == EPOCH + MINUTE
    assert c.waiting() == 0


# COVERS FR-14.3 | positive
def test_sleep_returns_once_the_clock_passes_the_duration() -> None:
    """Sleep waits for the clock to move past d, and not before."""
    c = Manual(EPOCH)
    thread, outcome = sleeping(c, MINUTE)
    until_waiting(c, 1)
    assert outcome == []
    c.advance(MINUTE)
    thread.join(PATIENCE)
    assert outcome == [None]


# COVERS FR-14.3 | positive
def test_sleep_with_a_cancel_returns_once_the_clock_passes_the_duration() -> None:
    """Given a Cancel never cancelled, sleep still returns when the time passes, and leaves the Cancel unchanged."""
    c = Manual(EPOCH)
    cancel = Cancel()
    thread, outcome = sleeping(c, MINUTE, cancel)
    until_waiting(c, 1)
    c.advance(MINUTE)
    thread.join(PATIENCE)
    assert outcome == [None]
    assert not cancel.cancelled


# COVERS FR-14.3 | negative
def test_sleep_raises_when_cancelled_first() -> None:
    """Cancelling ends a sleep before the clock moves, raising SleepCancelledError."""
    c = Manual(EPOCH)
    cancel = Cancel()
    thread, outcome = sleeping(c, timedelta(hours=1), cancel)
    until_waiting(c, 1)
    cancel.cancel()
    thread.join(PATIENCE)
    assert len(outcome) == 1
    assert isinstance(outcome[0], SleepCancelledError)
    assert str(outcome[0]) == "clock: sleep: cancelled"
    assert cancel.cancelled
    assert c.waiting() == 0


# COVERS FR-14.4 | positive
def test_a_stopped_manual_alarm_never_fires_and_leaves_nothing_waiting() -> None:
    """Stop before the deadline drops the alarm from the clock, and advancing past it fires nothing."""
    c = Manual(EPOCH)
    ran: list[str] = []
    kept, stopped = c.after(MINUTE), c.after(MINUTE)
    stopped.add_done_callback(lambda: ran.append("stopped"))
    assert stopped.stop()
    assert c.waiting() == 1
    c.advance(timedelta(hours=1))
    assert not stopped.fired()
    assert stopped.wait(0) is None
    assert kept.wait(0) == EPOCH + timedelta(hours=1)
    assert ran == []


# COVERS FR-14.4 | negative
def test_stop_on_a_fired_alarm_returns_false() -> None:
    """An alarm that fired, at once or on advance, cannot be stopped, and a second stop changes nothing."""
    c = Manual(EPOCH)
    now = c.after(timedelta(0))
    assert not now.stop()
    assert now.fired()
    later = c.after(SECOND)
    c.advance(SECOND)
    assert not later.stop()
    assert later.wait(0) == EPOCH + SECOND
    gone = c.after(SECOND)
    assert gone.stop()
    assert not gone.stop()
    assert c.waiting() == 0


# COVERS FR-14.4 | positive
def test_a_system_alarm_stops() -> None:
    """A wall clock alarm stopped before it fires never fires."""
    alarm = System().after(timedelta(milliseconds=20))
    assert alarm.stop()
    assert alarm.wait(0.1) is None
    assert not alarm.fired()


# COVERS FR-14.5 | negative
def test_advancing_backwards_raises_and_changes_nothing() -> None:
    """A negative advance raises ValueError and leaves the time and the alarms as they were."""
    c = Manual(EPOCH)
    c.after(SECOND)
    with pytest.raises(ValueError, match=r"^clock: advance by -1s: a manual clock does not run backwards$"):
        c.advance(-SECOND)
    assert c.now() == EPOCH
    assert c.waiting() == 1


# COVERS FR-14.3 | edge
def test_sleep_on_a_cancelled_cancel_does_not_wait() -> None:
    """A Cancel already cancelled raises at once and asks the clock for nothing."""
    c = Manual(EPOCH)
    cancel = Cancel()
    cancel.cancel()
    cancel.cancel()
    with pytest.raises(SleepCancelledError):
        sleep(c, timedelta(0), cancel=cancel)
    with pytest.raises(SleepCancelledError):
        sleep(c, MINUTE, cancel=cancel)
    assert c.waiting() == 0
    ran: list[bool] = []
    cancel.add_done_callback(lambda: ran.append(True))
    assert ran == [True]


# COVERS FR-14.3 | positive
def test_sleep_on_the_system_clock() -> None:
    """Sleep on the wall clock returns once the time has passed."""
    c = System()
    before = c.now()
    sleep(c, timedelta(milliseconds=5))
    assert c.now() - before >= timedelta(milliseconds=5)
