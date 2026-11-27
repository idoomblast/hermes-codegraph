"""Resolve tool paths without changing the process working directory."""

from pathlib import Path


def _absolute(value, getcwd):
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = Path(getcwd()) / path
    return path.resolve()


def resolve_tool_cwd(terminal_cwd, repo, path, getcwd):
    base = terminal_cwd or repo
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


def find_indexed_repo(anchor):
    directory = Path(anchor).expanduser().resolve()
    if directory.is_file():
        directory = directory.parent
    while directory != directory.parent:
        if has_index(directory):
            return directory
        git = directory / ".git"
        if git.is_file() or git.is_dir():
            break
        directory = directory.parent
    return None
