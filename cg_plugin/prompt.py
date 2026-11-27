"""Render a bounded hint only when the session cwd itself is indexed."""

from pathlib import Path

from .paths import has_index

INDEX_HINT = (
    "This repository has a CodeGraph index.\n"
    "Prefer codegraph in query mode for definitions and symbol lookup.\n"
    "Use read_file for full-file context."
)


def render_index_hint(session_info, *, index_present=has_index):
    """Return the fixed three-line hint for an indexed cwd, else an empty string."""
    try:
        cwd = session_info["cwd"]
    except Exception:
        return ""
    if not isinstance(cwd, str) or not cwd.strip():
        return ""
    try:
        directory = Path(cwd)
        if not directory.is_absolute():
            return ""
        present = index_present(directory)
    except Exception:
        return ""
    return INDEX_HINT if present else ""
