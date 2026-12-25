"""Fail-open result advisories and bounded, session/repository-scoped state."""

import json
import logging
import os
import re
import shutil
import threading
from collections import OrderedDict
from collections.abc import Mapping
from pathlib import Path
from typing import Callable, Optional

from .paths import inspect_repo
from .search_intent import (
    inspect_search_files_call,
    inspect_terminal_call,
    resolve_source_target,
)

FIELD = "_codegraph_nudge"
HINT_FIELD = "_codegraph_hint"

_INDEXED_HINT = (
    "# Exploring Codebase (MANDATORY)\n"
    "This repo has a CodeGraph index. **You must** call codegraph (query/explore/callers/callees/impact) "
    "BEFORE search_files, grep or rg for code symbols; text search is for non-code files "
    "(*.md, *.yaml, *.json) or after codegraph returns nothing."
)
_READ_HINT = _INDEXED_HINT + " Use read_file for full-file context."

T1 = (
    "This repo is indexed. **You must** call codegraph (query/explore/callers) BEFORE search_files or grep "
    "for code symbols."
)
T2 = (
    "Still searching by text: **You must** call codegraph (query/explore/callers/callees/impact) BEFORE "
    "search_files or grep for code symbols."
)
T3 = (
    "Stop using search_files or rg for code symbols here: **You must** call codegraph "
    "(query/explore/callers/callees/impact); text search only for *.md, *.yaml, *.json or after "
    "codegraph returns nothing."
)
_TIERS = (T1, T2, T3)

_CAP = 3
CAP_ENV = "CODEGRAPH_NUDGE_CAP"
_DEFAULT_CAPACITY = 1024
_TOMBSTONE_BITS = 65536
_JSON_WHITESPACE = " \t\r\n"


def coerce_cap(value, default=_CAP):
    """Return a non-negative integer cap, or ``default`` for unusable input."""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value if value >= 0 else default
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return int(text)
    return default


def resolve_cap(get_config=None, environ=None):
    """Resolve the symbol-nudge cap: env override, then plugin settings, then default."""
    source = os.environ if environ is None else environ
    raw = source.get(CAP_ENV)
    if isinstance(raw, str) and raw.strip():
        return coerce_cap(raw)
    if raw is not None and not isinstance(raw, str):
        return coerce_cap(raw)
    if callable(get_config):
        try:
            return coerce_cap(get_config("nudge_cap", _CAP))
        except Exception:
            return _CAP
    return _CAP


OBSERVED_STARTUP = "observed_startup"
INDEXED_PASSIVE = "indexed_passive"
UNINDEXED_NOTICE = "unindexed_notice"
# One notice for every profile: init runs through the codegraph tool itself, so a
# profile without a terminal can follow it.
UNINDEXED_NOTICE_TEXT = (
    "This Git repository has no CodeGraph index yet. **You must** call codegraph with "
    "mode=init once, then use codegraph (query/explore/callers/callees/impact) to explore."
)


class AdvisoryState:
    """Bounded once-only memory, shared by prompt and result advisories."""

    def __init__(self, *, capacity=_DEFAULT_CAPACITY, key_hash=hash):
        self._lock = threading.Lock()
        self._capacity = capacity
        self._key_hash = key_hash
        self._buckets = {
            kind: (OrderedDict(), bytearray(_TOMBSTONE_BITS // 8))
            for kind in (OBSERVED_STARTUP, INDEXED_PASSIVE, UNINDEXED_NOTICE)
        }

    def _bit(self, key):
        byte, bit = divmod(self._key_hash(key) % _TOMBSTONE_BITS, 8)
        return byte, 1 << bit

    def _seen(self, kind, key):
        recent, tombstones = self._buckets[kind]
        if key in recent:
            recent.move_to_end(key)
            return True
        byte, mask = self._bit(key)
        return bool(tombstones[byte] & mask)

    def seen(self, kind, key):
        with self._lock:
            return self._seen(kind, key)

    def emit_once(self, kind, key, build, *, unless_seen=None):
        """Atomically build and remember nonempty output. Build must be pure."""
        with self._lock:
            if unless_seen is not None and self._seen(unless_seen, key):
                return None
            if self._seen(kind, key):
                return None
            output = build()
            if not output:
                return None
            recent, tombstones = self._buckets[kind]
            recent[key] = None
            if len(recent) > self._capacity:
                evicted, _ = recent.popitem(last=False)
                byte, mask = self._bit(evicted)
                tombstones[byte] |= mask
            return output


def _metadata(mapping, name):
    return mapping.get(name) if isinstance(mapping, Mapping) else None


def _reject_constants(value):
    """``parse_constant`` callback: reject NaN/Infinity/-Infinity literals."""
    raise ValueError(f"nonstandard JSON constant: {value}")


def _unique_object(pairs):
    obj = {}
    for name, value in pairs:
        if name in obj:
            raise ValueError("duplicate JSON member")
        obj[name] = value
    return obj


def _absolute_directory(value):
    if isinstance(value, (str, Path)) and os.path.isabs(value) and "\0" not in os.fspath(value):
        if os.path.isdir(value):
            return Path(value)
    return None


def _session_directory(context, fallback):
    for value in (_metadata(context.get("session_info"), "cwd"), context.get("cwd")):
        directory = _absolute_directory(value)
        if directory is not None:
            return directory.resolve(strict=True)
    directory = _absolute_directory(fallback())
    return directory.resolve(strict=True) if directory is not None else None


class _RepoProbe:
    """Cache status within this call and reject symlinks that escape a repo."""

    def __init__(self):
        self._statuses = {}

    def status(self, anchor):
        if anchor not in self._statuses:
            self._statuses[anchor] = inspect_repo(anchor)
        return self._statuses[anchor]

    def check_target(self, spelling, resolved):
        path = Path(spelling)
        if path == resolved:
            return
        for prefix in (path, *path.parents):
            if prefix.is_symlink():
                origin = self.status(prefix.parent.resolve(strict=True))
                if origin is not None:
                    target = self.status(resolved)
                    if target is None or origin.root != target.root:
                        raise ValueError("source symlink crosses a repository boundary")


class _Entry:
    """Per ``(session_id, canonical_repo)`` counters."""

    __slots__ = ("total", "streak")

    def __init__(self):
        self.total = 0
        self.streak = 0


class NudgePolicy:
    """Owns a ``threading.Lock`` and ``OrderedDict`` capacity 1,024 of
    ``(session_id, canonical_repo)`` keys.

    Each entry stores total emitted count and streak since last codegraph
    reset. ``maybe_annotate`` returns the annotated string or ``None``.
    """

    def __init__(self, *, classifier: Optional[Callable] = None, which: Callable = shutil.which,
                 logger: Optional[logging.Logger] = None,
                 capacity: int = _DEFAULT_CAPACITY,
                 cap: int = _CAP,
                 key_hash: Callable = hash,
                 advisory_state: Optional[AdvisoryState] = None,
                 native_read_base: Optional[Callable] = None):
        self.classifier = classifier
        self._native_read_base = native_read_base
        self.advisory_state = advisory_state if advisory_state is not None else AdvisoryState()
        self.which = which
        self._logger = logger or logging.getLogger(__name__)
        self._capacity = capacity
        self._cap = coerce_cap(cap)
        self._key_hash = key_hash
        self._lock = threading.Lock()
        self._cache = OrderedDict()
        # Fixed 65,536-bit tombstone bytearray; collisions suppress an advisory.
        self._tombstone = bytearray(_TOMBSTONE_BITS // 8)

    # -- public API --------------------------------------------------------

    def maybe_annotate(self, tool_name, args, result, **context) -> Optional[str]:
        """Return the annotated result string or ``None`` (no change)."""
        # codegraph exact call: reset resident-key streaks only, never total.
        if tool_name == "codegraph":
            session_id = context.get("session_id")
            if isinstance(session_id, str) and session_id:
                self.reset_session(session_id)
            return None

        if tool_name not in ("read_file", "search_files", "terminal"):
            return None
        if not isinstance(result, str) or not result:
            return None

        session_id = context.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            return None

        environ = context.get("environ")
        if environ is None:
            environ = os.environ
        getcwd = context.get("getcwd")
        if getcwd is None:
            getcwd = os.getcwd
        try:
            if tool_name == "read_file":
                return self._native_read(args, result, session_id, context, getcwd)

            validated = self._validate_result(result)
            if validated is None:
                return None

            # Explicitly injected classifiers retain the standalone tier test seam.
            if self.classifier is not None:
                if not self.which("codegraph"):
                    return None
                intent = self.classifier(tool_name, args, environ=environ, getcwd=getcwd)
                if intent is None:
                    return None
                return self._apply_tier(result, validated, session_id, str(intent.repo), context)

            return self._search_or_terminal(tool_name, args, result, validated, session_id,
                                            context, environ, getcwd)
        except Exception:
            return None

    def _native_read(self, args, result, session_id, context, getcwd):
        operand = _metadata(args, "path")
        if (not isinstance(operand, str) or not operand.strip() or "\0" in operand
                or operand.startswith("~")):
            return None
        base = None
        if not os.path.isabs(operand):
            # Only the host adapter may vouch for a relative operand's base.
            if self._native_read_base is None:
                return None
            base = _absolute_directory(self._native_read_base(context))
            if base is None:
                return None
            operand = os.path.join(base, operand)
        validated = self._validate_result(result)
        if validated is None:
            return None
        parsed, _ = validated
        if (not isinstance(parsed.get("content"), str) or parsed.get("exit_code", 0) != 0
                or not self.which("codegraph")):
            return None
        probe = _RepoProbe()
        anchor = resolve_source_target(operand, file_only=True, check_target=probe.check_target)
        status = probe.status(anchor)
        if status is None or not status.indexed:
            return None
        cwd = _session_directory(context, getcwd if base is None else lambda: base)
        if status.root == cwd:
            return None
        key = (session_id, str(status.root))
        return self._emit_hint(INDEXED_PASSIVE, key, result, validated, _INDEXED_HINT,
                               unless_seen=OBSERVED_STARTUP)

    def _search_or_terminal(self, tool_name, args, result, validated, session_id,
                            context, environ, getcwd):
        probe = _RepoProbe()
        shell_read = False
        if tool_name == "terminal":
            candidate = inspect_terminal_call(args, environ=environ, getcwd=getcwd,
                                              check_target=probe.check_target)
            if candidate is None:
                return None
            anchors, symbol = candidate.anchors, candidate.symbol
            shell_read = candidate.kind == "read"
            if shell_read and validated[0].get("exit_code", 0) != 0:
                return None
        else:
            candidate = inspect_search_files_call(args, environ=environ, getcwd=getcwd,
                                                  check_target=probe.check_target)
            if candidate is None:
                return None
            anchor, symbol = candidate
            anchors = (anchor,)

        status = probe.status(anchors[0])
        if status is None or any(probe.status(anchor) != status for anchor in anchors[1:]):
            return None
        repo_key = str(status.root)
        key = (session_id, repo_key)
        if not status.indexed:
            return self._emit_hint(UNINDEXED_NOTICE, key, result, validated, UNINDEXED_NOTICE_TEXT)
        if not self.which("codegraph"):
            return None

        def ambient_directory():
            terminal_cwd = environ.get("TERMINAL_CWD")
            if not terminal_cwd:
                return getcwd()
            path = os.path.expanduser(terminal_cwd)
            return path if os.path.isabs(path) else os.path.join(getcwd(), path)

        if shell_read or status.root != _session_directory(context, ambient_directory):
            replacement = self._emit_hint(
                INDEXED_PASSIVE, key, result, validated, _READ_HINT if shell_read else _INDEXED_HINT,
                unless_seen=None if shell_read else OBSERVED_STARTUP,
            )
            if replacement is not None:
                return replacement
        if symbol is not None:
            return self._apply_tier(result, validated, session_id, repo_key, context)
        return None

    def _emit_hint(self, kind, key, result, validated, note, *, unless_seen=None):
        return self.advisory_state.emit_once(
            kind, key, lambda: self._insert_member(result, validated, note, HINT_FIELD),
            unless_seen=unless_seen,
        )

    def _apply_tier(self, result, validated, session_id, repo_key, context):
        cache_key = (session_id, repo_key)
        # Tier selection + cap under the lock.
        with self._lock:
            entry = self._cache.get(cache_key)
            if entry is None:
                # Cache miss: check the tombstone for this key's slot.
                slot = self._key_hash(cache_key) % _TOMBSTONE_BITS
                if self._tombstone[slot // 8] & (1 << (slot % 8)):
                    # Advisory suppression: this slot was marked by an evicted
                    # capped key; do not over-nudge. A collision only skips an
                    # advisory, never creates a false negative within process.
                    return None
                entry = _Entry()
                self._cache[cache_key] = entry
                self._cache.move_to_end(cache_key)
            else:
                self._cache.move_to_end(cache_key)

            if entry.total >= self._cap:
                return None
            streak_index = entry.streak
            if streak_index >= len(_TIERS):
                streak_index = len(_TIERS) - 1
            note = _TIERS[streak_index]
            tier = streak_index + 1

            # Construct the annotated JSON. Increment counters only after
            # construction succeeds.
            replacement = self._insert_member(result, validated, note)
            if replacement is None:
                return None
            entry.total += 1
            entry.streak += 1

            # Evict LRU beyond capacity and mark the evicted key's slot.
            while len(self._cache) > self._capacity:
                evicted_key, _evicted = self._cache.popitem(last=False)
                slot = self._key_hash(evicted_key) % _TOMBSTONE_BITS
                self._tombstone[slot // 8] |= 1 << (slot % 8)

        # Emit exactly one INFO nudge_fired event with correlation fields.
        tool_call_id = context.get("tool_call_id")
        extra = {
            "event": "nudge_fired",
            "repo": repo_key,
            "tier": tier,
            "session_id": session_id,
        }
        if tool_call_id is not None:
            extra["tool_call_id"] = tool_call_id
        msg = (f"nudge_fired repo={repo_key} tier={tier} "
               f"session_id={session_id}")
        if tool_call_id is not None:
            msg += f" tool_call_id={tool_call_id}"
        self._logger.info(msg, extra=extra)
        return replacement

    # -- reset -------------------------------------------------------------

    def reset_session(self, session_id: str) -> None:
        """Zero streak of resident keys for this session, never total.

        Resident keys are ``(session_id, repo)`` entries currently in the
        cache matching this session. Total counters (the lifetime cap) are
        preserved.
        """
        with self._lock:
            for key, entry in self._cache.items():
                if key[0] == session_id:
                    entry.streak = 0

    # -- helpers -----------------------------------------------------------

    def _validate_result(self, result: str) -> Optional[tuple[dict, int]]:
        """Return an eligible JSON object and its absolute closing-brace index."""
        start = len(result) - len(result.lstrip(_JSON_WHITESPACE))
        decoder = json.JSONDecoder(parse_constant=_reject_constants, object_pairs_hook=_unique_object)
        try:
            parsed, end = decoder.raw_decode(result, start)
        except (ValueError, TypeError, RecursionError):
            return None
        close = end - 1
        if not isinstance(parsed, dict) or result[close] != "}":
            return None
        # Only the exact injector header may follow the object; its body is opaque.
        suffix = result[end:]
        if suffix.strip(_JSON_WHITESPACE) and not re.match(
            r"\A[ \t\r\n]*\n\n---\n\nInstructions from:", suffix
        ):
            return None
        if FIELD in parsed or HINT_FIELD in parsed:
            return None
        # Reject recognizable unsuccessful / approval / background responses.
        if parsed.get("error"):
            return None
        if parsed.get("success") is False or parsed.get("ok") is False:
            return None
        for flag in ("approval_required", "blocked", "running"):
            if parsed.get(flag) or parsed.get("status") == flag:
                return None
        exit_code = parsed.get("exit_code")
        if isinstance(exit_code, int) and exit_code not in (0, 1):
            return None
        return parsed, close

    @staticmethod
    def _insert_member(result: str, validated: tuple[dict, int], note: str,
                       field: str = FIELD) -> Optional[str]:
        """Splice an internal field before the brace without reencoding the result."""
        try:
            parsed, close = validated
            member = f"{json.dumps(field)}: {json.dumps(note)}"
            return result[:close] + (", " if parsed else "") + member + result[close:]
        except Exception:
            return None


def make_tool_execution_middleware(policy: Optional[NudgePolicy]):
    """Return a ``tool_execution`` middleware callback.

    The wrapper calls ``next_call(args)`` exactly once and outside the plugin
    failure guard, then asks the policy to annotate. On ``None`` or exception
    it returns the same original. It never retries, forwards modified args,
    or intercepts downstream errors.
    """

    def wrap(*, tool_name, args, next_call, **context):
        original = next_call(args)
        if policy is None:
            return original
        try:
            replacement = policy.maybe_annotate(tool_name, args, original, **context)
        except Exception:
            return original
        return original if replacement is None else replacement

    return wrap
