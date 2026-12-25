# Development

This page is for contributors and maintainers. User-facing behavior lives in the [README](../README.md) and [USAGE](USAGE.md).

## Design goals

- Make symbol lookup in an indexed repository the default path, instead of a grep, read, read, read loop.
- Expose one tool with a small schema, not one tool per operation.
- Keep `read_file` as the way to read a file end to end: `read_file` is never blocked and file content remains unchanged, with at most one passive first-touch `_codegraph_hint` JSON member added on eligible reads outside the startup root.
- Distinguish unindexed Git repositories (`.git` directory or worktree file) with a one-time status notice from silent non-Git directories.
- Fail open. A missing CLI, timeout, bad path, malformed payload, or incompatible host must not break a normal search or plugin load.
- Never auto-initialize or auto-sync an index. Index lifecycle remains explicit: `init` and `sync` run only when an agent calls those modes.

## Repository layout

```text
.
├── __init__.py              # register(ctx): shared AdvisoryState, tool, middleware, eager, prompt
├── plugin.yaml              # plugin manifest (0.2.0)
├── pyproject.toml           # package metadata, Python >=3.9, dependencies = []
├── cg_plugin/
│   ├── cli.py               # tool schema, validation, command mapping, subprocess wrapper
│   ├── eager.py             # in-process eager registration adapter
│   ├── nudge.py             # AdvisoryState, NudgePolicy, raw_decode splice, footer preservation
│   ├── paths.py             # cwd resolution and inspect_repo (.codegraph/codegraph.db / .git)
│   ├── prompt.py            # session prompt hint (indexed startup + unindexed Git notice)
│   └── search_intent.py     # static shell segment parser, search_files & terminal inspection
├── docs/
│   ├── DESIGN-CONTRACT.md
│   ├── DEVELOPMENT.md
│   └── USAGE.md
└── tests/
```

## Registration flow

`__init__.py::register(ctx)` creates one shared `AdvisoryState` (when the tool handle is accepted) and does four things:

1. Registers the `codegraph` tool with schema `SCHEMA` and handler `make_handler()`.
2. Constructs `NudgePolicy(advisory_state=advisory_state)` (leaving `native_read_base=None` on current Hermes) and registers one `tool_execution` middleware when the host exposes `register_middleware`.
3. Calls `force_eager("codegraph")` when the tool handle was accepted.
4. Registers the `codegraph.index-hint` system prompt section with `partial(render_index_hint, advisory_state=advisory_state)` when the host exposes `register_system_prompt_section`.

If the tool handle is `None`, middleware is still recorded, but as a pure passthrough (`make_tool_execution_middleware(None)`). An absent or raising middleware registrar disables only the middleware advisories. Eager registration and the prompt hint remain conditional on an accepted tool handle.

## Tool wrapper

`cg_plugin/cli.py` owns the schema, argument validation, command mapping, and subprocess call.

- The schema accepts only `mode`, `query`, `repo`, and `path`.
- Values must be non-empty strings without NUL bytes.
- `sync`, `status`, and `init` reject `query`; `node` and `affected` require `query` and/or `path`.
- The working directory is an explicit `repo`, then the session's declared cwd (the host's pinned runtime cwd, when the host pins one), then `TERMINAL_CWD`, then `path` (its parent when it is a file), then the process cwd.
- `codegraph` is resolved with `shutil.which` on every call. Do not hardcode an absolute path.
- `init` has a 600-second timeout and `explore` 30 seconds; every other mode has 10 seconds.
- Every mode other than `sync` and `init` runs `inspect_repo` on the resolved cwd first; a `RepoStatus` with `indexed=False` (nearest Git boundary reached before any index) raises `not_indexed`, because the CLI's own `-p` resolution walks past `.git` to the nearest initialised ancestor. `None` (no Git, no index) is passed through unchanged. `has_index` uses `lstat` for `.codegraph` and `codegraph.db`, so a linked index (a tracked `.codegraph -> ../../.codegraph` survives `git clone`) never counts as one, and a linked or special `.codegraph` at the boundary is reported as `unsafe_index_location`; an unreadable entry counts as no index rather than raising. The exclude reader splits bytes on `\n` only and drops one trailing `\r` and a leading UTF-8 BOM, as Git does.
- `init` resolves the selected directory to its enclosing Git root with `find_git_root` (which, unlike `inspect_repo`, does not stop at an index marker) and refuses a directory outside any Git repository with `not_a_git_repo`, and a root that `os.path.samefile`s `$HOME` with `home_directory`. A root that already holds `.codegraph/codegraph.db` launches nothing and returns `already_indexed` (after the exclude step) with a `shlex.join`-quoted `codegraph index -- <root>` command, because codegraph 1.5.0 `index` unlinks the database before it takes its own lock; rebuilding is left to an explicit CLI run. The plan (`index_plan` -> `init` or `indexed`, `lstat`/`scandir` only: a symlinked `.codegraph`, or any entry in it that is not a regular file or directory, raises `IndexLocationError` -> `unsafe_index_location`) and the launch both run under `root_lock`, a non-blocking `fcntl.flock` on an `O_RDONLY | O_DIRECTORY` descriptor of the root itself, so every profile and process shares it regardless of `TMPDIR`; `sync` takes the same lock and runs `index_plan` on its root first (`_WRITER_MODES`), read-only modes do not. A held lock -> `busy`. Both writer modes refuse a `CODEGRAPH_DIR` other than `.codegraph`. `fcntl` is imported inside `root_lock`, so the plugin still imports on a host without it; a writer call there fails with an `execution_error` naming fcntl. `_launch` sets `_OFFLINE_ENV` (`DO_NOT_TRACK=1`, `CODEGRAPH_TELEMETRY=0`, `CODEGRAPH_NO_UPDATE_CHECK=1`) over `os.environ` for every child. After a successful run, `exclude_index` appends `.codegraph/` once to the common Git directory's `info/exclude` under an exclusive `flock` on the exclude file itself (linked worktrees lock different roots but share this file), treating a line as present only when `_git_pattern` (trailing spaces dropped, nothing else, as Git reads it) is one of the equivalent rules; (following a worktree's `gitdir` and `commondir`). `.git` pointers are untrusted input from copied or archived trees: the resolved directory must look like a Git directory (`HEAD`, `objects/`, `refs/`), `info` must be a real directory, and `exclude` is opened with `O_NOFOLLOW | O_NONBLOCK` and written only when `fstat` says it is a regular file of at most 1 MiB, read with one bounded linear read. Pointer files (`.git`, `commondir`) are read up to 4 KiB and must be one line without NUL; an unreadable `commondir` aborts the step instead of falling back to the private gitdir. Every error or refusal in that step is swallowed, never failing the call.
- Output is capped at 24,000 characters and diagnostics at 1,024 characters.
- All failures return a structured JSON error; no exception escapes the handler.

## Eager registration

Hermes normally defers plugin tools behind `tool_search`. `cg_plugin/eager.py` opts into the direct surface on compatible in-process hosts.

The important constraints:

- Add the tool name to the existing `toolsets._HERMES_CORE_TOOLS` list or set **in place**. Never rebind a Hermes module attribute.
- Append only to explicitly enumerated full-core toolsets, including `hermes-cli`. Leave restricted and unknown entries untouched.
- Never add the tool to `hermes-webhook`, `hermes-acp`, `hermes-api-server`, `hermes-gateway`, or any unknown bundle. The webhook selection must remain exactly `web_search`, `web_extract`, `vision_analyze`, and `clarify`.
- Clear `toolsets._resolve_toolset_memo` and `model_tools._clear_tool_defs_cache()` after mutation.
- Do not import `model_tools` from `register()`. Discovery can call `register()` while the main thread holds the import lock; importing it again can deadlock plugin loading. Reuse the module from `sys.modules` when present.
- Wrap the whole operation in a failure guard. On an immutable container or incompatible host surface, log once (`CodeGraph eager registration unavailable; leaving the tool deferred`), roll back any partial mutation, and leave the tool as a normal deferred plugin tool.

The adapter uses private host surfaces. `hermes plugins validate .` reports an expected warning for those imports by design. A Hermes upgrade can break them; keep the fail-open path and re-run the host compatibility probe after upgrades.

## Prompt hint and shared AdvisoryState

`cg_plugin/prompt.py` registers one system prompt section, `codegraph.index-hint`, at `position="after_memory"` with a 400-character cap.

- `render_index_hint` resolves the session cwd with `inspect_repo`, the same walk-up the tool path and `NudgePolicy` use: it climbs to the first `.codegraph/codegraph.db` marker and stops at a `.git` boundary. A cwd anywhere inside the working tree (`apps/web`, a nested package, the repo root) therefore reports that repository as indexed. A nested Git repository is a different repository and gets its own verdict.
- On an indexed verdict it records `(session_id, repository root)` in `AdvisoryState` bucket `observed_startup` and returns the stable five-line `INDEX_HINT` (a `# Exploring Codebase (MANDATORY)` heading, then four lines). The key is the resolved root, not the raw cwd, so sibling subdirectories share one advisory and the key matches the `(session_id, repo)` keys the result policy checks with `unless_seen=observed_startup`. It does not consult `TERMINAL_CWD`, the process cwd, or the CLI.
- On an unindexed `.git` verdict (directory or worktree file) it emits `UNINDEXED_NOTICE_TEXT` once via `unindexed_notice` (call `codegraph` with `mode=init`, then explore with it; the same text for every profile), keyed the same way. Non-Git directories return `""`.
- Probe errors are silent (`""`).
- A callable prompt section is not available under `plugins.isolation: host`. The hint is expected only with `in_process` isolation.

`AdvisoryState` in `cg_plugin/nudge.py` is shared in process between `render_index_hint` and `NudgePolicy`:

- It maintains three independent buckets (`observed_startup`, `indexed_passive`, `unindexed_notice`), each guarded by one `threading.Lock` and pairing an `OrderedDict` (capacity 1,024) with a 65,536-bit tombstone `bytearray`.
- `emit_once(kind, key, build, *, unless_seen=None)` checks `unless_seen` and `kind` atomically before invoking `build()`, records the key only when output is nonempty, and sets a tombstone bit on LRU eviction so evicted keys stay suppressed for the process lifetime.
- In-process state lifetime: `codegraph` tool calls reset only symbol-nudge `streak` on resident `NudgePolicy` keys; they never replenish the configured symbol-nudge cap (default `_CAP = 3`, set via `plugins.entries.codegraph.settings.nudge_cap` or `CODEGRAPH_NUDGE_CAP`) and never reset `AdvisoryState` buckets.

## Static shell inspection and path resolution

`cg_plugin/search_intent.py` inspects `search_files` and foreground `terminal` calls statically without executing commands or consulting index contents:

- **Segment parser (`_scan_segments`):** enforces an 8 KiB raw command byte bound, handles single/double quotes (rejecting `$` and `` ` `` in double quotes or unquoted), backslash continuations/escapes, `#` comments, `;`/`&`/`&&`/`|`/`||`/`\n`, quoted or unexpanded `<<`/`<<-` stdin heredocs, and unquoted `--include=...` globs only for grep `--include`. The classifier never expands `~` in a command or tool argument: Bash expands it from the terminal's own `HOME`, and the host passes a tool middleware no environment (every `run_tool_execution_middleware` caller sends identity fields only), so the gateway's process `HOME` would be a guess. Any unquoted `~` in a word therefore raises (a superset of the word-start and assignment positions Bash expands; `#` comments and heredoc bodies are skipped before words are read, and Bash never expands `~` there), and `_terminal_workdir` and `_search_files_path` refuse a `workdir` or `path` starting with `~` the same way; a `~` word skips the call. A `~` in `TERMINAL_CWD` is still expanded from the process `HOME`: on the local backend the host expands that variable with `os.path.expanduser` in the gateway process too, so the same `TERMINAL_CWD` value names the same directory in both. Rejects `()`, `$`, `` ` ``, `{}`, `\r`, `~`, unquoted `*?[]` outside `--include=`, numeric input FDs (`0<`), and unsupported redirections (`<`, `>`).
- **Wrapper and program allowlists:** unwraps `env` (`-C`/`--chdir`, locale vars), `timeout`, `sudo`, `nice`, `ionice`, `time`, `command`, `exec`, `nohup`, `builtin` (`cd`/`pushd` only). Recognizes searchers (`grep`, `egrep`, `fgrep`, `rg`, `ag`, `ack`), standalone readers (`cat`, `head`, `tail`, `sed`, `awk`, `less`, `more`, `bat`, `nl` with strict `sed`/`awk` print-only grammars), stdin-only pipeline filters (`head`, `tail`, `wc`, `cat`, `sed`, `awk`), and neutral `echo`/`printf`/`cat <<EOF`.
- **Search patterns (`_pattern_symbol`):** dialect-aware. `grep` is basic regex (`\|` alternates, `(`/`)` are literal); `egrep`, `grep -E`, `rg`, `ag`, `ack` and `search_files` are extended (`|` alternates, `\(`/`\)` are literal); `-F`/`fgrep` are fixed strings (one plain identifier). Two grep matchers (`-E` with `-F`, `egrep -F`, `fgrep -E`, in any order or long form) skip the call, as GNU grep rejects them. Every alternative must be an identifier, optionally member-qualified by escaped dots, with an optional escaped call suffix and edge `\b`; the routed symbol is the first alternative's last name part. A config word in any name vetoes the call on both paths: no nudge and no first-touch hint. On the terminal path, a search with any other pattern, with several `-e` patterns, or with a newline inside a pattern argument (a GNU grep pattern list) is not a symbol lookup and skips the whole call, in any leg and whether or not that leg can run, so none of its targets can escape the single-repository scope check.
- **Every clause validated:** every pipeline and AND-OR leg is validated statically regardless of reachability; unreachable legs skip cwd mutation, disk stat, and candidate yielding, async `&` legs discard state at the list boundary, and `exec` ends the active leg only when not inside a multi-stage pipeline.
- **Logical cwd vs native operand resolution:**
  - Terminal `cd`/`pushd` models Bash logical cwd (`_Cwd(logical, physical)`), verifying each traversed directory component via `os.stat` before `..` collapses it, checking `_path_has_config_component` on both logical and physical paths, rejecting `CDPATH` ambiguity, and refusing `..` across symlinked logical cwds whose logical parent differs from their physical parent.
  - Native `read_file` (`_native_read`) checks `args["path"]` via `resolve_source_target(..., file_only=True, check_target=probe.check_target)`, rejecting config/docs components or suffixes and symlinks crossing repository boundaries. Logical cwd suppression compares `status.root` against `_session_directory(context, ...)` and skips if `status.root == cwd` or if `observed_startup` already recorded that repo.
  - **Missing-base passthrough on current Hermes:** `NudgePolicy.__init__` accepts an optional `native_read_base` callable, and `__init__.py::register(ctx)` leaves `native_read_base=None`. Because only the host adapter may vouch for a relative native operand's effective directory, relative `read_file` paths return `None` (byte-identical passthrough) unless the host injects a verified `native_read_base` returning an existing absolute directory.

## Passive hints, symbol nudges, and lossless JSON splice

`cg_plugin/nudge.py` owns `AdvisoryState`, `NudgePolicy`, and `make_tool_execution_middleware`:

- Use `tool_execution` middleware, not `transform_tool_result`. The latter is first-string-wins and may already be claimed by another plugin.
- **Strict `raw_decode` footer offset algorithm (`_validate_result` + `_insert_member`):**
  1. Skip leading JSON whitespace (`" \t\r\n"`), decode once with `json.JSONDecoder(parse_constant=_reject_constants, object_pairs_hook=_unique_object).raw_decode(result, start)` to obtain `(parsed, end)`, and set `close = end - 1`.
  2. Require `isinstance(parsed, dict)` and `result[close] == "}"`.
  3. Inspect `suffix = result[end:]`: accept only whitespace-only trailing text or an `agents-md-injector` footer matching `\A[ \t\r\n]*\n\n---\n\nInstructions from:`. Any other trailing text passes through unchanged.
  4. Reject results already containing `_codegraph_nudge` or `_codegraph_hint`, or recognizable error/approval/background payloads (`error`, `success is False`, `ok is False`, `approval_required`/`blocked`/`running`, non-0/1 `exit_code`, or `exit_code != 0` on `read_file` and shell reads).
  5. Splice `f"{json.dumps(field)}: {json.dumps(note)}"` directly at `close` (`result[:close] + (", " if parsed else "") + member + result[close:]`), preserving every original byte before and after `close` (including the trailing `agents-md-injector` footer verbatim).
- **Routing and budgets:**
  - Unindexed Git repo (`inspect_repo` finds `.git` without `.codegraph/codegraph.db`): emit `_codegraph_hint` once via `unindexed_notice` for `search_files` and static `terminal` read/search calls (even when `codegraph` binary is absent on `PATH`), using `UNINDEXED_NOTICE_TEXT`. Non-Git paths and unindexed native `read_file` stay silent.
  - Indexed repo (requires `codegraph` on `PATH`): emit `_codegraph_hint` once via `indexed_passive` on eligible native `read_file` (outside startup root, unseen in `observed_startup`), shell reads (`_READ_HINT`), or cross-repo searches (outside startup root, unseen in `observed_startup`), without spending a symbol tier.
  - Otherwise, if the search names a qualifying non-config ASCII identifier or identifier alternation (`search_files` or terminal search; the first alternative's last name part is the routed symbol), apply `_codegraph_nudge` (`T1`/`T2`/`T3`) capped at the configured cap (default `_CAP = 3`) per `(session_id, canonical_repo)` in `NudgePolicy._cache` (capacity 1,024 + 65,536-bit tombstone bitset) and emit one INFO `nudge_fired` log event.
- Fail open: if policy evaluation or splicing fails, return the original result unchanged.

## Testing

The suite uses `pytest` with `--import-mode=importlib` and no external services or network calls. The release checks parse the docs with the test-only `markdown-it-py` (CommonMark plus GFM tables), so they assert what a reader sees rendered, not raw lines. The CLI is stubbed in tests; the suite does not require the real `codegraph` binary. Tests and plugin code stay Python 3.9+ compatible (no PyYAML, no `tomllib`, no runtime `X | Y` type unions).

Cache-free writable worker verification commands:

```sh
PYTHONDONTWRITEBYTECODE=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 /usr/bin/python3 -m pytest -q -p no:cacheprovider --basetemp=/tmp/pytest-codegraph
PYTHONDONTWRITEBYTECODE=1 ruff check --no-cache .
git diff --check
PYTHONDONTWRITEBYTECODE=1 hermes plugins validate .
```

Sealed read-only reviewer verification commands (safe with no workspace writes):

```sh
PYTHONDONTWRITEBYTECODE=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 /usr/bin/python3 -m pytest -q -p no:cacheprovider -o cache_dir=/tmp/pytest-cache --basetemp=/tmp/pytest-ro
PYTHONDONTWRITEBYTECODE=1 ruff check --no-cache .
git diff --check
PYTHONDONTWRITEBYTECODE=1 hermes plugins validate .
```

`hermes plugins validate .` must pass `no core override`. The private-core-imports warning (`cg_plugin/eager.py`) is expected; when eager registration falls back on an incompatible host, it logs one warning and leaves `codegraph` deferred.

### Local-only QA

Use disposable temporary directories (with temporary `.codegraph/codegraph.db` or `.git` markers and a stubbed `codegraph` CLI on `PATH`) or an isolated `HERMES_HOME` — never mutate production indexes or commit markers.

1. Confirm `codegraph` appears once under `hermes-cli` without `tool_search` and stays absent from `hermes-webhook`, `hermes-acp`, `hermes-api-server`, and `hermes-gateway`.
2. Run one call in each `codegraph` mode with the stubbed CLI and confirm structured output/errors.
3. Run an eligible absolute first-touch `read_file` outside the startup root in a temporary indexed repo; confirm `content` is unchanged and one `_codegraph_hint` is added without spending a symbol tier.
4. Run a relative `read_file` without a host-supplied `native_read_base`; confirm the result is byte-identical.
5. Run a qualifying single-symbol `search_files` and a piped terminal search (`cd repo && rg -n -A 3 Widget src | head -40`) in the temporary indexed repo; confirm complete JSON plus `_codegraph_nudge` (and preserved `\n\n---\n\nInstructions from:` footer when present).
6. Confirm a first touch in a temporary unindexed Git repo emits `_codegraph_hint` telling the agent to call `mode=init`, that the call builds `.codegraph/codegraph.db` at the Git root, and that a non-Git scratch directory stays silent and refuses `init`.
7. Confirm editing a file does not trigger an automatic `codegraph sync` or `codegraph init`.

## Compatibility and failure modes

| State / condition | Behavior |
| --- | --- |
| `plugins.isolation: in_process`, compatible core surfaces | Tool is eager, prompt hint renders, passive `_codegraph_hint` and symbol `_codegraph_nudge` may fire. |
| `plugins.isolation: host` | In-process eager change and callable prompt hint are unavailable; tool remains a normal plugin tool. |
| Immutable core container or changed private interface | Adapter logs once, rolls back partial changes, leaves the tool deferred. |
| Indexed repo (`.codegraph/codegraph.db` + CLI on `PATH`) | Tool succeeds; startup prompt hint renders for the cwd and any repo-root walk-up from it; passive `_codegraph_hint` fires once on cross-repo touch or shell read; symbol search nudges up to the configured cap (default `_CAP = 3`). |
| Unindexed Git repo (`.git` dir or worktree file) | Startup/first-touch emits one-time passive status notice (`_codegraph_hint` or prompt notice), even if `codegraph` CLI is absent; tells the agent to call `mode=init`; `sync` returns `not_indexed`. |
| Non-Git / scratch directory | No prompt hint, no `_codegraph_hint`, and no `_codegraph_nudge`; all native results stay byte-identical. |
| Missing `codegraph` binary | Tool returns `binary_missing`; unindexed Git status notices still work; indexed `_codegraph_hint` and `_codegraph_nudge` are suppressed. |
| Non-zero CLI exit or timeout | Structured error; search and other tools are unaffected. |
| `tools.tool_search.defer: [codegraph]` | Explicit deferral wins over eager registration. |

## Release checks

Before publishing a release:

```sh
PYTHONDONTWRITEBYTECODE=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 /usr/bin/python3 -m pytest -q -p no:cacheprovider --basetemp=/tmp/pytest-codegraph
PYTHONDONTWRITEBYTECODE=1 ruff check --no-cache .
git diff --check
PYTHONDONTWRITEBYTECODE=1 hermes plugins validate .
```

Also verify:

- No secrets, tokens, credentials, private paths, or host-specific state are committed.
- `README.md` describes installation and usage; development details stay in `docs/`.
- `plugin.yaml`, `pyproject.toml`, and `LICENSE` agree on version (`0.2.0`) and license (`MIT`), with `requires-python = ">=3.9"` and `dependencies = []`.
- The working tree has no `.codegraph/`, `.hermes/`, `__pycache__/`, `.pytest_cache/`, or `.ruff_cache/`.
- The public repository contains only the intended branches and history.
