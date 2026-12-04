"""Resolve tool paths without changing the process working directory."""

import os
import stat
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


def declared_session_cwd():
    """The host's declared cwd for this session, or ``None``.

    ``TERMINAL_CWD`` is process-global: a gateway keeps it at its own launch
    directory, so it can name a tree other than the one this session works in.
    The host pins the session's real cwd in a ContextVar (``agent.runtime_cwd``);
    read it defensively so the plugin still works on a host without one.
    """
    try:
        from agent.runtime_cwd import scoped_session_cwd
        return scoped_session_cwd().strip() or None
    except Exception:
        return None


def resolve_tool_cwd(terminal_cwd, repo, path, getcwd, session_cwd=None):
    # An explicit repo is a stronger signal than the ambient terminal cwd. A
    # gateway can keep TERMINAL_CWD at its launch directory while a tool call
    # names a different repository; repo must win or the tool inspects the
    # wrong tree.
    #
    # The session's own cwd outranks TERMINAL_CWD for the same reason: the
    # process-global env var is one directory for every session in the process,
    # so a session working in an indexed repo under another tree must not be
    # silently pointed at the gateway's launch directory.
    base = repo or session_cwd or terminal_cwd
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


def find_git_root(anchor):
    """The nearest enclosing Git working tree (``.git`` directory or worktree file), or None.

    Unlike ``inspect_repo`` this does not stop at an index marker: ``init``
    always indexes the repository root, never a subdirectory that happens to
    hold a stray index.
    """
    directory = Path(anchor).expanduser().resolve()
    if directory.is_file():
        directory = directory.parent
    while directory != directory.parent:
        git = directory / ".git"
        if git.is_file() or git.is_dir():
            return directory
        directory = directory.parent
    return None


_EXCLUDE_LINE = ".codegraph/"
# Rules that already keep the index out of `git status`.
_EQUIVALENT_RULES = {".codegraph", ".codegraph/", "/.codegraph", "/.codegraph/"}


def _is_git_dir(path):
    """True only for a real directory shaped like a Git directory, never a symlink to one."""
    try:
        if not stat.S_ISDIR(os.lstat(path).st_mode):
            return False
        return (path / "HEAD").is_file() and (path / "objects").is_dir() and (path / "refs").is_dir()
    except (OSError, ValueError):
        return False


def _pointer(path, prefix=""):
    """The path a small Git pointer file names, or None (unreadable, oversized, malformed)."""
    with open(path, "rb") as handle:
        raw = handle.read(4097)
    if len(raw) > 4096:
        return None
    text = raw.decode("utf-8").strip()
    if prefix:
        if not text.startswith(prefix):
            return None
        text = text[len(prefix):].strip()
    if not text or "\0" in text or "\n" in text:
        return None
    return Path(text)


def _git_common_dir(root):
    """The repository's shared Git directory (where ``info/exclude`` lives), or None.

    A ``.git`` file and its ``commondir`` are pointers anyone can write into a
    copied or archived tree, so the directory they name is accepted only if it
    looks like a real Git directory; Git itself refuses anything else.
    """
    git = Path(root) / ".git"
    if stat.S_ISDIR(os.lstat(git).st_mode):
        return git if _is_git_dir(git) else None
    gitdir = _pointer(git, "gitdir:")
    if gitdir is None:
        return None
    if not gitdir.is_absolute():
        gitdir = Path(root) / gitdir
    commondir = gitdir / "commondir"
    if commondir.is_file():
        common = _pointer(commondir)
        if common is None:
            return None
        gitdir = common if common.is_absolute() else gitdir / common
    gitdir = Path(os.path.realpath(gitdir))
    return gitdir if _is_git_dir(gitdir) else None


def _append_exclude(info):
    """Append the rule to ``info/exclude`` without following links or blocking on special files."""
    try:
        mode = os.lstat(info).st_mode
    except FileNotFoundError:
        os.mkdir(info)
        mode = os.lstat(info).st_mode
    if not stat.S_ISDIR(mode):
        return
    flags = os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    descriptor = os.open(info / "exclude", flags, 0o644)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return
        current = b""
        while chunk := os.read(descriptor, 65536):
            current += chunk
        lines = current.decode("utf-8").splitlines()
        if any(line.strip() in _EQUIVALENT_RULES for line in lines):
            return
        separator = b"" if not current or current.endswith(b"\n") else b"\n"
        os.write(descriptor, separator + _EXCLUDE_LINE.encode() + b"\n")
    finally:
        os.close(descriptor)


def exclude_index(root):
    """Keep ``.codegraph/`` out of ``git status`` through the local, untracked exclude file.

    ``codegraph init`` writes ``.codegraph/.gitignore`` that ignores everything
    except itself, so the directory still shows as untracked. ``info/exclude``
    is never committed, so this leaves no diff in the repository.

    Best effort, and never trusted further than Git would trust it: the common
    directory must look like a real Git directory, ``info`` must be a real
    directory and ``exclude`` a regular file, opened without following links or
    blocking. Any refusal or error is silent: the init already succeeded.
    """
    try:
        common = _git_common_dir(root)
        if common is not None:
            _append_exclude(common / "info")
    except Exception:  # the index exists; this step may never turn that into a failure
        return
