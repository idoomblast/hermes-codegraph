"""Render exact-root guidance or a once-only Git index status notice."""

from pathlib import Path

from .nudge import (
    OBSERVED_STARTUP,
    UNINDEXED_NOTICE,
    format_unindexed_notice,
    resolve_profile_name,
)
from .paths import has_index, inspect_repo

INDEX_HINT = (
    "This repository has a CodeGraph index.\n"
    "Prefer codegraph in query mode for definitions and symbol lookup.\n"
    "Use read_file for full-file context."
)


def render_index_hint(session_info, *, advisory_state=None, index_present=has_index):
    """Keep indexed rendering stable; only unindexed notices are deduplicated."""
    try:
        cwd = session_info["cwd"]
        if not isinstance(cwd, str) or not cwd.strip() or "\0" in cwd:
            return ""
        directory = Path(cwd)
        if not directory.is_absolute() or not directory.is_dir():
            return ""
        session_id = session_info.get("session_id")
        can_record = advisory_state is not None and isinstance(session_id, str) and session_id
        if index_present(directory):
            if can_record:
                key = (session_id, str(directory.resolve(strict=True)))
                advisory_state.emit_once(OBSERVED_STARTUP, key, lambda: INDEX_HINT)
            return INDEX_HINT
        if can_record:
            status = inspect_repo(directory)
            if status is not None and not status.indexed:
                key = (session_id, str(status.root))
                notice = format_unindexed_notice(resolve_profile_name(session_info))
                return advisory_state.emit_once(UNINDEXED_NOTICE, key, lambda: notice) or ""
    except Exception:
        return ""
    return ""
