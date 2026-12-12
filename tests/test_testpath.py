"""Tests for testpath: a directory of scripts and real programs put on PATH, run through real processes."""

from __future__ import annotations

import os
import shutil
import stat
from contextlib import contextmanager
from typing import TYPE_CHECKING

import pytest

from petstore.proc import capture
from petstore.testpath import BadNameError, DirError, NotOnPathError, ShimError, new

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

OWNER_ONLY = 0o700
EXIT_THREE, EXIT_FOUR, EXIT_FIVE, EXIT_SEVEN = 3, 4, 5, 7


@contextmanager
def path_of(*dirs: str | Path) -> Iterator[None]:
    """Make dirs the whole of PATH for the block, then put back what was there."""
    before = os.environ.get("PATH")
    os.environ["PATH"] = os.pathsep.join(str(d) for d in dirs)
    try:
        yield
    finally:
        if before is None:
            os.environ.pop("PATH", None)
        else:
            os.environ["PATH"] = before


def fake_mise(tmp_path: Path, answer: str) -> Path:
    """Write a mise whose `which tool` prints answer, or which fails when answer is empty, and return its path."""
    body = "echo 'mise: tool is not installed' >&2\nexit 1"
    if answer:
        body = f"[ \"$1 $2\" = \"which tool\" ] || exit 1\nprintf '%s\\n' '{answer}'"
    return new(tmp_path).script("mise", body)


def shims_under(tmp_path: Path) -> Path:
    """Make and return an empty mise shim directory of the test's own."""
    made = new(tmp_path).path / "mise" / "shims"
    made.mkdir(parents=True)
    return made


def shim(directory: Path, target: Path | str) -> Path:
    """Put tool in directory as a link to target and return the link."""
    link = directory / "tool"
    link.symlink_to(target)
    return link


def first_line(path: Path) -> str:
    """Return the first line of the file at path."""
    return path.read_text().split("\n", 1)[0]


def path_is(*dirs: str | Path) -> None:
    """Assert PATH is dirs, in order."""
    assert os.environ.get("PATH") == os.pathsep.join(str(d) for d in dirs)


def links_to(link: Path) -> str:
    """Return what link points at."""
    return str(link.readlink())


# COVERS FR-16.1 | positive
def test_new_is_an_empty_directory_of_its_own_under_tmp_path(tmp_path: Path) -> None:
    """Each new is a different empty absolute directory inside tmp_path, mode 0700."""
    one, two = new(tmp_path).path, new(tmp_path).path
    assert one != two
    for made in (one, two):
        assert made.is_absolute()
        assert made.parent == tmp_path
        assert list(made.iterdir()) == []
        assert stat.S_IMODE(made.stat().st_mode) == OWNER_ONLY


# COVERS FR-16.2, FR-16.8 | positive
def test_a_script_runs_by_name_with_its_directory_as_the_whole_path(tmp_path: Path) -> None:
    """A script is executable by its owner, begins #!/bin/sh, and runs by name when its directory is all of PATH."""
    d = new(tmp_path)
    path = d.script("greet", "printf 'hi %s\\n' \"$1\"")
    assert path == d.path / "greet"
    with d.only():
        path_is(d.path)
        result = capture(["greet", "a b"])
        assert (result.returncode, result.stdout) == (0, "hi a b\n")
        with pytest.raises(FileNotFoundError):
            capture(["ls"])
    assert stat.S_IMODE(path.stat().st_mode) == OWNER_ONLY
    assert first_line(path) == "#!/bin/sh"
    d.script("greet", "exit 9")
    assert path.read_text() == "#!/bin/sh\nexit 9\n"


# COVERS FR-16.9 | positive
def test_prepend_shadows_a_tool_and_keeps_the_rest(tmp_path: Path) -> None:
    """Prepend puts the directory before PATH as it was, so a script shadows ls and the real sh is still found."""
    before = os.environ["PATH"]
    d = new(tmp_path)
    d.script("ls", "echo shadowed")
    with d.prepend():
        path_is(d.path, before)
        assert capture(["ls"]).stdout == "shadowed\n"
        assert capture(["sh", "-c", "exit 4"]).returncode == EXIT_FOUR


# COVERS FR-16.8, FR-16.9 | positive
def test_path_is_restored_when_the_block_ends(tmp_path: Path) -> None:
    """PATH is what it was after only and prepend, set or unset, and after a block that raised."""
    before = os.environ["PATH"]
    with new(tmp_path).only():
        pass
    with new(tmp_path).prepend():
        pass
    with pytest.raises(RuntimeError), new(tmp_path).only():
        raise RuntimeError
    assert os.environ["PATH"] == before
    with path_of():
        del os.environ["PATH"]
        d = new(tmp_path)
        with d.prepend():
            path_is(d.path)
        with d.only():
            pass
        assert "PATH" not in os.environ
    assert os.environ["PATH"] == before


# COVERS FR-16.4 | positive
def test_real_links_the_program_path_finds(tmp_path: Path) -> None:
    """Real links to the program PATH finds, which then runs through the link alone."""
    want = shutil.which("sh")
    d = new(tmp_path)
    link = d.real("sh")
    assert links_to(link) == want
    with d.only():
        assert capture(["sh", "-c", "exit 3"]).returncode == EXIT_THREE


def past_the_shim(tmp_path: Path, behind: Path) -> None:
    """Check real, real_as and script_with each reach behind, the program behind the shim PATH finds as tool, and that it runs."""
    d = new(tmp_path)
    assert links_to(d.real("tool")) == str(behind)
    assert links_to(d.real_as("alias", "tool")) == str(behind)
    assert first_line(d.script_with("run", "tool", "")) == f"#!{behind}"
    with d.only():
        assert capture(["tool"]).returncode == EXIT_SEVEN


# A shim is known three ways: by the directory it sits in, by that directory
# reached through a link, and by being mise under another name.
#
# COVERS FR-16.6, FR-16.11, FR-16.12 | positive
def test_real_links_the_program_behind_a_mise_shim(tmp_path: Path) -> None:
    """Real, real_as and script_with each look past a shim found any of the three ways."""
    behind = new(tmp_path).script("tool", "exit 7")
    mise = fake_mise(tmp_path, str(behind))
    via_link = new(tmp_path).path / "bin"
    via_link.symlink_to(shim(shims_under(tmp_path), behind).parent)
    for directory in (shim(shims_under(tmp_path), behind).parent, via_link, shim(new(tmp_path).path, mise).parent):
        with path_of(directory, mise.parent):
            past_the_shim(tmp_path, behind)


# A directory called shims that is not mise's, and mise itself, are not
# shims: the mise on PATH refuses every question, so asking it would fail.
#
# COVERS FR-16.6 | negative
def test_real_leaves_what_is_not_a_shim_alone(tmp_path: Path) -> None:
    """A link in a plain shims directory, and mise itself, are linked as found."""
    behind = new(tmp_path).script("tool", "exit 7")
    plain = new(tmp_path).path / "shims"
    plain.mkdir()
    tool = shim(plain, behind)
    mise = fake_mise(tmp_path, "")
    with path_of(plain, mise.parent):
        d = new(tmp_path)
        assert links_to(d.real("tool")) == str(tool)
        assert links_to(d.real("mise")) == str(mise)


# COVERS FR-16.7 | negative
def test_real_refuses_a_shim_mise_cannot_resolve(tmp_path: Path) -> None:
    """Mise failing, missing, answering a shim or answering a relative path each raise ShimError naming the shim."""
    behind = new(tmp_path).script("tool", "exit 7")
    for answer, want in (
        ("", "not installed"),
        ("-", "No such file"),
        (str(shims_under(tmp_path) / "tool"), "answered"),
        ("tool", "answered"),
    ):
        directory = shims_under(tmp_path)
        link = shim(directory, behind)
        dirs = [directory] if answer == "-" else [directory, fake_mise(tmp_path, answer).parent]
        with path_of(*dirs), pytest.raises(ShimError) as raised:
            new(tmp_path).real("tool")
        assert str(link) in str(raised.value)
        assert want in str(raised.value)


# COVERS FR-16.3 | negative
def test_a_name_that_is_not_a_plain_file_name_is_refused(tmp_path: Path) -> None:
    """Script and real refuse a name that is empty, . or .., or holds a separator, and write nothing."""
    d = new(tmp_path)
    for name in ("", ".", "..", "../x", "a/b", "/bin/sh", "a/"):
        with pytest.raises(BadNameError):
            d.script(name, "")
        with pytest.raises(BadNameError):
            d.real(name)
    assert list(d.path.iterdir()) == []
    assert issubclass(BadNameError, ValueError)


# COVERS FR-16.2, FR-16.4 | negative
def test_nothing_is_written_over_or_into_a_missing_directory(tmp_path: Path) -> None:
    """A second link of one name, a script over a directory or a link, and a write into a removed directory each raise."""
    d = new(tmp_path)
    d.real("sh")
    with pytest.raises(FileExistsError):
        d.real("sh")
    with pytest.raises(OSError, match="Too many levels"):
        d.script("sh", "")
    (d.path / "busy").mkdir()
    with pytest.raises(IsADirectoryError):
        d.script("busy", "")
    gone = new(tmp_path)
    gone.path.rmdir()
    with pytest.raises(FileNotFoundError):
        gone.script("x", "")


# COVERS FR-16.5 | negative
def test_real_refuses_a_program_path_does_not_have(tmp_path: Path) -> None:
    """A name PATH does not find, PATH empty or unset included, raises NotOnPathError, a FileNotFoundError."""
    d = new(tmp_path)
    with path_of(new(tmp_path).path), pytest.raises(NotOnPathError, match="executable file not found"):
        d.real("sh")
    with path_of(), pytest.raises(NotOnPathError):
        d.real("sh")
    with path_of():
        del os.environ["PATH"]
        with pytest.raises(NotOnPathError):
            d.real("sh")
    assert issubclass(NotOnPathError, FileNotFoundError)


# COVERS FR-16.5 | edge
def test_real_refuses_a_program_found_relative_to_the_working_directory(tmp_path: Path) -> None:
    """A PATH entry that is relative finds a program only relative to the working directory, which is refused."""
    holder = new(tmp_path)
    holder.script("tool", "exit 7")
    relative = os.path.relpath(holder.path)
    with path_of(relative), pytest.raises(DirError, match="relative to the current directory"):
        new(tmp_path).real("tool")


# As ursula's claudeOnPath does: an entry holding mise/shims anywhere is
# dropped, below a shim directory included, and so is one linking to a shim
# directory, an empty entry and a repeat. The rest stays in order.
#
# COVERS FR-16.10 | positive
def test_without_shims_drops_shims_empties_and_repeats(tmp_path: Path) -> None:
    """Prepend after without_shims keeps only the plain entries, once each, and only is unchanged."""
    shims = shims_under(tmp_path)
    via_link = new(tmp_path).path / "bin"
    via_link.symlink_to(shims)
    keep_a, keep_b = new(tmp_path).path, new(tmp_path).path / "shims"
    with path_of(keep_a, "", shims, shims / "sub", via_link, keep_a, keep_b):
        d = new(tmp_path)
        d.without_shims()
        with d.prepend():
            path_is(d.path, keep_a, keep_b)
        with d.only():
            path_is(d.path)


# COVERS FR-16.10 | negative
def test_prepend_keeps_shims_unless_asked(tmp_path: Path) -> None:
    """Without without_shims, prepend keeps every entry, a shim directory and an empty one included."""
    shims = shims_under(tmp_path)
    with path_of(shims, ""):
        d = new(tmp_path)
        with d.prepend():
            path_is(d.path, shims, "")


# An absolute path to a shim is resolved by the shim's own name, which is
# all the fake mise answers to.
#
# COVERS FR-16.11, FR-16.12 | positive
def test_an_absolute_shim_is_resolved_by_its_name(tmp_path: Path) -> None:
    """real_as and script_with given an absolute shim reach the program behind it."""
    behind = new(tmp_path).script("tool", "exit 7")
    mise = fake_mise(tmp_path, str(behind))
    absolute = shim(shims_under(tmp_path), mise)
    with path_of(mise.parent):
        d = new(tmp_path)
        assert links_to(d.real_as("x", str(absolute))) == str(behind)
        assert first_line(d.script_with("y", str(absolute), "")) == f"#!{behind}"


# COVERS FR-16.11 | positive
def test_real_as_runs_a_real_tool_under_another_name(tmp_path: Path) -> None:
    """real_as links a name to sh, by name or by absolute path, and it runs under the new name."""
    want = shutil.which("sh")
    assert want is not None
    d = new(tmp_path)
    assert links_to(d.real_as("alb-hello", "sh")) == want
    assert links_to(d.real_as("abs", want)) == want
    with d.only():
        assert capture(["alb-hello", "-c", "exit 4"]).returncode == EXIT_FOUR


# COVERS FR-16.11 | negative
def test_real_as_refuses_what_real_refuses(tmp_path: Path) -> None:
    """real_as refuses a program not found, one neither plain nor absolute, a bad name, and an absolute path that is no program."""
    d = new(tmp_path)
    with path_of(new(tmp_path).path):
        with pytest.raises(NotOnPathError):
            d.real_as("x", "sh")
        for program in ("bin/sh", ".."):
            with pytest.raises(BadNameError):
                d.real_as("x", program)
    with pytest.raises(BadNameError):
        d.real_as("../x", "/bin/sh")
    with pytest.raises(IsADirectoryError):
        d.real_as("x", str(tmp_path))
    with pytest.raises(FileNotFoundError):
        d.real_as("x", str(tmp_path / "absent"))
    plain_file = tmp_path / "plain"
    plain_file.write_text("")
    with pytest.raises(PermissionError):
        d.real_as("x", str(plain_file))
    assert list(d.path.iterdir()) == []


# COVERS FR-16.12 | positive
def test_script_with_names_its_interpreter_in_full(tmp_path: Path) -> None:
    """An interpreter by name is written as the path PATH finds; one by absolute path as given."""
    sh = shutil.which("sh")
    d = new(tmp_path)
    by_name = d.script_with("by-name", "sh", 'echo "named $1"')
    assert first_line(by_name) == f"#!{sh}"
    assert first_line(d.script_with("by-path", "/bin/sh", "exit 5")) == "#!/bin/sh"
    with d.only():
        assert capture(["by-name", "x"]).stdout == "named x\n"
        assert capture(["by-path"]).returncode == EXIT_FIVE


# COVERS FR-16.12 | negative
def test_script_with_refuses_an_interpreter_it_cannot_find(tmp_path: Path) -> None:
    """An interpreter neither plain nor absolute, not found, missing, or a shim mise cannot resolve raises and writes nothing."""
    directory = shims_under(tmp_path)
    shim(directory, "/bin/sh")
    d = new(tmp_path)
    with path_of(directory):
        for interpreter, error in (
            ("bin/sh", BadNameError),
            ("no-such-interpreter-here", NotOnPathError),
            ("/no/such/interpreter", FileNotFoundError),
            ("tool", ShimError),
        ):
            with pytest.raises(error):
                d.script_with("x", interpreter, "")
    assert list(d.path.iterdir()) == []
