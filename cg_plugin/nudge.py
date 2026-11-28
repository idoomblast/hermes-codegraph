"""Selective symbol-search nudge policy and tool_execution middleware.

A ``NudgePolicy`` decides whether to append a single additive
``_codegraph_nudge`` string member to a qualifying ``search_files`` / terminal
grep/rg JSON result. State is per ``(session_id, canonical_repo)`` under a
lock, with a bounded LRU and a fixed-bit tombstone so capped keys never
over-nudge within a process lifetime. Fail open: any error returns the
original result unchanged, with no annotation, log, or budget use.
"""

import json
import logging
import re
import shutil
import threading
from collections import OrderedDict
from typing import Callable, Optional

FIELD = "_codegraph_nudge"

T1 = ("This repo is indexed; try codegraph in query mode for symbol definitions.")
T2 = "Prefer codegraph in query mode for the next symbol lookup in this repo."
T3 = ("Use codegraph in query mode for indexed symbols; use read_file for full-file context.")
_TIERS = (T1, T2, T3)

_CAP = 3
_DEFAULT_CAPACITY = 1024
_TOMBSTONE_BITS = 65536
_JSON_WHITESPACE = " \t\r\n"


def _reject_constants(value):
    """``parse_constant`` callback: reject NaN/Infinity/-Infinity literals."""
    raise ValueError(f"nonstandard JSON constant: {value}")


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

    def __init__(self, *, classifier: Callable, which: Callable = shutil.which,
                 logger: Optional[logging.Logger] = None,
                 capacity: int = _DEFAULT_CAPACITY,
                 key_hash: Callable = hash):
        self.classifier = classifier
        self.which = which
        self._logger = logger or logging.getLogger(__name__)
        self._capacity = capacity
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

        if tool_name not in ("search_files", "terminal"):
            return None
        if not isinstance(result, str) or not result:
            return None

        session_id = context.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            return None

        # CLI must resolve (no subprocess).
        try:
            if not self.which("codegraph"):
                return None
        except Exception:
            return None

        # Classify intent.
        environ = context.get("environ")
        if environ is None:
            import os
            environ = os.environ
        getcwd = context.get("getcwd")
        if getcwd is None:
            import os
            getcwd = os.getcwd
        try:
            intent = self.classifier(tool_name, args, environ=environ,
                                     getcwd=getcwd)
        except Exception:
            return None
        if intent is None:
            return None
        repo = intent.repo
        repo_key = str(repo)
        cache_key = (session_id, repo_key)

        # Validate the object and optional injector footer before using budget.
        validated = self._validate_result(result)
        if validated is None:
            return None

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

            if entry.total >= _CAP:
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
        decoder = json.JSONDecoder(parse_constant=_reject_constants)
        try:
            parsed, end = decoder.raw_decode(result, start)
        except (ValueError, TypeError):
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
        if FIELD in parsed:
            return None
        # Reject recognizable unsuccessful / approval / background responses.
        if parsed.get("error"):
            return None
        if parsed.get("success") is False:
            return None
        for flag in ("approval_required", "blocked", "running"):
            if parsed.get(flag):
                return None
        exit_code = parsed.get("exit_code")
        if isinstance(exit_code, int) and exit_code not in (0, 1):
            return None
        return parsed, close

    @staticmethod
    def _insert_member(result: str, validated: tuple[dict, int], note: str,
                       field: str = FIELD) -> Optional[str]:
        """Splice an internal field before the brace, serializing only its value."""
        try:
            parsed, close = validated
            member = f'"{field}": ' + json.dumps(note)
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
