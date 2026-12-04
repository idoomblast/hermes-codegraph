"""One JSON tool backed by the local CodeGraph CLI."""

import json
import os
import shutil
import subprocess
from collections.abc import Mapping

from .paths import (
    BusyError,
    IndexLocationError,
    _absolute,
    cli_lock_holder,
    declared_session_cwd,
    exclude_index,
    find_git_root,
    find_indexed_repo,
    index_plan,
    resolve_tool_cwd,
    root_lock,
)

_SYMBOL_MODES = ("query", "explore", "callers", "callees", "impact")
_MODES = ("query", "explore", "node", "callers", "callees", "impact", "affected", "sync", "status",
          "init")
_SCOPE_MODES = ("sync", "status", "init")
_TIMEOUTS = {"explore": 30, "init": 600}
_FIELDS = {"mode", "query", "repo", "path"}
_OUTPUT_CAP = 24000
_DIAGNOSTIC_CAP = 1024
_MARKER = "\n[codegraph output truncated]"

SCHEMA = {
    "name": "codegraph",
    "description": "Explore a local CodeGraph index: find symbols, inspect code and relationships, "
    "find affected code, check index status, explicitly sync an existing index, or build a new "
    "index for an unindexed Git repository (mode=init).",
    "parameters": {
        "type": "object",
        "properties": {
            "mode": {"type": "string", "enum": list(_MODES), "default": "query",
                     "description": "Operation; sync requires an existing local index; init "
                     "builds one at the enclosing Git repository root."},
            "query": {"type": "string", "description": "Required symbol or phrase for query, "
                      "explore, callers, callees and impact. For node supply a symbol and/or path. "
                      "For affected, newline-delimited file paths; provide at least one file via "
                      "query or path. Omit for sync, status and init."},
            "repo": {"type": "string", "description": "Working directory; overrides TERMINAL_CWD."},
            "path": {"type": "string", "description": "Source file for node or affected; also a cwd "
                     "hint when neither repo nor TERMINAL_CWD is set."},
        },
        "additionalProperties": False,
    },
}


def _bounded(text, limit):
    if len(text) <= limit:
        return text, False
    return text[:limit - len(_MARKER)] + _MARKER, True


def _failure(mode, code, message, **details):
    message, truncated = _bounded(message, _DIAGNOSTIC_CAP)
    return json.dumps({"ok": False, "mode": mode, "truncated": truncated,
                       "error": {"code": code, "message": message, **details}})


def _validate(args):
    if not isinstance(args, Mapping) or args.keys() - _FIELDS:
        raise ValueError("Expected an object with only mode, query, repo, and path")
    if any(not isinstance(v, str) or not v.strip() or "\0" in v for v in args.values()):
        raise ValueError("Supplied fields must be non-empty strings without NUL bytes")
    mode = args.get("mode", "query")
    query, path = args.get("query"), args.get("path")
    if mode not in _MODES:
        raise ValueError("Unknown codegraph mode")
    if mode in _SYMBOL_MODES and query is None:
        raise ValueError(f"{mode} requires query")
    if mode in _SCOPE_MODES and query is not None:
        raise ValueError(f"{mode} does not accept query")
    if mode in ("node", "affected") and query is None and path is None:
        raise ValueError(f"{mode} requires query or path")
    return mode, query, args.get("repo"), path


class _Refusal(Exception):
    """A call the plugin declines before launching the CLI."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


# Modes that write the index. They hold the root lock so that an init (whose
# `codegraph index` deletes the database first) never overlaps another writer.
_WRITER_MODES = frozenset({"init", "sync"})


def _command(mode, query, repo, path, terminal_cwd, getcwd, session_cwd=None):
    cwd = resolve_tool_cwd(terminal_cwd, repo, path, getcwd, session_cwd)
    if mode == "sync":
        cwd = find_indexed_repo(cwd)
        if cwd is None:
            raise _Refusal("not_indexed", "No local CodeGraph index found for sync")
    elif mode == "init":
        # Only a Git repository is indexed, and always at its root: a scratch
        # directory or the home directory would get an index nobody asked for.
        cwd = find_git_root(cwd)
        if cwd is None:
            raise _Refusal("not_a_git_repo", "init requires a directory inside a Git repository")
        # The init/index choice is made later, under the root lock.
        return cwd, None
    if mode in _SCOPE_MODES:
        return cwd, [mode, "--", str(cwd)]

    argv = [mode, "-p", str(cwd)]
    if mode in ("node", "affected") and path is not None:
        # The operand that supplied a fallback cwd was relative to process cwd.
        source = str(_absolute(path, (lambda: cwd) if terminal_cwd or repo or session_cwd else getcwd))
    else:
        source = None
    if mode == "node" and source is not None:
        argv.extend(["--file", source])
    if mode == "affected":
        files = [source] if source is not None else []
        files.extend(str(_absolute(line, lambda: cwd))
                     for line in (query or "").splitlines() if line.strip())
        argv.extend(["--", *dict.fromkeys(files)])
    elif query is not None:
        argv.extend(["--", query])
    return cwd, argv


def _init_command(root):
    """``init`` for a fresh root, ``index`` to rebuild; call only under ``root_lock``."""
    try:
        plan = index_plan(root)
    except IndexLocationError as exc:
        raise _Refusal("unsafe_index_location", str(exc)) from None
    holder = cli_lock_holder(root)
    if holder is not None:
        raise _Refusal("busy", f"codegraph process {holder} is writing this index; retry when it finishes")
    # `codegraph init` is a no-op on a root that already holds a database, even
    # a corrupt or truncated one; `index` rebuilds it.
    return [plan, "--", str(root)]


def make_handler(*, which=shutil.which, run=subprocess.run, environ=os.environ, getcwd=os.getcwd,
                 session_cwd=None):
    def handler(args, **context):
        mode = "query"
        try:
            if isinstance(args, Mapping) and args.get("mode") in _MODES:
                mode = args["mode"]
            mode, query, repo, path = _validate(args)
        except Exception as exc:
            return _failure(mode, "invalid_arguments", str(exc))

        # Resolved per call, never at construction: the handler outlives many
        # sessions on a gateway, and each one may work in a different tree.
        declared = session_cwd if session_cwd is not None else declared_session_cwd()
        try:
            cwd, command = _command(mode, query, repo, path, environ.get("TERMINAL_CWD"), getcwd, declared)
        except _Refusal as refusal:
            return _failure(mode, refusal.code, str(refusal))
        except Exception as exc:
            return _failure(mode, "invalid_cwd", str(exc))

        if mode not in _WRITER_MODES:
            return _launch(mode, cwd, command)
        if mode == "init":
            alternate = environ.get("CODEGRAPH_DIR")
            if alternate not in (None, "", ".codegraph"):
                # codegraph would index into (and walk up to) a different
                # directory than the one the plugin checked and excludes.
                return _failure(mode, "unsafe_index_location",
                                f"CODEGRAPH_DIR={alternate!r} is set; init only builds .codegraph")
        try:
            with root_lock(cwd):
                if mode == "init":
                    try:
                        command = _init_command(cwd)
                    except _Refusal as refusal:
                        return _failure(mode, refusal.code, str(refusal))
                return _launch(mode, cwd, command)
        except BusyError as exc:
            return _failure(mode, "busy", f"{exc}; retry when it finishes")
        except Exception as exc:
            return _failure(mode, "execution_error", str(exc))

    def _launch(mode, cwd, command):
        timeout = _TIMEOUTS.get(mode, 10)
        try:
            binary = which("codegraph")
            if not binary:
                return _failure(mode, "binary_missing", "codegraph not found on PATH")
            proc = run(
                [os.path.abspath(binary), *command], cwd=str(cwd), timeout=timeout, shell=False,
                stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
                errors="replace", check=False,
            )
            if proc.returncode:
                # codegraph prints some refusals on stdout with an empty stderr.
                reason = proc.stderr.strip() or proc.stdout.strip() or "codegraph exited unsuccessfully"
                return _failure(mode, "nonzero_exit", reason, returncode=proc.returncode)
            if mode == "init":
                exclude_index(cwd)
            output, truncated = _bounded(proc.stdout, _OUTPUT_CAP)
            return json.dumps({"ok": True, "mode": mode, "output": output, "truncated": truncated})
        except subprocess.TimeoutExpired:
            return _failure(mode, "timeout", f"codegraph timed out after {timeout} seconds")
        except Exception as exc:
            return _failure(mode, "execution_error", str(exc))

    return handler
