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


def _git_common_dir(root):
    """The repository's shared Git directory (where ``info/exclude`` lives), or None."""
    git = Path(root) / ".git"
    if git.is_dir():
        return git
    text = git.read_text(encoding="utf-8").strip()
    if not text.startswith("gitdir:"):
        return None
    gitdir = Path(text[len("gitdir:"):].strip())
    if not gitdir.is_absolute():
        gitdir = Path(root) / gitdir
    commondir = gitdir / "commondir"
    if commondir.is_file():
        common = Path(commondir.read_text(encoding="utf-8").strip())
        return (common if common.is_absolute() else gitdir / common).resolve()
    return gitdir.resolve()


def exclude_index(root):
    """Keep ``.codegraph/`` out of ``git status`` through the local, untracked exclude file.

    ``codegraph init`` writes ``.codegraph/.gitignore`` that ignores everything
    except itself, so the directory still shows as untracked. ``info/exclude``
    is never committed, so this leaves no diff in the repository. Best effort:
    a failure here never fails the init that already succeeded.
    """
    try:
        common = _git_common_dir(root)
        if common is None or not common.is_dir():
            return
        exclude = common / "info" / "exclude"
        current = exclude.read_text(encoding="utf-8") if exclude.is_file() else ""
        if _EXCLUDE_LINE in current.splitlines():
            return
        exclude.parent.mkdir(exist_ok=True)
        separator = "" if not current or current.endswith("\n") else "\n"
        with exclude.open("a", encoding="utf-8") as handle:
            handle.write(f"{separator}{_EXCLUDE_LINE}\n")
    except (OSError, UnicodeDecodeError):
        return
