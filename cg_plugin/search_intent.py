"""Inspect static terminal calls and classify conservative symbol lookups.

The classifier inspects only the tool name, its arguments and the process
environment. It never executes the search command, examines result metadata,
or consults index contents. It returns an immutable ``SearchIntent`` or
``None`` for anything that is not a confident symbol search (one identifier or
an alternation of identifiers) inside an indexed repo.

Re-exported here for dependency injection: ``find_indexed_repo``.
"""

import os
import re
import stat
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


# Models batch symbol lookups into one regex alternation (`a|b|c`). Each
# alternative must name an identifier, optionally member-qualified by literal
# dots (`API.PRODUCT`, `.poll`), with an optional literal call suffix `(` or
# `()` and optional `\b` boundaries. Any other syntax in any alternative makes
# the whole pattern a text search.
_QUALIFIED_NAME = re.compile(r"\.?((?:[A-Za-z_][A-Za-z0-9_]*\.)*[A-Za-z_][A-Za-z0-9_]*)(?:\(\)?)?")
_WORD_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_")
_BOUNDARY = object()
_ALTERNATION = object()
# Escapes that stand for a literal, a word boundary or (GNU basic regex) the
# alternation operator; classes, groups, anchors and back-references do not.
_REGEX_ESCAPES = {
    "basic": {"b": _BOUNDARY, ".": ".", "|": _ALTERNATION},
    "extended": {"b": _BOUNDARY, ".": ".", "(": "(", ")": ")"},
}
# Basic regex parentheses are literal; extended ones open a group.
_REGEX_LITERALS = {"basic": frozenset("()"), "extended": frozenset()}


def _regex_alternatives(pattern, dialect):
    """Split ``pattern`` on its dialect's alternation, or None for other syntax."""
    escapes = _REGEX_ESCAPES[dialect]
    alternatives, current = [], []
    pos = 0
    while pos < len(pattern):
        char = pattern[pos]
        pos += 1
        if char == "\\":
            token = escapes.get(pattern[pos]) if pos < len(pattern) else None
            pos += 1
            if token is None:
                return None
        elif char == "|" and dialect == "extended":
            token = _ALTERNATION
        elif char in _WORD_CHARS or char in _REGEX_LITERALS[dialect]:
            token = char
        else:
            return None
        if token is _ALTERNATION:
            alternatives.append(current)
            current = []
        else:
            current.append(token)
    alternatives.append(current)
    return alternatives


def _alternative_names(tokens):
    """The dotted name parts one alternative looks up, or None."""
    if tokens[:1] == [_BOUNDARY]:
        tokens = tokens[1:]
    if tokens[-1:] == [_BOUNDARY]:
        tokens = tokens[:-1]
    if any(token is _BOUNDARY for token in tokens):
        return None
    match = _QUALIFIED_NAME.fullmatch("".join(tokens))
    return match.group(1).split(".") if match else None


def _pattern_symbol(pattern, dialect):
    """The first symbol ``pattern`` looks up, or None for a text search.

    ``dialect`` is ``basic`` (grep), ``extended`` (egrep, grep -E, rg, ag, ack,
    search_files) or ``fixed`` (-F, fgrep: a plain identifier only). A config
    word in any looked-up name raises ValueError: that search is after
    configuration, not code. Filename clues are not applied here: an escaped
    dot is member qualification, judged name by name.
    """
    if dialect == "fixed":
        names = [[pattern]] if _SYMBOL.fullmatch(pattern) else []
    else:
        names = [_alternative_names(tokens) for tokens in _regex_alternatives(pattern, dialect) or []]
        if not all(names):
            return None
    if not names:
        return None
    if any(part.lower() in _CONFIG_WORDS for name in names for part in name):
        raise ValueError("config word in search pattern")
    return names[0][-1]


def _search_files_parse(args):
    """Classify a ``search_files`` content regex once, for every caller.

    Returns the routed symbol or None for a text search, and raises
    ValueError when a looked-up name is a config word.
    """
    pattern = args.get("pattern")
    if isinstance(pattern, str) and args.get("target", "content") == "content":
        return _pattern_symbol(pattern, "extended")
    return None


def _routes_symbol(args):
    return args.get("output_mode", "content") in ("content", None)


def _search_files_symbol(args):
    """The routed symbol, or None; ValueError for a config veto."""
    symbol = _search_files_parse(args)
    return symbol if _routes_symbol(args) else None


def _search_files_path(args):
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

    return raw_path


def _classify_search_files(args, *, environ, getcwd, indexed_repo):
    """Return a SearchIntent for a conservative search_files symbol lookup."""
    if not isinstance(args, Mapping):
        return None
    try:
        symbol = _search_files_symbol(args)
    except ValueError:
        return None  # a config word vetoes the call
    raw_path = _search_files_path(args)
    if symbol is None or raw_path is None:
        return None
    anchor = _resolve_anchor(raw_path, environ, getcwd)
    if anchor is None:
        return None
    repo = _canonical_repo(anchor, indexed_repo)
    if repo is None:
        return None
    return SearchIntent(symbol, repo)


def inspect_search_files_call(args, *, environ, getcwd, check_target):
    """Return the existing source anchor and optional symbol for a safe search."""
    if not isinstance(args, Mapping):
        return None
    pattern = args.get("pattern")
    target = args.get("target", "content")
    if (not isinstance(pattern, str) or not pattern.strip() or "\0" in pattern
            or target not in ("content", "files")
            or args.get("output_mode") not in (None, "content", "files_only", "count")):
        return None
    try:
        symbol = _search_files_parse(args)
    except ValueError:
        return None  # a config word vetoes the call, as on the terminal path
    # A parsed identifier alternation was checked name by name in every mode;
    # only a text pattern keeps the whole-pattern config and filename checks.
    if symbol is None and (pattern.strip().lower() in _CONFIG_WORDS
                           or _is_config_text_name(pattern.strip())):
        return None
    if target == "files" and (not _is_simple_filename_glob(pattern)
                              or _path_has_config_component(pattern)):
        return None
    raw_path = _search_files_path(args)
    file_glob = args.get("file_glob")
    if (raw_path is None or "\0" in raw_path
            or file_glob and ("\0" in file_glob or file_glob.lower() in _CONFIG_WORDS
                              or _path_has_config_component(file_glob))):
        return None
    anchor = _resolve_anchor(raw_path, environ, getcwd, check_target=check_target)
    return anchor, symbol if _routes_symbol(args) else None


def _resolve_anchor(path_text, environ, getcwd, *, check_target=None) -> Optional[Path]:
    operand = os.path.expanduser(path_text)
    base = environ.get("TERMINAL_CWD") if hasattr(environ, "get") else None
    if check_target is not None:
        if not os.path.isabs(operand):
            workdir = os.path.expanduser(base) if base else getcwd()
            if not os.path.isabs(workdir):
                workdir = os.path.join(getcwd(), workdir)
            operand = os.path.join(workdir, operand or ".")
        return resolve_source_target(operand, check_target=check_target)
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


def _check_heredoc_expansions(line):
    pos = 0
    while pos < len(line):
        char = line[pos]
        pos += 1
        if char in "$`":
            raise ValueError("active heredoc expansion")
        if char == "\\" and pos < len(line) and line[pos] in "\\$`":
            pos += 1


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
        if not quoted:
            _check_heredoc_expansions(logical)
        parts.clear()
    raise ValueError("unterminated heredoc")


def _scan_segments(text, home=None):
    """Separate syntactic operators before quote removal loses that distinction.

    An unquoted word-leading ``~`` or ``~/`` expands to ``home``, as Bash would.
    """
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
            if ch == "~" and awaiting is None and not started:
                # Only a bare `~` or a `~/` prefix; `~user`, `~+`, `~-` and a
                # quoted suffix select other directories. Bash joins line
                # continuations before it reads the prefix.
                peek = pos
                while text.startswith("\\\n", peek):
                    peek += 2
                if peek < len(text) and text[peek] not in "/ \t\n;|&<>":
                    raise ValueError("unsupported tilde prefix")
                # Only a canonical HOME expands, verbatim: absolute, already
                # normalized, not '/' and without a leading '//'. Any other
                # spelling makes Bash name a path that normalizing would change
                # (`h/` keeps `file/`, `//h` is a remote-style operand).
                if not (isinstance(home, str) and os.path.isabs(home) and home != "/"
                        and not home.startswith("//") and "\0" not in home
                        and os.path.normpath(home) == home):
                    raise ValueError("tilde without a canonical HOME")
                started = True
                word.extend(home)
                continue
            if ch in "()" or (awaiting is None and ch in "$`{}\r"):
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


def _directory_operand(body, cdpath):
    if body[:1] == ("--",):
        body = body[1:]
    if (len(body) != 1 or not _is_local_path_operand(body[0])
            or body[0].startswith(("-", "+")) or isinstance(body[0], _RawInclude)
            or _path_has_config_component(body[0])):
        raise ValueError("not a literal directory change")
    operand = body[0]
    if cdpath and operand.split("/", 1)[0] not in {"", ".", ".."}:
        raise ValueError("directory change depends on CDPATH")
    return operand


class _Cwd(NamedTuple):
    logical: Path
    physical: Path


def _source_directory(original):
    # Stat the raw spelling before pathlib can discard '/.' or a trailing '/'.
    if not stat.S_ISDIR(os.stat(original).st_mode):
        raise NotADirectoryError(original)
    logical = Path(original)
    physical = logical.resolve(strict=True)
    if _path_has_config_component(original) or _path_has_config_component(str(physical)):
        raise ValueError("config directory")
    return _Cwd(physical if ".." in logical.parts else logical, physical)


def _change_directory(cwd, operand):
    """Model logical cd: verify a component before stepping back over it."""
    logical = Path("/") if operand.startswith("/") else cwd.logical
    for part in operand.split("/"):
        if part == "..":
            logical = logical.parent
        elif part and part != ".":
            logical /= part
            _source_directory(str(logical))
    return _source_directory(str(logical))


_DECIMAL = re.compile(r"[0-9]+")
_INTEGER = re.compile(r"[+-]?[0-9]+")
_DURATION = re.compile(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)[smhd]?")
_USER_GROUP = re.compile(r"(?:[A-Za-z_][A-Za-z0-9_.-]*|#[0-9]+|[0-9]+)")
_SIGNAL = re.compile(r"(?:[0-9]+|(?:SIG)?(?:TERM|KILL|HUP|INT|QUIT|USR1|USR2))")
_LOCALE_VARIABLE = re.compile(r"(?:LANG|LANGUAGE|LC_[A-Z_]+)=.*")


def _program(token):
    if not _is_local_path_operand(token) or "/" in token or isinstance(token, _RawInclude):
        raise ValueError("not a bare command name")
    return token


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
        "-k": _DURATION, "--kill-after": _DURATION, "-s": _SIGNAL, "--signal": _SIGNAL,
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


def _unwrap(argv):
    """Parse wrappers without resolving their cwd operands or consulting PATH."""
    pos = 0
    directories = []
    external = builtin = changes_shell = False
    while True:
        token = argv[pos]
        program = _program(token)
        pos += 1
        if program not in _WRAPPERS:
            if builtin and program not in {"cd", "pushd"}:
                raise ValueError("not an allowlisted builtin")
            if program in {"cd", "pushd"} and (external or changes_shell):
                raise ValueError("not a foreground shell builtin")
            return program, argv[pos:], directories, changes_shell
        if builtin or (program in {"command", "builtin", "exec"} and (external or changes_shell)):
            raise ValueError("not a shell wrapper")
        builtin = program == "builtin"
        changes_shell |= program == "exec"
        external |= program not in _SHELL_WRAPPERS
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
                    directory = _directory_operand((value,), False)
                elif not validator.fullmatch(value):
                    raise ValueError("invalid wrapper option value")
        if directory is not None:
            directories.append(directory)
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
_EXTENDED = {"-E", "--extended-regexp"}
_FIXED = {"-F", "--fixed-strings"}
_CONTEXT = {"-A", "-B", "-C", "--after-context", "--before-context", "--context"}
_PATTERN = {"-e", "--regexp"}
_SEARCH_OPTIONS = {
    **{name: (_RECURSIVE | _EXTENDED, {"--include"}) for name in _GREP_FAMILY},
    "rg": (set(), {"-g", "--glob"}),
    "ag": ({"-r", "--recursive"}, set()),
    "ack": ({"-r", "-R", "--recursive"}, set()),
}


_SOURCE_GLOB = re.compile(r"(?:\*\.[A-Za-z0-9]+|[A-Za-z0-9_][A-Za-z0-9_.-]*)")


def _source_glob(value):
    # Support literal filenames and broad, literal-extension selectors only.
    # No character classes, partial-stem wildcards, or glob dialect extensions.
    return (bool(_SOURCE_GLOB.fullmatch(value)) and value.lower() not in _CONFIG_WORDS
            and not _path_has_config_component(value))


def _search_operands(program, body):
    extra_flags, glob_flags = _SEARCH_OPTIONS[program]
    options, operands = _parse_options(body, _SEARCH_FLAGS | extra_flags, _CONTEXT | _PATTERN | glob_flags)
    patterns = []
    flags = set()
    for flag, value in options:
        if isinstance(value, _RawInclude):
            raise ValueError("pathname expansion in option operand")
        if flag in _CONTEXT and not _DECIMAL.fullmatch(value):
            raise ValueError("invalid context count")
        if flag in glob_flags and not _source_glob(value):
            raise ValueError("not a source filter")
        if flag in _PATTERN:
            patterns.append(value)
        flags.add(flag)
    if not patterns and operands:
        patterns.append(operands.pop(0))
    if not patterns or any(isinstance(pattern, _RawInclude) for pattern in patterns):
        raise ValueError("no literal search pattern")
    if not operands and program in _GREP_FAMILY and not flags & _RECURSIVE:
        raise ValueError("implicit stdin")
    # GNU grep exits 2 on two matchers (-E with -F, egrep -F, fgrep -E).
    matchers = {program} & {"egrep", "fgrep"}
    if flags & _EXTENDED:
        matchers.add("egrep")
    if flags & _FIXED:
        matchers.add("fgrep")
    if program in _GREP_FAMILY and len(matchers) > 1:
        raise ValueError("conflicting matchers")
    if program == "fgrep" or flags & _FIXED:
        dialect = "fixed"
    elif program == "grep" and not flags & _EXTENDED:
        dialect = "basic"
    else:
        dialect = "extended"
    # Every pattern is checked for config words; only a lone one is a lookup.
    symbols = [_pattern_symbol(pattern, dialect) for pattern in patterns]
    return (symbols[0] if len(symbols) == 1 else None), operands or ["."]


# Script grammars are allowlists: no sed commands or awk actions that open
# files, run commands, load code or redirect output can match these forms.
_SED_PRINT = re.compile(r"[ \t]*(?:(?:[0-9]+|\$)(?:,(?:[0-9]+|\$))?)?[pq][ \t]*")
_AWK_SPACE = " \t\r\n"
_AWK_CONDITION = re.compile(r"(?:NR|FNR)[ \t\r\n]*(?:<=|>=|==|!=|<|>)[ \t\r\n]*[0-9]+")
_AWK_FIELD = re.compile(r"\$[0-9]+|NR|FNR|NF")


def _awk_print(script):
    condition, opening, action = script.strip(_AWK_SPACE).partition("{")
    condition = condition.strip(_AWK_SPACE)
    if not opening or (condition and not _AWK_CONDITION.fullmatch(condition)):
        return False
    action, closing, trailing = action.partition("}")
    action = action.lstrip(_AWK_SPACE)
    if not closing or trailing or not action.startswith("print"):
        return False
    args = action[5:].rstrip(_AWK_SPACE)
    if args.endswith(";"):
        args = args[:-1].rstrip(_AWK_SPACE)
    if not args:
        return True
    first, *rest = args.split(",")
    return (args[0] in " \t" and bool(_AWK_FIELD.fullmatch(first.lstrip(" \t").rstrip(_AWK_SPACE)))
            and all(_AWK_FIELD.fullmatch(field.strip(_AWK_SPACE)) for field in rest))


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


def _reader_operands(program, body, *, stdin_filter=False):
    flags, valued = _READER_OPTIONS[program]
    options, operands = _parse_options(body, flags, valued, stop_at_operand=True,
                                       line_shorthand=program in {"head", "tail"})
    for flag, value in options:
        if isinstance(value, _RawInclude) or (value is not None and not valued[flag].fullmatch(value)):
            raise ValueError("invalid reader option value")
    if program == "sed" and not any(flag in {"-e", "--expression"} for flag, _ in options):
        if not operands or not _SED_PRINT.fullmatch(operands.pop(0)):
            raise ValueError("unsupported sed script")
    if program == "awk" and (not operands or not _awk_print(operands.pop(0))):
        raise ValueError("unsupported awk script")
    if stdin_filter and operands == ["-"]:
        return []
    # A dash/plus-prefixed word after a positional may still be interpreted as
    # an option (or an awk variable assignment); require explicit ./path there.
    if any(p.startswith(("-", "+")) or (program == "awk" and "=" in p) for p in operands):
        raise ValueError("ambiguous reader operand")
    return operands


def _check_target_operand(operand):
    if (not _is_local_path_operand(operand) or isinstance(operand, _RawInclude)
            or _path_has_config_component(operand)):
        raise ValueError("not a source target")


def _physical_operand(cwd, operand):
    if not operand.startswith("/") and ".." in operand.split("/"):
        for prefix in (cwd.logical, *cwd.logical.parents):
            if prefix.is_symlink() and prefix.parent.resolve(strict=True) != prefix.resolve(strict=True).parent:
                raise ValueError("ambiguous parent traversal from a symlink cwd")
    return os.path.join(cwd.physical, operand)


def resolve_source_target(original, *, file_only=False, check_target=None):
    """Verify the spelling before resolving, without guessing from missing paths."""
    if _path_has_config_component(original):
        raise ValueError("not a source target")
    mode = os.stat(original).st_mode
    path = Path(original).resolve(strict=True)
    if (_path_has_config_component(str(path))
            or not (stat.S_ISREG(mode) or (not file_only and stat.S_ISDIR(mode)))):
        raise ValueError("not a source target")
    if check_target is not None:
        check_target(original, path)
    return path


def _target(operand, cwd, kind, check_target):
    original = _physical_operand(cwd, operand)
    if check_target is not None:
        # The policy needs the spelling as well as the resolved path.
        original = os.path.join(cwd.logical, operand)
    return resolve_source_target(original, file_only=(kind == "read"), check_target=check_target)


_PRINTF_CONVERSION = re.compile(r"%(?:%|[-+ #0]*(?:[1-9][0-9]*)?(?:\.[0-9]+)?[bcsdiouxXeEfFgGaAq])")


def _check_neutral(program, body):
    if any(isinstance(p, _RawInclude) for p in body):
        raise ValueError("pathname expansion in neutral command")
    if program == "printf":
        if body[:1] == ("--",):
            body = body[1:]
        if not body or body[0].startswith("-"):
            raise ValueError("not a static printf format")
        fmt = body[0]
        pos = fmt.find("%")
        while pos >= 0:
            conversion = _PRINTF_CONVERSION.match(fmt, pos)
            if conversion is None:
                raise ValueError("unsupported printf conversion")
            pos = fmt.find("%", conversion.end())


class _Pipeline(NamedTuple):
    kind: str
    symbol: Optional[str]
    operands: list[str]
    directories: list[list[str]]
    replaces_shell: bool


def _validate_pipeline(pipeline, cdpath):
    """Validate all stages once, without looking at the filesystem."""
    first = pipeline[0]
    program, body, local, changes_shell = _unwrap(first.argv)
    directories = [local]
    for stage in pipeline[1:]:
        filter_name, filter_body, filter_dirs, _ = _unwrap(stage.argv)
        if (stage.heredoc or filter_name not in _STDIN_FILTERS
                or _reader_operands(filter_name, filter_body, stdin_filter=True)):
            raise ValueError("not a stdin-only filter")
        directories.append(filter_dirs)
    replaces_shell = changes_shell and len(pipeline) == 1
    if program in {"cd", "pushd"}:
        if first.heredoc or len(pipeline) != 1:
            raise ValueError("unsupported directory change")
        return _Pipeline("cd", None, [_directory_operand(body, cdpath)], directories, False)
    if program in {"echo", "printf"}:
        _check_neutral(program, body)
        return _Pipeline("neutral", None, [], directories, replaces_shell)
    if first.heredoc and program == "cat" and not _reader_operands(program, body):
        return _Pipeline("neutral", None, [], directories, replaces_shell)
    if first.heredoc:
        raise ValueError("unsupported heredoc recipient")
    if program in _SEARCH_OPTIONS:
        kind = "search"
        symbol, operands = _search_operands(program, body)
        # Any search that is not a symbol lookup skips the whole call, in any
        # leg, reachable or not: its targets would otherwise escape the scope
        # check, and its pattern may hide names the veto never saw.
        if symbol is None:
            raise ValueError("not a symbol search")
    elif program in _READER_OPTIONS and program != "wc":
        kind, symbol = "read", None
        operands = _reader_operands(program, body)
        if not operands:
            raise ValueError("implicit stdin")
    else:
        raise ValueError("unsupported command")
    for operand in operands:
        _check_target_operand(operand)
    return _Pipeline(kind, symbol, operands, directories, replaces_shell)


def _run_pipeline(pipeline, cwd, check_target):
    local = cwd
    for i, directories in enumerate(pipeline.directories):
        stage_cwd = cwd
        for operand in directories:
            stage_cwd = _source_directory(_physical_operand(stage_cwd, operand))
        if i == 0:
            local = stage_cwd
    if pipeline.kind == "cd":
        return _change_directory(cwd, pipeline.operands[0]), True, None
    if pipeline.kind == "neutral":
        return cwd, None, None
    anchors = tuple(_target(p, local, pipeline.kind, check_target) for p in pipeline.operands)
    return cwd, None, TerminalInspection(pipeline.kind, pipeline.symbol, anchors)


def _and_or_lists(segments, cdpath):
    chain = []
    for pipeline, after in _pipelines(segments):
        chain.append((_validate_pipeline(pipeline, cdpath), after))
        if after not in {"&&", "||"}:
            yield chain, after == "&"
            chain = []


def _scan_candidates(chains, cwd, check_target):
    """Track success and failure cwd separately through each AND-OR list."""
    for chain, asynchronous in chains:
        if cwd is None:
            break  # All remaining lists were validated but cannot run.
        success, failure = {cwd}, set()
        before = "&&"
        for pipeline, after in chain:
            active = success if before == "&&" else failure
            if active:
                if len(active) != 1:
                    raise ValueError("ambiguous working directory")
                new, status, candidate = _run_pipeline(pipeline, next(iter(active)), check_target)
                if before == "&&":
                    success = set()
                else:
                    failure = set()
                # exec ends the active leg, not other paths that bypassed it.
                # An async list's state is discarded at the list boundary.
                if not pipeline.replaces_shell:
                    if status is not False:
                        success.add(new)
                    if status is not True:
                        failure.add(new)
                if candidate is not None and not asynchronous:
                    yield candidate
            before = after
        if not asynchronous:
            joined = success | failure
            if len(joined) > 1:
                raise ValueError("ambiguous working directory")
            cwd = next(iter(joined), None)


def inspect_terminal_call(args, *, environ, getcwd, check_target=None) -> Optional[TerminalInspection]:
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
        has_get = hasattr(environ, "get")
        segments = _scan_segments(command, home=environ.get("HOME") if has_get else None)
        cdpath = environ.get("CDPATH") if has_get else None
        chains = list(_and_or_lists(segments, cdpath))
        cwd = _terminal_workdir(args, environ, getcwd)

        anchors = []
        symbol = None
        for candidate in _scan_candidates(chains, cwd, check_target):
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
    override = os.path.expanduser(raw) if raw else "."
    if os.path.isabs(override):
        return _source_directory(override)
    base = environ.get("TERMINAL_CWD") if hasattr(environ, "get") else None
    workdir = os.path.expanduser(base) if base else getcwd()
    if not os.path.isabs(workdir):
        workdir = os.path.join(getcwd(), workdir)
    return _source_directory(os.path.join(workdir, override))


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
