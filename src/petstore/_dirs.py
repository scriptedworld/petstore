"""Making a directory the way Go's os.MkdirAll does, every missing level with one mode."""

from __future__ import annotations

import contextlib
import errno
import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path


def make_directories(directory: Path, mode: int = 0o700) -> None:
    """Make directory and each missing parent, every one with mode.

    Path.mkdir(parents=True) gives only the last directory its mode and the
    parents the umask's, where Go's os.MkdirAll gives every level the mode.
    """
    missing: list[Path] = []
    at = directory
    while not at.exists() and at != at.parent:
        missing.append(at)
        at = at.parent
    for path in reversed(missing):
        with contextlib.suppress(FileExistsError):
            path.mkdir(mode=mode)
    if not directory.is_dir():
        raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(directory))
