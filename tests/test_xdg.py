"""Tests for xdg: base directories from an injected environment, and config read beneath its directory."""

from __future__ import annotations

import io
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from petstore.trace import STATUS_OK, open_tracer
from petstore.xdg import (
    BadAppError,
    EscapeError,
    NoHomeError,
    NoRuntimeDirError,
    XdgError,
    cache_home,
    config_home,
    data_home,
    read_config,
    runtime_dir,
    state_home,
)

if TYPE_CHECKING:
    from collections.abc import Callable

RESOLVERS: list[tuple[str, str, Callable[[Callable[[str], str | None], str], Path]]] = [
    ("XDG_CONFIG_HOME", ".config", config_home),
    ("XDG_STATE_HOME", ".local/state", state_home),
    ("XDG_DATA_HOME", ".local/share", data_home),
    ("XDG_CACHE_HOME", ".cache", cache_home),
]
OWNER_ONLY = 0o700


def env(values: dict[str, str]) -> Callable[[str], str | None]:
    """Return a getenv over a fixed map."""
    return values.get


def config_dir(tmp_path: Path) -> tuple[Path, Callable[[str], str | None]]:
    """Make base/app under tmp_path and return it with a getenv pointing XDG_CONFIG_HOME at base."""
    base = tmp_path / "base"
    directory = base / "app"
    directory.mkdir(mode=OWNER_ONLY, parents=True)
    return directory, env({"XDG_CONFIG_HOME": str(base), "HOME": "/nonexistent"})


# COVERS FR-15.1 | positive
def test_an_absolute_variable_is_used() -> None:
    """Each directory is its variable, cleaned, with the app joined on."""
    for variable, _, resolve in RESOLVERS:
        assert resolve(env({variable: "/x/base", "HOME": "/home/h"}), "app") == Path("/x/base/app")
        assert resolve(env({variable: "/x/./y/../base/", "HOME": "/home/h"}), "app") == Path("/x/base/app")
        assert str(resolve(env({variable: "//x/base"}), "app")) == "/x/base/app"
        assert str(resolve(env({"HOME": "//home/h"}), "app")).startswith("/home/h/")
    assert runtime_dir(env({"XDG_RUNTIME_DIR": "/run/user/7"}), "app") == Path("/run/user/7/app")


# COVERS FR-15.2 | edge
def test_an_unset_or_relative_variable_falls_back_under_home() -> None:
    """An empty, relative or missing variable gives the specification's default under HOME."""
    for variable, fallback, resolve in RESOLVERS:
        for value in ("", "relative/base"):
            assert resolve(env({variable: value, "HOME": "/home/h"}), "app") == Path("/home/h") / fallback / "app"
        assert resolve(env({"HOME": "/home/h"}), "app") == Path("/home/h") / fallback / "app"


# COVERS FR-15.3 | negative
def test_an_unset_or_relative_home_is_refused() -> None:
    """A fallback with HOME unset, empty or relative raises NoHomeError naming the variable."""
    for variable, _, resolve in RESOLVERS:
        for getenv in (env({}), env({"HOME": ""}), env({"HOME": "home/h"})):
            with pytest.raises(NoHomeError, match=variable):
                resolve(getenv, "app")


# COVERS FR-15.4 | negative
def test_runtime_dir_has_no_default() -> None:
    """XDG_RUNTIME_DIR unset or relative raises NoRuntimeDirError, HOME or not."""
    for getenv in (env({"HOME": "/home/h"}), env({"XDG_RUNTIME_DIR": "", "HOME": "/home/h"}), env({"XDG_RUNTIME_DIR": "run/user/7"})):
        with pytest.raises(NoRuntimeDirError):
            runtime_dir(getenv, "app")


# COVERS FR-15.9 | negative
def test_an_app_that_is_not_one_element_is_refused() -> None:
    """Every directory and read_config refuse an app that is not one plain path element."""
    getenv = env(
        {
            "XDG_CONFIG_HOME": "/x",
            "XDG_STATE_HOME": "/x",
            "XDG_DATA_HOME": "/x",
            "XDG_CACHE_HOME": "/x",
            "XDG_RUNTIME_DIR": "/x",
            "HOME": "/home/h",
        }
    )
    every = [resolve for _, _, resolve in RESOLVERS] + [runtime_dir]
    for resolve in every:
        for app in ("", ".", "..", "a/b", "/etc"):
            with pytest.raises(BadAppError):
                resolve(getenv, app)
    with pytest.raises(BadAppError):
        read_config(getenv, "..", "c")
    assert issubclass(BadAppError, ValueError)


# COVERS FR-15.5 | positive
def test_read_config_reads_the_file(tmp_path: Path) -> None:
    """A file in the app's config directory, or below it, is read whole."""
    directory, getenv = config_dir(tmp_path)
    (directory / "c.toml").write_bytes(b"a = 1\n")
    (directory / "sub").mkdir()
    (directory / "sub" / "d.toml").write_bytes(b"d")
    assert read_config(getenv, "app", "c.toml") == b"a = 1\n"
    assert read_config(getenv, "app", "./sub//d.toml") == b"d"
    assert read_config(getenv, "app", "sub/../c.toml") == b"a = 1\n"


# COVERS FR-15.5 | edge
def test_read_config_follows_links_that_stay_inside(tmp_path: Path) -> None:
    """A link to the directory itself is followed, and so is a link inside it that stays inside."""
    directory, _ = config_dir(tmp_path)
    (directory / "c.toml").write_bytes(b"c")
    (directory / "sub").mkdir()
    (directory / "sub" / "up").symlink_to("../c.toml")
    (directory / "here").symlink_to("sub")
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / "app").symlink_to(directory)
    getenv = env({"XDG_CONFIG_HOME": str(linked)})
    assert read_config(getenv, "app", "c.toml") == b"c"
    assert read_config(getenv, "app", "sub/up") == b"c"
    assert read_config(getenv, "app", "here/up") == b"c"


# COVERS FR-15.7 | edge
def test_read_config_follows_at_most_eight_links(tmp_path: Path) -> None:
    """A chain of eight links inside the directory is read; a chain of nine raises ELOOP, as Go's os.Root does."""
    directory, getenv = config_dir(tmp_path)
    (directory / "c.toml").write_bytes(b"c")
    (directory / "n9").symlink_to("c.toml")
    for at in range(8, 0, -1):
        (directory / f"n{at}").symlink_to(f"n{at + 1}")
    assert read_config(getenv, "app", "n2") == b"c"
    with pytest.raises(OSError, match="Too many levels"):
        read_config(getenv, "app", "n1")


# COVERS FR-15.6 | edge
def test_read_config_missing_is_not_an_error(tmp_path: Path) -> None:
    """A missing file, directory on the way, link target or config directory returns None."""
    directory, getenv = config_dir(tmp_path)
    (directory / "dangling").symlink_to("absent")
    assert read_config(getenv, "app", "absent.toml") is None
    assert read_config(getenv, "app", "no/such.toml") is None
    assert read_config(getenv, "app", "dangling") is None
    assert read_config(getenv, "other", "c.toml") is None


# COVERS FR-15.7 | negative
def test_read_config_cannot_climb_out(tmp_path: Path) -> None:
    """A name climbing out by .., by an absolute path or through a link is refused, and nothing outside is read."""
    directory, getenv = config_dir(tmp_path)
    (directory.parent / "secret").write_bytes(b"s")
    (directory / "out").symlink_to("../secret")
    (directory / "abs").symlink_to(directory.parent / "secret")
    (directory / "sub").mkdir()
    for name in ("../secret", "sub/../../secret", "/etc/hostname", "out", "abs"):
        with pytest.raises(EscapeError):
            read_config(getenv, "app", name)
    with pytest.raises(NoHomeError):
        read_config(env({}), "app", "c.toml")


# COVERS FR-15.7 | negative
def test_read_config_reports_what_it_cannot_read(tmp_path: Path) -> None:
    """A file where the directory should be, a directory read as a file, a file used as a directory and a link loop each raise."""
    filed = tmp_path / "filed"
    filed.mkdir()
    (filed / "app").write_bytes(b"")
    with pytest.raises(NotADirectoryError):
        read_config(env({"XDG_CONFIG_HOME": str(filed)}), "app", "c.toml")

    directory, getenv = config_dir(tmp_path)
    (directory / "c.toml").write_bytes(b"c")
    (directory / "sub").mkdir()
    (directory / "loop").symlink_to("loop")
    with pytest.raises(IsADirectoryError):
        read_config(getenv, "app", "sub")
    with pytest.raises(IsADirectoryError):
        read_config(getenv, "app", "sub/..")
    for name in ("c.toml/x", "c.toml/", "c.toml/."):
        with pytest.raises(NotADirectoryError):
            read_config(getenv, "app", name)
    with pytest.raises(OSError, match="Too many levels"):
        read_config(getenv, "app", "loop")


# COVERS FR-15.8 | positive
def test_read_config_is_recorded_on_the_span(tmp_path: Path) -> None:
    """A read, a miss and a refusal each add their event to the span, with found and the byte count."""
    spans = io.BytesIO()
    logger = logging.getLogger("test.xdg.span")
    logger.propagate = False
    tracer = open_tracer("", "s", "h", writer=spans, logger=logger, getenv=env({}))
    span = tracer.start("load")
    directory, getenv = config_dir(tmp_path)
    (directory / "c.toml").write_bytes(b"abc")
    read_config(getenv, "app", "c.toml", span=span)
    read_config(getenv, "app", "absent", span=span)
    with pytest.raises(XdgError):
        read_config(getenv, "app", "../x", span=span)
    span.end(STATUS_OK, "loaded")
    events = [(e["name"], e.get("attrs")) for e in json.loads(spans.getvalue())["events"]]
    assert events == [
        ("xdg.config_read", {"bytes": 3, "found": True}),
        ("xdg.config_read", {"bytes": 0, "found": False}),
        ("xdg.config_failed", {}),
    ]
