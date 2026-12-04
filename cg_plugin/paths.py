"""Resolve tool paths without changing the process working directory."""

import contextlib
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
    """A real ``.codegraph`` directory holding a regular ``codegraph.db``; links never count.

    A tracked ``.codegraph -> ../../.codegraph`` survives ``git clone``: counting
    it would make a nested repository answer from (and write to) its parent's
    index. Unreadable entries are "no index", never an error.
    """
    location = Path(directory) / ".codegraph"
    try:
        return (stat.S_ISDIR(os.lstat(location).st_mode)
                and stat.S_ISREG(os.lstat(location / "codegraph.db").st_mode))
    except OSError:
        return False


def _is_git_marker(git):
    try:
        mode = os.stat(git).st_mode
    except OSError:
        return False
    return stat.S_ISREG(mode) or stat.S_ISDIR(mode)


def inspect_repo(anchor):
    directory = Path(anchor).expanduser().resolve()
    if directory.is_file():
        directory = directory.parent
    while directory != directory.parent:
        if has_index(directory):
            return RepoStatus(directory, True)
        if _is_git_marker(directory / ".git"):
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
_EQUIVALENT_RULES = {b".codegraph", b".codegraph/", b"/.codegraph", b"/.codegraph/"}
_EXCLUDE_MAX_BYTES = 1024 * 1024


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
    try:
        if not stat.S_ISREG(os.lstat(gitdir / "HEAD").st_mode):
            return None
    except OSError:
        return None  # Git refuses a gitdir without HEAD, so the plugin does too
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
        # Linked worktrees share this file while each init locks its own root,
        # so the read-check-append must be serialized on the file itself.
        _lock_file(descriptor)
        status = os.fstat(descriptor)
        # A real exclude file is a few KiB; anything larger is not worth
        # reading (a sparse file costs nothing to plant and Git reads it fast).
        if not stat.S_ISREG(status.st_mode) or status.st_size > _EXCLUDE_MAX_BYTES:
            return
        chunks = []
        remaining = _EXCLUDE_MAX_BYTES + 1
        while remaining and (chunk := os.read(descriptor, remaining)):
            chunks.append(chunk)
            remaining -= len(chunk)
        current = b"".join(chunks)
        if len(current) > _EXCLUDE_MAX_BYTES:
            return
        if any(_git_pattern(line) in _EQUIVALENT_RULES for line in _git_lines(current)):
            return
        separator = b"" if not current or current.endswith(b"\n") else b"\n"
        os.write(descriptor, separator + _EXCLUDE_LINE.encode() + b"\n")
    finally:
        os.close(descriptor)


def _git_lines(content):
    """Exclude lines as Git splits them: bytes, ``\n`` only, a leading UTF-8 BOM and a final ``\r`` dropped.

    Python's ``str.splitlines`` also breaks on ``\v``, ``\f``, ``\x1c``-``\x1e``
    and U+2028, which Git keeps inside the line, and decoding rejects the
    non-UTF-8 bytes Git accepts.
    """
    if content.startswith(b"\xef\xbb\xbf"):
        content = content[3:]
    for line in content.split(b"\n"):
        yield line[:-1] if line.endswith(b"\r") else line


def _git_pattern(line):
    """The pattern Git reads from an exclude line: trailing unescaped spaces dropped, nothing else.

    Git keeps leading whitespace and trailing tabs, so ``b" .codegraph/"`` or
    ``b".codegraph/\t"`` is a different pattern that ignores nothing here.
    """
    return line.rstrip(b" ")


def _lock_file(descriptor):
    try:
        import fcntl
    except ImportError:  # no POSIX locking: the append stays best effort
        return
    fcntl.flock(descriptor, fcntl.LOCK_EX)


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


class IndexLocationError(Exception):
    """``<root>/.codegraph`` (or its database) is not a plain directory/file the plugin may build into."""


def index_plan(root):
    """``"init"`` for a root without a database, ``"indexed"`` when one already exists.

    The plugin never rebuilds: ``codegraph index`` deletes the database before
    it takes codegraph's own lock, so a rebuild is left to an explicit CLI run.

    Never follows links: a tracked ``.codegraph`` symlink, or a link inside it,
    survives ``git clone``, and following it would create, or delete and rebuild,
    another repository's index, or write outside the repository. Anything other
    than a real directory of regular files and directories raises
    ``IndexLocationError``.
    """
    location = Path(root) / ".codegraph"
    try:
        mode = os.lstat(location).st_mode
    except FileNotFoundError:
        return "init"
    if not stat.S_ISDIR(mode):
        raise IndexLocationError(f"{location} is not a directory")
    # codegraph writes into this directory by name and follows links
    # (`.gitignore`, `codegraph.db-wal`, `codegraph.lock`, ...), and a tracked
    # link in it survives `git clone`. Every entry must be a real file or directory.
    database = False
    with os.scandir(location) as entries:
        for entry in entries:
            if entry.is_symlink() or not (entry.is_file(follow_symlinks=False)
                                          or entry.is_dir(follow_symlinks=False)):
                raise IndexLocationError(f"{location / entry.name} is not a regular file or directory")
            if entry.name == "codegraph.db":
                if not entry.is_file(follow_symlinks=False):
                    raise IndexLocationError(f"{location / entry.name} is not a regular file")
                database = True
    return "indexed" if database else "init"


class BusyError(Exception):
    """Another plugin call is writing the same index."""


@contextlib.contextmanager
def root_lock(root):
    """Hold an exclusive, non-blocking ``flock`` on the repository root directory itself.

    Two writers of one index (two inits building it, or an init and a sync)
    must never overlap. Locking the directory (opened read-only) gives every process of every
    profile the same lock whatever its ``TMPDIR`` is, and writes nothing.
    """
    try:
        import fcntl  # POSIX only; importing lazily keeps the rest of the plugin importable elsewhere
    except ImportError:
        raise OSError("init and sync need POSIX file locking (fcntl), which this host lacks") from None

    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0))
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BusyError(f"another init or sync of {root} is running") from None
        yield
    finally:
        os.close(descriptor)
