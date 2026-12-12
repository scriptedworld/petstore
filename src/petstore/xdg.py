"""A program's XDG base directories and its config files, resolved the same way in every program.

    state = state_home(os.environ.get, "qwark")   # ~/.local/state/qwark
    data = read_config(os.environ.get, "infobot", "layout.toml")

Each directory is its XDG variable when that is set and absolute; a relative
value is ignored, as the XDG Base Directory specification requires. Otherwise
it is the specification's default under HOME, and an unset or relative HOME
raises NoHomeError rather than give a path relative to wherever the program
happens to run. The app name is joined on, and must be one plain path
element. XDG_RUNTIME_DIR has no default in the specification, so runtime_dir
raises NoRuntimeDirError when it is unset or relative.

getenv is passed in, os.environ.get in a program, so a test sets the
environment without touching the process's own.

read_config reads beneath the app's config directory, opening one path
element at a time from it, so a name cannot climb out by `..` or by a
symbolic link, as Go's os.Root keeps it in. A missing file, or a missing
directory, is not an error: it returns None. Given span, the read is
recorded as the event xdg.config_read, with found and the byte count, or
xdg.config_failed.
"""

from __future__ import annotations

import errno
import os
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    from petstore.trace import Span

__all__ = [
    "BadAppError",
    "EscapeError",
    "NoHomeError",
    "NoRuntimeDirError",
    "XdgError",
    "cache_home",
    "config_home",
    "data_home",
    "read_config",
    "runtime_dir",
    "state_home",
]

# How many symbolic links one read may follow: Go's os.Root follows eight.
_MAX_LINKS = 8
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
_HERE = frozenset({"", "."})
# What a step returns when it met a link and spliced it in: no descriptor is ever negative.
_FOLLOWED = -1


class XdgError(Exception):
    """A directory could not be resolved, or a read went outside it."""


class NoHomeError(XdgError):
    """A directory falls back to HOME and HOME is unset or relative."""


class NoRuntimeDirError(XdgError):
    """XDG_RUNTIME_DIR is unset or relative."""


class BadAppError(XdgError, ValueError):
    """The app is not one plain path element: empty, `.`, `..`, or holding a separator."""


class EscapeError(XdgError):
    """A config name reaches outside the app's config directory."""


def _check_app(app: str) -> None:
    """Refuse an app that is not one plain path element."""
    if app in {"", ".", ".."} or "/" in app or os.sep in app:
        message = f"xdg: app must be one path element: {app!r}"
        raise BadAppError(message)


def _absolute(value: str | None) -> Path | None:
    """Return value as a clean path when it is absolute, else None; a leading // is one /, as Go's filepath.Clean makes it."""
    if not value or not Path(value).is_absolute():
        return None
    return Path("/" + os.path.normpath(value).lstrip("/"))


def _resolve(getenv: Callable[[str], str | None], name: str, fallback: str, app: str) -> Path:
    """Return the variable if absolute, else fallback under an absolute HOME, with app joined on."""
    _check_app(app)
    directory = _absolute(getenv(name))
    if directory is not None:
        return directory / app
    home = _absolute(getenv("HOME"))
    if home is None:
        message = f"xdg: HOME is unset or relative: resolving {name}"
        raise NoHomeError(message)
    return home / fallback / app


def config_home(getenv: Callable[[str], str | None], app: str) -> Path:
    """Return $XDG_CONFIG_HOME/app, else $HOME/.config/app."""
    return _resolve(getenv, "XDG_CONFIG_HOME", ".config", app)


def state_home(getenv: Callable[[str], str | None], app: str) -> Path:
    """Return $XDG_STATE_HOME/app, else $HOME/.local/state/app."""
    return _resolve(getenv, "XDG_STATE_HOME", ".local/state", app)


def data_home(getenv: Callable[[str], str | None], app: str) -> Path:
    """Return $XDG_DATA_HOME/app, else $HOME/.local/share/app."""
    return _resolve(getenv, "XDG_DATA_HOME", ".local/share", app)


def cache_home(getenv: Callable[[str], str | None], app: str) -> Path:
    """Return $XDG_CACHE_HOME/app, else $HOME/.cache/app."""
    return _resolve(getenv, "XDG_CACHE_HOME", ".cache", app)


def runtime_dir(getenv: Callable[[str], str | None], app: str) -> Path:
    """Return $XDG_RUNTIME_DIR/app. The specification gives it no default."""
    _check_app(app)
    directory = _absolute(getenv("XDG_RUNTIME_DIR"))
    if directory is None:
        message = "xdg: XDG_RUNTIME_DIR is unset or relative"
        raise NoRuntimeDirError(message)
    return directory / app


def read_config(getenv: Callable[[str], str | None], app: str, name: str, *, span: Span | None = None) -> bytes | None:
    """Return the contents of name inside the app's config directory, or None when the file or the directory does not exist.

    Raises:
        XdgError: When the directory cannot be resolved, or name reaches
            outside it.
        OSError: When the directory or the file cannot be opened or read.

    """
    try:
        data = _read_config(getenv, app, name)
    except XdgError, OSError, ValueError:
        if span is not None:
            span.event("xdg.config_failed")
        raise
    if span is not None:
        span.event("xdg.config_read", {"found": data is not None, "bytes": len(data or b"")})
    return data


def _read_config(getenv: Callable[[str], str | None], app: str, name: str) -> bytes | None:
    """Open the config directory, following a link to it, and read name beneath it."""
    directory = config_home(getenv, app)
    try:
        root = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    try:
        descriptor = _Walk(root, name).open()
    finally:
        os.close(root)
    if descriptor is None:
        return None
    with os.fdopen(descriptor, "rb") as file:
        return file.read()


class _Walk:
    """One name opened beneath a directory a path element at a time, never above it."""

    def __init__(self, root: int, name: str) -> None:
        self._root = root
        self._name = name
        self._parts = deque(name.split("/"))
        self._held: list[int] = []
        self._links = 0

    def open(self) -> int | None:
        """Return a descriptor for the file name reaches, or None when something on the way does not exist."""
        if self._name.startswith("/"):
            self._escape()
        try:
            while self._parts:
                part = self._parts.popleft()
                if part in _HERE:
                    continue
                if part == "..":
                    self._up()
                    continue
                # A part with anything after it, a trailing separator included, must be a directory, as Go's os.Root holds.
                last = not self._parts
                found = self._step(part, last=last)
                if found == _FOLLOWED:
                    continue
                if found is None or last:
                    return found
            raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), self._name)
        finally:
            for held in self._held:
                os.close(held)

    def _here(self) -> int:
        """Return the directory the walk has reached."""
        return self._held[-1] if self._held else self._root

    def _up(self) -> None:
        """Go up one directory, refusing to go above the root."""
        if not self._held:
            self._escape()
        os.close(self._held.pop())

    def _escape(self) -> None:
        """Refuse the name: it reaches outside the directory."""
        message = f"xdg: {self._name!r} reaches outside the config directory"
        raise EscapeError(message)

    def _step(self, part: str, *, last: bool) -> int | None:
        """Open part where the walk is: return the file when last, hold a directory, or splice in a link."""
        try:
            opened = os.open(part, _FILE if last else _DIRECTORY, dir_fd=self._here())
        except FileNotFoundError:
            return None
        except OSError as problem:
            if problem.errno not in {errno.ELOOP, errno.ENOTDIR}:
                raise
            self._follow(part, problem)
            return _FOLLOWED
        if not last:
            self._held.append(opened)
        return opened

    def _follow(self, part: str, problem: OSError) -> None:
        """Put the link part points through in front of what is left, or raise problem when part is no link."""
        try:
            target = os.readlink(part, dir_fd=self._here())
        except OSError:
            raise problem from None
        self._links += 1
        if self._links > _MAX_LINKS:
            raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), self._name)
        if target.startswith("/"):
            self._escape()
        self._parts.extendleft(reversed(target.split("/")))
