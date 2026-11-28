"""Inspect static terminal calls and classify conservative symbol lookups.

The classifier inspects only the tool name, its arguments and the process
environment. It never executes the search command, examines result metadata,
or consults index contents. It returns an immutable ``SearchIntent`` or
``None`` for anything that is not a confidently single-symbol search inside an
indexed repo.

Re-exported here for dependency injection: ``find_indexed_repo``.
"""

import re
from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple, Optional

from .paths import find_indexed_repo

__all__ = ["SearchIntent", "TerminalInspection", "classify_search", "find_indexed_repo", "inspect_terminal_call"]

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

# 8 KiB bound on raw command text before any parsing.
_MAX_COMMAND_BYTES = 8 * 1024

class SearchIntent(NamedTuple):
    """An immutable description of a qualifying symbol search.

    ``repo`` is the canonical indexed repository root (a resolved ``Path``).
    """
    symbol: str
    repo: Path


class TerminalInspection(NamedTuple):
    """An immutable read/search candidate with existing, canonical anchors."""

    kind: str
    symbol: Optional[str]
    anchors: tuple[Path, ...]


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
# Static shell syntax (no expansion or execution)
# ---------------------------------------------------------------------------

_CONTINUING = {"|", "&&", "||"}


class _Segment(NamedTuple):
    argv: tuple[str, ...]
    heredoc: bool
    after: str


class _RawInclude(str):
    """An unquoted wildcard allowed only inside a grep --include option."""


def _skip_heredoc(text, pos, delimiter, strip_tabs, quoted):
    parts = []
    while pos < len(text):
        end = text.find("\n", pos)
        line = text[pos:] if end < 0 else text[pos:end]
        pos = len(text) if end < 0 else end + 1
        backslashes = len(line) - len(line.rstrip("\\"))
        if not quoted and end >= 0 and backslashes % 2:
            parts.append(line[:-1])
            continue
        parts.append(line)
        logical = "".join(parts)
        if (logical.lstrip("\t") if strip_tabs else logical) == delimiter:
            return pos
        parts.clear()
    raise ValueError("unterminated heredoc")


def _scan_segments(text):
    """Separate syntactic operators before quote removal loses that distinction."""
    argv, word, pending, segments = [], [], [], []
    quote = ""
    started = quoted_word = raw_include = has_heredoc = False
    awaiting = None

    def finish_word():
        nonlocal started, awaiting, quoted_word, raw_include
        if started:
            value = "".join(word)
            if awaiting is None:
                argv.append(_RawInclude(value) if raw_include else value)
            else:
                pending.append((value, awaiting == "<<-", quoted_word))
                awaiting = None
            word.clear()
            started = quoted_word = raw_include = False

    pos = 0
    while pos < len(text):
        ch = text[pos]
        pos += 1
        if ch == "\\" and quote != "'":
            if pos == len(text):
                raise ValueError("dangling escape")
            other = text[pos]
            if other == "\n":
                pos += 1
                continue
            if not quote or other in '\\"$`':
                ch = other
                pos += 1
                started = quoted_word = True
                word.append(ch)
                continue
        if quote and ch == quote:
            quote = ""
        elif not quote and ch in "\"'":
            quote = ch
            started = quoted_word = True
        elif quote:
            if quote == '"' and awaiting is None and ch in "$`":
                raise ValueError("active expansion")
            word.append(ch)
        elif ch == "#" and not started:
            end = text.find("\n", pos)
            pos = len(text) if end < 0 else end
        elif ch in " \t":
            finish_word()
        elif ch in "\n;|&<>":
            # A numeric word glued to '<' is an IO descriptor, not argv.
            # Only the ordinary stdin heredoc syntax is supported.
            if ch == "<" and started and not quoted_word and re.fullmatch(r"[0-9]+", "".join(word)):
                raise ValueError("explicit input descriptor")
            finish_word()
            if awaiting is not None:
                raise ValueError("missing heredoc delimiter")
            if ch == "\n":
                for metadata in pending:
                    pos = _skip_heredoc(text, pos, *metadata)
                pending.clear()
                if not argv and not has_heredoc:
                    continue
            elif ch == "<" and text.startswith("<", pos):
                pos += 1
                awaiting = "<<"
                if text.startswith("-", pos):
                    pos += 1
                    awaiting = "<<-"
                has_heredoc = True
                continue
            elif ch in "<>":
                raise ValueError("unsupported redirection")
            elif ch in "&|" and text.startswith(ch, pos):
                ch *= 2
                pos += 1
            if not argv:
                raise ValueError("missing command")
            segments.append(_Segment(tuple(argv), has_heredoc, ch))
            argv.clear()
            has_heredoc = False
        else:
            if ch in "()" or (awaiting is None and (
                ch in "$`{}\r" or (ch == "~" and not started)
            )):
                raise ValueError("unsupported shell syntax")
            if awaiting is None and ch in "*?[]":
                if word[:10] != list("--include="):
                    raise ValueError("unsupported pathname expansion")
                raw_include = True
            started = True
            word.append(ch)
    finish_word()
    if pending or awaiting is not None or quote:
        raise ValueError("unfinished shell syntax")
    if argv:
        segments.append(_Segment(tuple(argv), has_heredoc, ""))
    elif segments and segments[-1].after in _CONTINUING:
        raise ValueError("unfinished connector")
    return segments


def _pipelines(segments):
    pipeline = []
    for segment in segments:
        pipeline.append(segment)
        if segment.after != "|":
            yield pipeline, segment.after
            pipeline = []


def _is_local_path_operand(token):
    return bool(token and token != "-" and ":" not in token and not token.startswith("//"))


def _directory_operand(body, cwd):
    if body[:1] == ("--",):
        body = body[1:]
    if (len(body) != 1 or not _is_local_path_operand(body[0])
            or body[0].startswith(("-", "+"))):
        raise ValueError("not a literal directory change")
    return _source_directory(cwd / body[0])


def _source_directory(original):
    target = original.resolve(strict=True)
    if not target.is_dir():
        raise ValueError("not a directory")
    if _path_has_config_component(str(original)) or _path_has_config_component(str(target)):
        raise ValueError("config directory")
    return target


_DECIMAL = re.compile(r"[0-9]+")
_INTEGER = re.compile(r"[+-]?[0-9]+")
_DURATION = re.compile(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)[smhd]?")
_USER_GROUP = re.compile(r"(?:[A-Za-z_][A-Za-z0-9_.-]*|#[0-9]+|[0-9]+)")
_LOCALE_VARIABLE = re.compile(r"(?:LANG|LANGUAGE|LC_[A-Z_]+)=.*")


def _program(token):
    if not _is_local_path_operand(token) or token.endswith("/") or isinstance(token, _RawInclude):
        raise ValueError("not a local executable")
    return Path(token).name


def _option(argv, pos, flags, valued):
    """Consume one long option or short cluster, plus any separate value."""
    token = argv[pos]
    pos += 1
    options = []
    if token.startswith("--"):
        flag, equals, value = token.partition("=")
        if not equals and flag in flags:
            return pos, [(flag, None)]
        if flag not in valued:
            raise ValueError("unknown long option")
        if not equals:
            value = argv[pos]
            pos += 1
        return pos, [(flag, value)]
    for offset, char in enumerate(token[1:], 2):
        flag = "-" + char
        if flag in valued:
            value = token[offset:]
            if not value:
                value = argv[pos]
                pos += 1
            options.append((flag, value))
            break
        if flag not in flags:
            raise ValueError("unknown short option")
        options.append((flag, None))
    return pos, options


def _short(chars):
    return {"-" + char for char in chars}


# These options apply only to the wrapper, never to the wrapped command.
_WRAPPERS = {
    "env": (set(), {"-C": None, "--chdir": None}),
    "timeout": ({"--foreground", "--preserve-status"}, {
        "-k": _DURATION, "--kill-after": _DURATION, "-s": _USER_GROUP, "--signal": _USER_GROUP,
    }),
    "sudo": (set(), {"-u": _USER_GROUP, "--user": _USER_GROUP, "-g": _USER_GROUP, "--group": _USER_GROUP}),
    "nice": (set(), {"-n": _INTEGER, "--adjustment": _INTEGER}),
    "ionice": (set(), {"-c": re.compile(r"[0-3]"), "--class": re.compile(r"[0-3]"),
                       "-n": re.compile(r"[0-7]"), "--classdata": re.compile(r"[0-7]")}),
    "time": ({"-p"}, {}),
    "command": (set(), {}),
    "exec": (set(), {}),
    "nohup": (set(), {}),
    "builtin": (set(), {}),
}
_SHELL_WRAPPERS = {"time", "command", "builtin", "exec"}


def _unwrap(argv, cwd):
    """Return a program, its argv and its segment-local cwd, without PATH lookup."""
    pos = 0
    external = builtin = changes_shell = False
    while True:
        token = argv[pos]
        program = _program(token)
        pos += 1
        if program not in _WRAPPERS:
            if builtin and program not in {"cd", "pushd"}:
                raise ValueError("not an allowlisted builtin")
            if program in {"cd", "pushd"} and (external or changes_shell or token != program):
                raise ValueError("not a foreground shell builtin")
            return program, argv[pos:], cwd
        if builtin or (program in {"command", "builtin", "exec"} and (external or program != token)):
            raise ValueError("not a shell wrapper")
        builtin = program == "builtin"
        changes_shell |= program == "exec"
        external |= program not in _SHELL_WRAPPERS or token != program
        flags, valued = _WRAPPERS[program]
        directory = None
        while pos < len(argv) and argv[pos].startswith("-"):
            if argv[pos] == "--":
                pos += 1
                break
            if argv[pos] == "-":
                raise ValueError("unsupported wrapper option")
            pos, options = _option(argv, pos, flags, valued)
            for flag, value in options:
                if value is None:
                    continue
                validator = valued[flag]
                if isinstance(value, _RawInclude):
                    raise ValueError("pathname expansion in wrapper option")
                if validator is None:
                    if not _is_local_path_operand(value) or value.startswith("-"):
                        raise ValueError("invalid env directory")
                    directory = value
                elif not validator.fullmatch(value):
                    raise ValueError("invalid wrapper option value")
        if directory is not None:
            cwd = _directory_operand((directory,), cwd)
        if program == "env":
            while pos < len(argv) and _LOCALE_VARIABLE.fullmatch(argv[pos]):
                pos += 1
        if program == "timeout":
            if not _DURATION.fullmatch(argv[pos]):
                raise ValueError("invalid timeout duration")
            pos += 1


def _parse_options(argv, flags, valued, *, stop_at_operand=False, line_shorthand=False):
    options, operands = [], []
    pos = 0
    while pos < len(argv):
        token = argv[pos]
        if token == "--":
            operands.extend(argv[pos + 1:])
            break
        if token != "-" and token.startswith("-"):
            if line_shorthand and _DECIMAL.fullmatch(token[1:]):
                options.append(("-n", token[1:]))
                pos += 1
            else:
                pos, parsed = _option(argv, pos, flags, valued)
                options.extend(parsed)
        elif stop_at_operand:
            operands.extend(argv[pos:])
            break
        else:
            operands.append(token)
            pos += 1
    return options, operands


_GREP_FAMILY = {"grep", "egrep", "fgrep"}
_SEARCH_FLAGS = _short("nwiHF") | {
    "--line-number", "--fixed-strings", "--word-regexp", "--ignore-case", "--with-filename",
}
_RECURSIVE = {"-r", "-R", "--recursive"}
_CONTEXT = {"-A", "-B", "-C", "--after-context", "--before-context", "--context"}
_PATTERN = {"-e", "--regexp"}
_SEARCH_OPTIONS = {
    **{name: (_RECURSIVE, {"--include"}) for name in _GREP_FAMILY},
    "rg": (set(), {"-g", "--glob"}),
    "ag": ({"-r", "--recursive"}, set()),
    "ack": ({"-r", "-R", "--recursive"}, set()),
}


def _source_glob(value):
    # Strip leading wildcard syntax for the frozen .env-prefix test as well.
    literal = value.lstrip("*?")
    return (bool(literal) and not value.startswith("!") and _is_simple_filename_glob(value)
            and not _path_has_config_component(literal))


def _terminal_search(program, body, cwd):
    extra_flags, glob_flags = _SEARCH_OPTIONS[program]
    options, operands = _parse_options(body, _SEARCH_FLAGS | extra_flags, _CONTEXT | _PATTERN | glob_flags)
    patterns = []
    recursive = False
    for flag, value in options:
        if isinstance(value, _RawInclude):
            raise ValueError("pathname expansion in option operand")
        if flag in _CONTEXT and not _DECIMAL.fullmatch(value):
            raise ValueError("invalid context count")
        if flag in glob_flags and not _source_glob(value):
            raise ValueError("not a source filter")
        if flag in _PATTERN:
            patterns.append(value)
        recursive |= flag in _RECURSIVE
    if not patterns and operands:
        patterns.append(operands.pop(0))
    if len(patterns) != 1 or not _SYMBOL.fullmatch(patterns[0]) or patterns[0].lower() in _CONFIG_WORDS:
        raise ValueError("not a single source symbol")
    if not operands and program in _GREP_FAMILY and not recursive:
        raise ValueError("implicit stdin")
    return TerminalInspection("search", patterns[0], tuple(_target(p, cwd) for p in (operands or ["."])))


# Script grammars are allowlists: no sed commands or awk actions that open
# files, run commands, load code or redirect output can match these forms.
_SED_PRINT = re.compile(r"[ \t]*(?:(?:[0-9]+|\$)(?:,(?:[0-9]+|\$))?)?[pq][ \t]*")
_AWK_PRINT = re.compile(
    r"\s*(?:(?:NR|FNR)\s*(?:<=|>=|==|!=|<|>)\s*[0-9]+\s*)?"
    r"\{\s*print(?:[ \t]+(?:\$[0-9]+|NR|FNR|NF)(?:\s*,\s*(?:\$[0-9]+|NR|FNR|NF))*)?\s*;?\s*\}\s*"
)
_LINE_RANGE = re.compile(r"(?:[0-9]+(?::[0-9]*)?|:[0-9]+)")
_READER_OPTIONS = {
    "cat": (_short("nb") | {"--number", "--number-nonblank"}, {}),
    "head": (set(), {"-n": _DECIMAL, "--lines": _DECIMAL, "-c": _DECIMAL, "--bytes": _DECIMAL}),
    "tail": (set(), {"-n": _DECIMAL, "--lines": _DECIMAL, "-c": _DECIMAL, "--bytes": _DECIMAL}),
    "sed": ({"-n", "--quiet", "--silent"}, {"-e": _SED_PRINT, "--expression": _SED_PRINT}),
    "awk": (set(), {"-F": re.compile(r"[^\x00\n]+")}),
    "less": (_short("NS"), {}),
    "more": (_short("ds"), {}),
    "bat": ({"-n", "--number"}, {"--line-range": _LINE_RANGE, "-r": _LINE_RANGE}),
    "nl": (set(), {"-b": re.compile(r"[atn]"), "-n": re.compile(r"(?:ln|rn|rz)"), "-w": _DECIMAL}),
    "wc": (_short("lwmcL") | {"--lines", "--words", "--bytes", "--chars", "--max-line-length"}, {}),
}
_STDIN_FILTERS = {"head", "tail", "wc", "cat", "sed", "awk"}


def _reader_operands(program, body):
    flags, valued = _READER_OPTIONS[program]
    options, operands = _parse_options(body, flags, valued, stop_at_operand=True,
                                       line_shorthand=program in {"head", "tail"})
    for flag, value in options:
        if isinstance(value, _RawInclude) or (value is not None and not valued[flag].fullmatch(value)):
            raise ValueError("invalid reader option value")
    if program == "sed" and not any(flag in {"-e", "--expression"} for flag, _ in options):
        if not operands or not _SED_PRINT.fullmatch(operands.pop(0)):
            raise ValueError("unsupported sed script")
    if program == "awk" and (not operands or not _AWK_PRINT.fullmatch(operands.pop(0))):
        raise ValueError("unsupported awk script")
    # A dash/plus-prefixed word after a positional may still be interpreted as
    # an option (or an awk variable assignment); require explicit ./path there.
    if any(p.startswith(("-", "+")) or (program == "awk" and "=" in p) for p in operands):
        raise ValueError("ambiguous reader operand")
    return operands


def _target(operand, cwd):
    original = cwd / operand
    if (not _is_local_path_operand(operand) or _path_has_config_component(str(original))
            or isinstance(operand, _RawInclude)):
        raise ValueError("not a source target")
    path = original.resolve(strict=True)
    if _path_has_config_component(str(path)) or not (path.is_file() or path.is_dir()):
        raise ValueError("not a source target")
    return path


def _run_pipeline(pipeline, cwd, asynchronous):
    first = pipeline[0]
    for stage in pipeline[1:]:
        filter_name, filter_body, _ = _unwrap(stage.argv, cwd)
        if (stage.heredoc or filter_name not in _STDIN_FILTERS
                or _reader_operands(filter_name, filter_body)):
            raise ValueError("not a stdin-only filter")
    program, body, local = _unwrap(first.argv, cwd)
    if program in {"cd", "pushd"}:
        if first.heredoc or len(pipeline) != 1:
            raise ValueError("unsupported directory change")
        return _directory_operand(body, cwd), True, None
    if program in {"echo", "printf"}:
        if any(isinstance(p, _RawInclude) for p in body) or (
            program == "printf" and any(p.startswith("-v") for p in body)
        ):
            raise ValueError("unsupported neutral command")
        return cwd, None, None
    if program == "cat" and first.heredoc and not _reader_operands(program, body):
        return cwd, None, None
    if first.heredoc:
        raise ValueError("unsupported heredoc recipient")
    if program in _SEARCH_OPTIONS:
        candidate = _terminal_search(program, body, local)
    elif program in _READER_OPTIONS and program != "wc":
        operands = _reader_operands(program, body)
        anchors = tuple(_target(p, local) for p in operands)
        if not anchors or not all(path.is_file() for path in anchors):
            raise ValueError("not a regular file read")
        candidate = TerminalInspection("read", None, anchors)
    else:
        raise ValueError("unsupported command")
    return cwd, None, None if asynchronous else candidate


def _and_or_lists(segments):
    chain = []
    for pipeline, after in _pipelines(segments):
        chain.append((pipeline, after))
        if after not in {"&&", "||"}:
            yield chain, after == "&"
            chain = []


def _scan_candidates(segments, cwd):
    """Track success and failure cwd separately through each AND-OR list."""
    for chain, asynchronous in _and_or_lists(segments):
        success, failure = {cwd}, set()
        before = "&&"
        for pipeline, after in chain:
            active = success if before == "&&" else failure
            if active:
                if len(active) != 1:
                    raise ValueError("ambiguous working directory")
                new, status, candidate = _run_pipeline(pipeline, next(iter(active)), asynchronous)
                if before == "&&":
                    success = set()
                else:
                    failure = set()
                if status is not False:
                    success.add(new)
                if status is not True:
                    failure.add(new)
                if candidate is not None:
                    yield candidate
            before = after
        if not asynchronous:
            joined = success | failure
            if len(joined) != 1:
                raise ValueError("ambiguous working directory")
            cwd = next(iter(joined))


def inspect_terminal_call(args, *, environ, getcwd) -> Optional[TerminalInspection]:
    """Inspect a static foreground terminal call; no index lookup is needed.

    Prefer the first symbol to any plain read, retaining all canonical target
    anchors in source order for callers that need to check repository scope.
    """
    if not isinstance(args, Mapping) or args.get("background"):
        return None
    command = args.get("command")
    if not isinstance(command, str):
        return None
    try:
        if (len(command) > _MAX_COMMAND_BYTES or len(command.encode("utf-8")) > _MAX_COMMAND_BYTES
                or "\0" in command):
            return None
        segments = _scan_segments(command)
        cwd = _terminal_workdir(args, environ, getcwd)

        anchors = []
        symbol = None
        for candidate in _scan_candidates(segments, cwd):
            anchors.extend(candidate.anchors)
            if symbol is None:
                symbol = candidate.symbol
        if anchors:
            return TerminalInspection("read" if symbol is None else "search", symbol, tuple(anchors))
    except (ValueError, IndexError, TypeError, OSError, RuntimeError):
        return None
    return None


def _classify_terminal(args, *, environ, getcwd, indexed_repo):
    candidate = inspect_terminal_call(args, environ=environ, getcwd=getcwd)
    if candidate is None or candidate.symbol is None:
        return None
    roots = {_canonical_repo(anchor, indexed_repo) for anchor in candidate.anchors}
    if len(roots) == 1:
        root = roots.pop()
        if root is not None:
            return SearchIntent(candidate.symbol, root)
    return None


def _terminal_workdir(args, environ, getcwd):
    raw = args.get("workdir")
    override = Path(raw).expanduser() if raw else Path(".")
    if override.is_absolute():
        return _source_directory(override)
    base = environ.get("TERMINAL_CWD") if hasattr(environ, "get") else None
    workdir = Path(base).expanduser() if base else Path(getcwd())
    if not workdir.is_absolute():
        workdir = Path(getcwd()) / workdir
    return _source_directory(workdir / override)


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
