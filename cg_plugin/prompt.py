"""Render exact-root guidance or a once-only Git index status notice."""

from pathlib import Path

from .nudge import (
    OBSERVED_STARTUP,
    UNINDEXED_NOTICE,
    format_unindexed_notice,
    resolve_profile_name,
)
from .paths import RepoStatus, inspect_repo

INDEX_HINT = (
    "# Exploring Codebase (MANDATORY)\n"
    "This repo has a CodeGraph index.\n"
    "**You must** call codegraph (query/explore/callers/callees/impact) BEFORE search_files, grep, "
    "or rg for symbol, definition, caller, callee or impact questions in this repo.\n"
    "Use read_file for full-file context.\n"
    "Use search_files or rg only for non-code files (*.md, *.yaml, *.json) or after codegraph "
    "returns nothing."
)


def render_index_hint(session_info, *, advisory_state=None, inspect=None, index_present=None):
    """Keep indexed rendering stable; only unindexed notices are deduplicated.

    The session cwd may sit anywhere inside the working tree: a session opened
    in ``apps/web`` or a nested package must still learn that its repository is
    indexed. ``inspect_repo`` walks up to the first ``.codegraph/codegraph.db``
    marker, stopping at a ``.git`` boundary, so this yields the same verdict the
    tool path and ``NudgePolicy`` already use instead of a second, narrower one.

    Deduplication keys on the resolved repository root rather than the raw cwd:
    sibling subdirectories of one repository share one advisory, and the
    ``observed_startup`` key matches the ``(session_id, repo_root)`` keys the
    result policy consults before emitting its passive first-touch hint.
    """
    try:
        cwd = session_info["cwd"]
        if not isinstance(cwd, str) or not cwd.strip() or "\0" in cwd:
            return ""
        directory = Path(cwd)
        if not directory.is_absolute() or not directory.is_dir():
            return ""
        probe = inspect if inspect is not None else inspect_repo
        if index_present is not None:
            # Legacy exact-directory seam: test doubles may still force the
            # indexed branch without providing a RepoStatus.
            index_present(directory)
            status = RepoStatus(directory.resolve(strict=True), True)
        else:
            status = probe(directory)
        if status is None:
            return ""
        session_id = session_info.get("session_id")
        can_record = advisory_state is not None and isinstance(session_id, str) and session_id
        key = (session_id, str(status.root))
        if status.indexed:
            if can_record:
                advisory_state.emit_once(OBSERVED_STARTUP, key, lambda: INDEX_HINT)
            return INDEX_HINT
        if can_record:
            notice = format_unindexed_notice(resolve_profile_name(session_info))
            return advisory_state.emit_once(UNINDEXED_NOTICE, key, lambda: notice) or ""
    except Exception:
        return ""
    return ""
