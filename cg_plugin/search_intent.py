"""Classify a search_files / terminal call as a conservative symbol lookup.

The classifier inspects only the tool name, its arguments and the process
environment. It never executes the search command, examines result metadata,
or consults index contents. It returns an immutable ``SearchIntent`` or
``None`` for anything that is not a confidently single-symbol search inside an
indexed repo.

Re-exported here for dependency injection: ``find_indexed_repo``.
"""

import re
import shlex
from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple, Optional

from .paths import find_indexed_repo

__all__ = ["SearchIntent", "classify_search", "find_indexed_repo"]

# A plain ASCII identifier. Full-match only; reject anything else as a
# reliable single symbol. Do not label all identifier-shaped words as
# symbolic — unknown natural-language cases are a heuristic limitation.
_SYMBOL = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# Config/text clues. Case-insensitive suffix or path-component matching.
_CONFIG_SUFFIXES = (
    ".env", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf",
    ".md", ".txt",
)
# Path components that signal config/settings/docs rather than source.
_CONFIG_COMPONENTS = ("config", "configs", "settings", "docs")

# Words that look like identifiers but are config-only intent. Do not treat
# every identifier-shaped word as reliably symbolic.
_CONFIG_WORDS = {"env", "config", "configs", "settings", "docs"}

# Allowed clustered short flags before the identifier.
_GREP_SHORT_FLAGS = set("rRnwiHF")
_RG_SHORT_FLAGS = set("nwiHF")

# Allowed long forms.
_LONG_FLAGS = {
    "--line-number", "--fixed-strings", "--word-regexp", "--ignore-case",
    "--with-filename", "--recursive", "--",
}

# 8 KiB bound on raw command text before any parsing.
_MAX_COMMAND_BYTES = 8 * 1024

# Shell control / expansion characters that disqualify a terminal command.
_SHELL_REJECT_CHARS = set("|&;<>\n\r`\\#*?$(){}")


class SearchIntent(NamedTuple):
    """An immutable description of a qualifying symbol search.

    ``repo`` is the canonical indexed repository root (a resolved ``Path``).
    """
    symbol: str
    repo: Path


def _is_config_text_name(name: str) -> bool:
    lowered = name.lower()
    if lowered.startswith(".env"):
        return True
    for suffix in _CONFIG_SUFFIXES:
        if lowered.endswith(suffix):
            return True
    return False


def _path_has_config_component(path_text: str) -> bool:
    path = Path(path_text)
    for part in path.parts:
        low = part.lower()
        if low in _CONFIG_COMPONENTS:
            return True
        # A filename whose stem is a config component (settings.py, config.yaml).
        stem = Path(part).stem.lower()
        if stem in _CONFIG_COMPONENTS:
            return True
        if _is_config_text_name(part):
            return True
    return False


def _is_simple_filename_glob(glob_text: str) -> bool:
    """A nonempty simple filename glob, not multiline/shell/config-only."""
    if not glob_text or "\n" in glob_text or "\r" in glob_text:
        return False
    stripped = glob_text.strip()
    if not stripped or stripped != glob_text:
        # leading/trailing whitespace is suspicious; only exact text allowed
        if stripped != glob_text:
            return False
    # Reject shell/expansion metacharacters beyond the glob star.
    for ch in glob_text:
        if ch in "|&;<>(){}$`\\#\n\r\t" or ch.isspace():
            return False
    # Must be a filename (no path separators).
    if "/" in glob_text or "\\" in glob_text:
        return False
    return not _is_config_text_name(glob_text)


def _string_or_none(value) -> Optional[str]:
    return value if isinstance(value, str) else None


def _classify_search_files(args, *, environ, getcwd, indexed_repo):
    """Return a SearchIntent for a conservative search_files symbol lookup."""
    if not isinstance(args, Mapping):
        return None

    pattern = args.get("pattern")
    if not isinstance(pattern, str):
        return None
    if not _SYMBOL.fullmatch(pattern):
        return None
    # Reject known config-only words even though they match the symbol grammar.
    if pattern.lower() in _CONFIG_WORDS:
        return None

    target = args.get("target", "content")
    if target != "content":
        return None
    output_mode = args.get("output_mode", "content")
    if output_mode not in ("content", None):
        return None

    # path defaults to "."; reject config/text-only paths and globs.
    raw_path = args.get("path", ".")
    if raw_path is None:
        raw_path = "."
    if not isinstance(raw_path, str):
        return None
    if _path_has_config_component(raw_path):
        return None
    if _is_config_text_name(Path(raw_path).name) and raw_path not in (".", ".."):
        return None

    file_glob = args.get("file_glob")
    if file_glob not in (None, ""):
        if not isinstance(file_glob, str) or not _is_simple_filename_glob(file_glob):
            return None
        if _is_config_text_name(file_glob):
            return None

    # Resolve the search anchor relative to TERMINAL_CWD / process cwd.
    anchor = _resolve_anchor(raw_path, environ, getcwd)
    if anchor is None:
        return None
    repo = _canonical_repo(anchor, indexed_repo)
    if repo is None:
        return None
    return SearchIntent(pattern, repo)


def _resolve_anchor(path_text, environ, getcwd) -> Optional[Path]:
    base = environ.get("TERMINAL_CWD") if hasattr(environ, "get") else None
    if base:
        anchor = Path(base).expanduser()
        if not anchor.is_absolute():
            anchor = Path(getcwd()) / anchor
    else:
        anchor = Path(getcwd())
    if path_text and path_text != ".":
        operand = Path(path_text).expanduser()
        if not operand.is_absolute():
            operand = anchor / operand
        anchor = operand
    try:
        return anchor.resolve()
    except OSError:
        return None


def _canonical_repo(anchor, indexed_repo) -> Optional[Path]:
    try:
        return indexed_repo(anchor)
    except OSError:
        return None
    except Exception:  # pragma: no cover - defensive fail-open
        return None


# ---------------------------------------------------------------------------
# terminal grep / rg
# ---------------------------------------------------------------------------


def _reject_shell_chars(text: str) -> bool:
    for ch in text:
        if ch in _SHELL_REJECT_CHARS:
            return True
    return False


def _is_local_path_operand(token: str) -> bool:
    """A plain local path operand, not an option token or config/text path."""
    if not token:
        return False
    if token.startswith("-"):
        return False
    if _is_config_text_name(Path(token).name) and token not in (".", ".."):
        return False
    if _path_has_config_component(token):
        return False
    return True


def _split_flags_and_rest(tokens):
    """Partition argv into (flags, positionals) honoring clustered short flags
    and the standalone ``--`` separator. Returns None on disqualification."""
    flags = []
    rest = []
    seen_double_dash = False
    for index, token in enumerate(tokens):
        if seen_double_dash:
            rest.append(token)
            continue
        if token == "--":
            seen_double_dash = True
            flags.append(token)
            continue
        if token.startswith("--"):
            if token not in _LONG_FLAGS:
                return None
            flags.append(token)
            continue
        if token.startswith("-") and len(token) > 1:
            # clustered short flags like -rn, -Rni; validated per-program below.
            flags.append(token)
            continue
        rest.append(token)
    return flags, rest


def _validate_short_flags(flag_tokens, allowed):
    for token in flag_tokens:
        if token == "--" or token.startswith("--"):
            continue
        cluster = token[1:]
        if not cluster:
            return False
        for ch in cluster:
            if ch not in allowed:
                return False
    return True


def _classify_terminal(args, *, environ, getcwd, indexed_repo):
    if not isinstance(args, Mapping):
        return None
    command = args.get("command")
    if not isinstance(command, str):
        return None
    if len(command.encode("utf-8", errors="replace")) > _MAX_COMMAND_BYTES:
        return None
    if not command.strip():
        return None
    # Reject shell control / expansion before shlex.
    if _reject_shell_chars(command):
        return None
    # background must be falsy.
    background = args.get("background", False)
    if background:
        return None

    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        return None
    if not tokens:
        return None

    program = tokens[0]
    if program not in ("grep", "rg"):
        return None

    body = tokens[1:]
    split = _split_flags_and_rest(body)
    if split is None:
        return None
    flag_tokens, rest = split

    allowed_flags = _GREP_SHORT_FLAGS if program == "grep" else _RG_SHORT_FLAGS
    if not _validate_short_flags(flag_tokens, allowed_flags):
        return None
    # --recursive only valid for grep; rg has no --recursive in our allowlist.
    if program == "rg" and "--recursive" in flag_tokens:
        return None

    # Identify the identifier and path operands in `rest`.
    # The first non-flag positional that is a bare symbol is the pattern;
    # subsequent positionals are path operands.
    if not rest:
        return None
    pattern_token = rest[0]
    operands = rest[1:]

    if not _SYMBOL.fullmatch(pattern_token):
        return None
    if pattern_token.lower() in _CONFIG_WORDS:
        return None

    # Path operands: only plain local paths, existing after resolution.
    # No targets means cwd for rg or recursive grep; otherwise reject.
    if not operands:
        # rg with no path searches cwd; recursive grep (-r/-R) searches cwd.
        if program == "rg":
            recursive = True
        else:
            recursive = any(
                ("r" in t[1:] or "R" in t[1:]) for t in flag_tokens
                if t != "--" and not t.startswith("--")
            )
            if not recursive:
                return None
        workdir = _terminal_workdir(args, environ, getcwd)
        if workdir is None:
            return None
        repo = _canonical_repo(workdir, indexed_repo)
        if repo is None:
            return None
        return SearchIntent(pattern_token, repo)

    # Resolve operands relative to the terminal workdir; require each to be a
    # local path and to produce the same indexed repo.
    workdir = _terminal_workdir(args, environ, getcwd)
    if workdir is None:
        return None
    repos = set()
    for operand in operands:
        if not _is_local_path_operand(operand):
            return None
        resolved = _resolve_operand(operand, workdir)
        if resolved is None:
            return None
        repo = _canonical_repo(resolved, indexed_repo)
        if repo is None:
            return None
        repos.add(str(repo))
    if len(repos) != 1:
        return None
    return SearchIntent(pattern_token, Path(next(iter(repos))))


def _terminal_workdir(args, environ, getcwd) -> Optional[Path]:
    raw = args.get("workdir")
    base = environ.get("TERMINAL_CWD") if hasattr(environ, "get") else None
    if base:
        workdir = Path(base).expanduser()
        if not workdir.is_absolute():
            workdir = Path(getcwd()) / workdir
    else:
        workdir = Path(getcwd())
    if raw:
        raw_path = Path(raw).expanduser()
        if not raw_path.is_absolute():
            workdir = workdir / raw_path
        else:
            workdir = raw_path
    try:
        return workdir.resolve()
    except OSError:
        return None


def _resolve_operand(operand, workdir) -> Optional[Path]:
    path = Path(operand).expanduser()
    if not path.is_absolute():
        path = workdir / path
    # Skip unresolvable / remote-looking paths rather than attributing them to
    # a host checkout. Require the path to exist locally.
    try:
        if not path.exists():
            return None
        return path.resolve()
    except OSError:
        return None


def classify_search(tool_name, args, *, environ, getcwd, indexed_repo=find_indexed_repo):
    """Return a ``SearchIntent`` for a qualifying symbol search, else ``None``.

    Never executes the search command, examines result metadata, or
    auto-initializes an index. Raises are swallowed into ``None``.
    """
    try:
        if tool_name == "search_files":
            return _classify_search_files(args, environ=environ, getcwd=getcwd,
                                          indexed_repo=indexed_repo)
        if tool_name == "terminal":
            return _classify_terminal(args, environ=environ, getcwd=getcwd,
                                      indexed_repo=indexed_repo)
    except OSError:
        return None
    except Exception:  # pragma: no cover - defensive fail-open
        return None
    return None
