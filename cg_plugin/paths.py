"""Resolve tool paths without changing the process working directory."""

from pathlib import Path
from typing import NamedTuple


class RepoStatus(NamedTuple):
    root: Path
    indexed: bool


def _absolute(value, getcwd):
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = Path(getcwd()) / path
    return path.resolve()


def resolve_tool_cwd(terminal_cwd, repo, path, getcwd):
    # An explicit repo is a stronger signal than the ambient terminal cwd. A
    # gateway can keep TERMINAL_CWD at its launch directory while a tool call
    # names a different repository; repo must win or the tool inspects the
    # wrong tree.
    base = repo or terminal_cwd
    if base is not None:
        directory = _absolute(base, getcwd)
    elif path is not None:
        operand = _absolute(path, getcwd)
        directory = operand.parent if operand.is_file() else operand
    else:
        directory = Path(getcwd()).resolve()
    if not directory.is_dir():
        raise NotADirectoryError(f"Not a directory: {directory}")
    return directory


def has_index(directory):
    return (Path(directory) / ".codegraph" / "codegraph.db").is_file()


def inspect_repo(anchor):
    directory = Path(anchor).expanduser().resolve()
    if directory.is_file():
        directory = directory.parent
    while directory != directory.parent:
        if has_index(directory):
            return RepoStatus(directory, True)
        git = directory / ".git"
        if git.is_file() or git.is_dir():
            return RepoStatus(directory, False)
        directory = directory.parent
    return None


def find_indexed_repo(anchor):
    status = inspect_repo(anchor)
    if status is not None and status.indexed:
        return status.root
    return None
