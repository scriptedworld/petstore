"""A directory of programs for a test to put on PATH: small scripts standing in for a tool, and links to the real ones.

    d = new(tmp_path)
    d.script("tmux", "echo 120")
    d.real("awk")
    with d.only():
        ...

only makes the directory the whole PATH, so a program the code under test
runs that the test did not provide is not found. prepend puts it first, so
the scripts shadow the real tools of the same name and everything else is
still reached; after without_shims, prepend drops mise shim directories,
empty entries and repeats from the rest. path gives the directory for a
test that hands a child its own environment.

only and prepend set PATH in this process for the length of the with
block and put back what was there, set or unset, when it ends. PATH is the
whole process's, so a test using either must not run beside another that
reads it.

real, real_as and script_with refuse a mise shim. A shim finds its tool
through mise's own state, and under a moved HOME or XDG directory it can
exec itself until the machine refuses forks. Given a shim, they ask
`mise which` for the program behind it and use that; if mise cannot say,
they raise ShimError naming the shim. Call them while HOME is still the
real one.

Every failure raises at once, which fails the test: a name that is not a
plain file name, a program PATH does not have, a shim nothing resolves.
"""

from __future__ import annotations

import os
import shutil
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from petstore.proc import capture

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = ["BadNameError", "Dir", "DirError", "NotOnPathError", "ShimError", "new"]

# mise's program name, and the directory it keeps its shims in below its data directory.
_MISE = "mise"
_SHIM_DIR = "mise/shims"
_OWNER_ONLY = 0o700
_WRITE = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC


class DirError(Exception):
    """A program could not be put in the directory."""


class BadNameError(DirError, ValueError):
    """A program name that is not a plain file name."""


class NotOnPathError(DirError, FileNotFoundError):
    """PATH finds no program by that name."""


class ShimError(DirError):
    """A mise shim that mise could not resolve to a real program."""


def new(tmp_path: Path) -> Dir:
    """Make an empty directory, mode 0700, of its own under tmp_path, which goes when pytest removes tmp_path."""
    return Dir(Path(tempfile.mkdtemp(prefix="testpath-", dir=tmp_path)))


class Dir:
    """A directory of programs."""

    def __init__(self, path: Path) -> None:
        """Hold programs in path, which exists."""
        self._path = path.absolute()
        self._no_shims = False

    @property
    def path(self) -> Path:
        """The directory."""
        return self._path

    def script(self, name: str, body: str) -> Path:
        """Write an executable `#!/bin/sh` script called name whose body follows the first line, and return its path.

        A script of that name is replaced. The interpreter is named in full,
        so the script runs whatever PATH holds; a command the body runs that
        is not a shell builtin has to be on PATH, by real under only.
        """
        return self._script(name, "/bin/sh", body)

    def script_with(self, name: str, interpreter: str, body: str) -> Path:
        """Write a script as script does with interpreter on the first line in place of /bin/sh.

        interpreter is an absolute path or a program name the current PATH
        finds, and a mise shim is resolved as real resolves one.
        """
        return self._script(name, self._find(interpreter), body)

    def real(self, name: str) -> Path:
        """Link name to the program the current PATH finds for it, past a mise shim, and return the link's path."""
        return self.real_as(name, name)

    def real_as(self, name: str, program: str) -> Path:
        """Link name to the program found for program, an absolute path or a name on the current PATH, and return the link's path."""
        _check_name(name)
        with self._opened() as directory:
            target = self._find(program)
            os.symlink(target, name, dir_fd=directory)
        return self._path / name

    def without_shims(self) -> None:
        """Make a later prepend drop from the rest of PATH every shim directory, every empty entry and every repeat.

        A shim directory is an entry holding mise/shims anywhere, or one
        resolving to a directory ending in it, as ursula's claudeOnPath
        drops them, so no program the test runs is reached through a shim.
        """
        self._no_shims = True

    @contextmanager
    def only(self) -> Iterator[None]:
        """Make the directory the whole of PATH for the with block."""
        with _path_set(str(self._path)):
            yield

    @contextmanager
    def prepend(self) -> Iterator[None]:
        """Put the directory first on PATH for the with block."""
        current = os.environ.get("PATH", "")
        dirs = [str(self._path)]
        for entry in current.split(os.pathsep) if current else []:
            if not self._no_shims or _keep(dirs, entry):
                dirs.append(entry)
        with _path_set(os.pathsep.join(dirs)):
            yield

    def _script(self, name: str, interpreter: str, body: str) -> Path:
        """Put an owner-executable script called name, run by interpreter, in the directory."""
        _check_name(name)
        with self._opened() as directory:
            written = os.open(name, _WRITE, _OWNER_ONLY, dir_fd=directory)
            with os.fdopen(written, "wb") as file:
                file.write(f"#!{interpreter}\n{body}\n".encode())
        return self._path / name

    @contextmanager
    def _opened(self) -> Iterator[int]:
        """Open the directory for the block."""
        directory = os.open(self._path, _DIRECTORY)
        try:
            yield directory
        finally:
            os.close(directory)

    @staticmethod
    def _find(program: str) -> str:
        """Return the program an absolute path or a plain name on PATH names, past any shim."""
        if not Path(program).is_absolute() and not _plain(program):
            message = f"testpath: not a plain file name, nor an absolute path: {program!r}"
            raise BadNameError(message)
        return _resolve(Path(program).name, _look_path(program))


@contextmanager
def _path_set(value: str) -> Iterator[None]:
    """Set PATH to value for the block, then put back what was there."""
    before = os.environ.get("PATH")
    os.environ["PATH"] = value
    try:
        yield
    finally:
        if before is None:
            del os.environ["PATH"]
        else:
            os.environ["PATH"] = before


def _plain(name: str) -> bool:
    """Say whether name is one file name, with no directory in it."""
    return name not in {"", ".", ".."} and "/" not in name and Path(name).name == name


def _check_name(name: str) -> None:
    """Refuse a name that is not a plain file name."""
    if not _plain(name):
        message = f"testpath: not a plain file name: {name!r}"
        raise BadNameError(message)


def _look_path(program: str) -> str:
    """Return the executable program names, as Go's exec.LookPath finds it: an absolute path as given, else on PATH."""
    if Path(program).is_absolute():
        mode = Path(program).stat().st_mode
        if stat.S_ISDIR(mode):
            raise IsADirectoryError(program)
        if not os.access(program, os.X_OK):
            raise PermissionError(program)
        return program
    found = shutil.which(program, path=os.environ.get("PATH", ""))
    if found is None:
        message = f"testpath: {program!r}: executable file not found in $PATH"
        raise NotOnPathError(message)
    if not Path(found).is_absolute():
        message = f"testpath: {program!r} resolves to {found!r}, relative to the current directory"
        raise DirError(message)
    return found


def _resolve(name: str, found: str) -> str:
    """Return the program at found, asking mise for the program behind it when found is a shim for name."""
    if not _is_shim(name, found):
        return found
    shim = f"testpath: a mise shim, which can exec itself: {found}, and mise which {name}"
    try:
        answer = capture([_MISE, "which", name])
    except OSError as problem:
        message = f"{shim}: {problem}"
        raise ShimError(message) from problem
    behind = answer.stdout.strip()
    if answer.returncode != 0:
        message = f"{shim}: exit status {answer.returncode}: {answer.stderr.strip()}"
        raise ShimError(message)
    if not Path(behind).is_absolute() or _is_shim(name, behind):
        message = f"{shim} answered {behind!r}"
        raise ShimError(message)
    return behind


def _real(path: str) -> str:
    """Return path with every link resolved, or an empty string when it will not resolve."""
    if not path:
        return ""
    try:
        return str(Path(path).resolve(strict=True))
    except OSError:
        return ""


def _is_shim(name: str, path: str) -> bool:
    """Say whether path is a mise shim for name: it sits in a mise shim directory, or it resolves to mise under another name."""
    return _is_shim_dir(str(Path(path).parent)) or (name != _MISE and Path(_real(path)).name == _MISE)


def _is_shim_dir(directory: str) -> bool:
    """Say whether directory is a mise shim directory, by its own path or its resolved one."""
    return _in_shims(directory) or _in_shims(_real(directory))


def _in_shims(directory: str) -> bool:
    """Say whether directory ends in mise's shim directory."""
    return os.path.normpath(directory).endswith("/" + _SHIM_DIR)


def _keep(dirs: list[str], entry: str) -> bool:
    """Say whether without_shims keeps entry after dirs: it is not empty, not already there, and not a shim directory or below one."""
    return entry != "" and entry not in dirs and _SHIM_DIR not in entry and not _is_shim_dir(entry)
