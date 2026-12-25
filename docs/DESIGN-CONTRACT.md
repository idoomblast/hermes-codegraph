# CodeGraph plugin design contract

Design constraints and acceptance criteria for the v0.2 implementation. User-facing behavior is documented in [USAGE](USAGE.md); implementation notes are in [DEVELOPMENT](DEVELOPMENT.md).

## Objective

Make code-index exploration the default path for symbol lookup in indexed repositories, surface one-time passive awareness when crossing into another repository or touching an unindexed Git repository, and keep full-file reading intact.

Success criteria:

- `codegraph` calls replace symbol-search loops in indexed repositories.
- `search_files` and qualifying terminal symbol lookups in indexed repositories may receive an advisory `_codegraph_nudge` (up to the configured cap, default `_CAP = 3`), with no hard block.
- Native `read_file` is never blocked, file content remains unchanged, and no symbol tier is spent on it; only one additive passive `_codegraph_hint` JSON member may be inserted per session and canonical indexed repo on an eligible first touch outside the startup root (with a verified effective base required for relative paths).
- Unindexed Git repositories (`.git` directory or worktree file) receive a one-time notice telling the agent to call `codegraph` with `mode=init`, while non-Git directories stay silent.

## Hard constraints

1. **No edits to the Hermes core tree.** The plugin lives in its own repository and integrates through the documented `ctx` surface.
2. **One eager tool, not many.** Tool schemas are sent on every API call. The tool is `codegraph(mode=..., query=..., path=..., repo=...)` with modes `query`, `explore`, `node`, `callers`, `callees`, `impact`, `affected`, `sync`, `status`, and `init`.
3. **Narrow `read_file` invariant.** `read_file` is never blocked, its `content` and existing fields remain unchanged, and no symbol nudge tier is spent on it. At most one additive passive `_codegraph_hint` JSON member may be inserted per `(session_id, canonical_repo)` on an eligible first-touch source read outside the session's startup root (excluding config/docs). Relative `read_file` paths remain byte-identical unless the host supplies a verified effective native base (`native_read_base` defaults to `None` in `register`).
4. **No automatic `codegraph init` or `codegraph sync`.** The plugin runs `init` and `sync` only when an agent calls those modes. `inspect_repo` detects `.codegraph/codegraph.db` (file) or `.git` (directory or worktree file). Unindexed Git repositories emit a one-time notice, identical for every profile, telling the agent to call `codegraph` with `mode=init` and then explore with it; `init` indexes the enclosing Git root and refuses a directory outside any Git repository. Non-Git repositories stay silent.
5. **Fail open.** A missing CLI, non-zero exit, timeout, malformed payload, or exception returns the original tool result or a structured error, never a broken result.
6. **No hard blocking by default.** Any blocking behavior would require an explicit opt-in configuration flag that defaults off. v0.2 does not implement one.
7. **Python 3.9+ compatible source.** The host may run a newer interpreter, but the plugin stays portable with zero third-party runtime dependencies (`dependencies = []`).
8. **No network calls and no resident daemon.** The plugin calls the local CLI and nothing else, and runs it with the CLI's telemetry and update check switched off.

## Architecture

### A. Eager multipurpose tool

- Registered with `ctx.register_tool(...)`, toolset `codegraph`.
- Subprocess wrapper around `codegraph`, resolved through `PATH` with `shutil.which`. Never hardcode an absolute path.
- Working directory: an explicit `repo` first, then the session's declared cwd (the host's pinned runtime cwd, when the host pins one), then `TERMINAL_CWD`, then an explicit `path` argument, then the process cwd. `TERMINAL_CWD` is process-global and a gateway keeps it at its launch directory, so the session-scoped value must outrank it or a session working elsewhere inspects the wrong tree.
- Per-call timeout: 600 seconds for `init`, 30 seconds for `explore`, 10 seconds otherwise.
- Read modes never answer from another repository's index: a Git repository without its own index returns `not_indexed` before the CLI starts, and a linked `.codegraph` is never treated as an index.
- `init` refuses a directory outside any Git repository with the structured error `not_a_git_repo` and a Git root equal to `$HOME` with `home_directory`, and never rebuilds: on an indexed root it launches nothing and returns `already_indexed`. `init` and `sync` hold an exclusive lock on the repository directory itself, shared by every process and profile, and return `busy` instead of overlapping each other; both return `unsafe_index_location` for an index location that is a link, contains a link or special file, or is redirected by `CODEGRAPH_DIR`. Output and diagnostics are capped.
- `sync` and `status` are cheap; `explore` returns the richest payload.

### B. Eager registration

Hermes defers a plugin tool unless its name is in `toolsets._HERMES_CORE_TOOLS`. The verified procedure:

1. Add the name to the existing `_HERMES_CORE_TOOLS` list or set in place. An immutable or unsupported container is logged once, and the tool remains a normal deferred plugin tool. Never rebind a Hermes module attribute.
2. Append only to explicitly enumerated, verified full-core toolsets, including `hermes-cli`. Leave restricted and unknown entries untouched. Composite bundles inherit only through their existing includes.
3. Clear `toolsets._resolve_toolset_memo` and call `model_tools._clear_tool_defs_cache()`.
4. Keep the whole operation inside one failure guard that logs once and never fails plugin load.

Without step 2 the tool is eager but invisible under `toolsets: [hermes-cli]`; without step 3 the memo serves a stale resolution. During discovery inside the `model_tools` import, the adapter may update eligible toolsets in place but must skip clearing the tool-definitions cache, which is initialized after discovery returns.

Risk: these are private attributes with no version contract. Fallback: log a single warning and remain a normal deferred plugin tool.

The adapter must not add the tool to restricted surfaces:

- `hermes-webhook`
- `hermes-acp`
- `hermes-api-server`
- `hermes-gateway`
- unknown bundles

The webhook selection retains exactly `web_search`, `web_extract`, `vision_analyze`, and `clarify`; it does not expose `codegraph`.

### C. System prompt section and shared advisory state

- `ctx.register_system_prompt_section("codegraph.index-hint", content, ...)` with `content` as a callable receiving session info (`cwd`, `profile_name`, `session_id`, and similar), sharing one `AdvisoryState` instance with the middleware policy.
- Exact-cwd indexed startup: emit the five-line imperative `INDEX_HINT` (a `# Exploring Codebase (MANDATORY)` heading, then four lines) when `<session cwd>/.codegraph/codegraph.db` exists as a file, and record `(session_id, canonical_cwd)` in `AdvisoryState` (`observed_startup`) so passive first-touch hints do not duplicate the startup notice for that same repo. The wording is deliberately imperative ("**You must** call codegraph ... BEFORE search_files, grep, or rg") because weak advisory phrasing loses to core harness directives that tell the model to locate code with `search_files`.
- Unindexed Git startup: if `cwd` is not directly indexed, walk up via `inspect_repo(cwd)`; if an unindexed `.git` root (directory or worktree file) is found, emit the unindexed Git notice (call `codegraph` with `mode=init`) once per `(session_id, root)` in `unindexed_notice`. Non-Git directories return empty (`""`).
- Keep under 400 characters; the host section budget is 4,000 characters each and 8,000 total.
- Position is `after_memory`, the only supported value today.
- Known limitation: a callable section is opaque under `plugins.isolation: host`. The supported host configuration is `in_process`.

### D. Passive first-touch hints and symbol search nudges

- `ctx.register_middleware("tool_execution", callback)`, **not** `transform_tool_result`: the latter is first-string-wins, and another plugin may already claim `search_files` and `terminal`.
- **Advisory state and budgets:**
  - `AdvisoryState` holds three independent `OrderedDict` + 65,536-bit tombstone buckets (`observed_startup`, `indexed_passive`, `unindexed_notice`), capacity 1,024 per bucket.
  - `NudgePolicy` holds symbol-nudge counters (`total`, `streak`) keyed by `(session_id, canonical_repo)` in a separate `OrderedDict` (capacity 1,024) + 65,536-bit tombstone bitset, capped at the configured symbol-nudge cap (default `_CAP = 3`, set via `plugins.entries.codegraph.settings.nudge_cap` or `CODEGRAPH_NUDGE_CAP`) `_codegraph_nudge` emissions per `(session, repository)`.
  - Passive `_codegraph_hint` emissions never increment or spend the configured symbol nudge budget (default `_CAP = 3`), and a `codegraph` call resets `streak` on resident symbol-nudge keys without replenishing `total` or resetting `AdvisoryState`.
- **Startup vs lazy cross-repo vs terminal rules:**
  - Native `read_file`: absolute paths (or relative paths only when a verified `native_read_base` adapter provides an existing directory) are checked via `resolve_source_target` (rejecting config/docs components/suffixes and symlink repo escapes). Only indexed repos outside the session's startup root and unseen in `observed_startup` receive `_codegraph_hint` once via `indexed_passive`. Unindexed Git and non-Git native `read_file` calls stay silent.
  - `search_files` and static `terminal` calls (`inspect_search_files_call` / `inspect_terminal_call`): parse bounded (`<= 8 KiB`) foreground shell chains (`cd`/`pushd`, allowlisted wrappers, stdin-only filter pipelines, read commands `cat`/`head`/`tail`/`sed`/`awk`/`less`/`more`/`bat`/`nl`, and search commands `grep`/`egrep`/`fgrep`/`rg`/`ag`/`ack`). All target anchors must resolve to a single `RepoStatus`.
  - Unindexed Git target (search or read): emit `_codegraph_hint` once via `unindexed_notice` (even if `codegraph` binary is absent). Non-Git targets stay silent.
  - Indexed target: require `codegraph` on `PATH`. If the call is a shell read (including inside the startup root) or a search outside the startup root (and unseen in `observed_startup`), emit `_codegraph_hint` once via `indexed_passive` without spending a symbol tier. Otherwise, if the search names a non-config ASCII symbol (one identifier or an identifier alternation, see `docs/USAGE.md`), apply `_codegraph_nudge` (`T1`/`T2`/`T3`, up to the configured cap, default `_CAP = 3`) and log `nudge_fired`.
- **Additive/footer-only JSON splice and failed-result pass-through:**
  - Parse from leading JSON whitespace with `json.JSONDecoder.raw_decode` (rejecting `NaN`/`Infinity` and duplicate keys).
  - Verify the parsed value is a `dict` ending at `}` with no existing `_codegraph_nudge` or `_codegraph_hint` key.
  - Require trailing text after the JSON object to be either whitespace-only or an `agents-md-injector` footer starting with `\n\n---\n\nInstructions from:`. Any other trailing prose or suffix passes through unchanged.
  - Pass through unchanged on recognizable failure/approval/background payloads (`error`, `ok: false`, `success: false`, `approval_required`/`blocked`/`running` flags or statuses, non-0/1 `exit_code`, or `exit_code != 0` / missing string `content` on `read_file` and shell reads).
  - Insert `"_codegraph_hint": "..."` or `"_codegraph_nudge": "..."` immediately before `}` without reserializing existing JSON bytes or mutating the trailing footer.

### E. Auto-sync, out of scope

Debounced `codegraph sync` after `patch` or `write_file` in an indexed repository, one background thread, fail-open. This is not part of v0.2 and must not be advertised.

## Tests

The plugin repository carries its own pytest suite with `--import-mode=importlib`.

Minimum contracts:

1. The tool schema contains every mode and one handler dispatch test per mode, using a fake CLI subprocess.
2. Timeout, non-zero exit, and missing-binary paths return structured errors and never raise.
3. `force_eager` makes a registered tool non-deferrable and visible under `hermes-cli`, is idempotent, tolerates missing private attributes, and clears both caches.
4. `render_index_hint` returns `INDEX_HINT` for a cwd anywhere inside an indexed working tree (repo root or a subdirectory, resolved by the same `inspect_repo` walk-up the tool path uses, keyed on the repository root), emits a deduplicated unindexed Git notice once (telling the agent to call `mode=init`), and returns empty for non-Git or invalid cwds.
5. Static shell inspection handles allowlisted wrappers, logical `cd`/`pushd` chains, stdin-only filter pipelines, read-only viewers, and dialect-aware identifier alternations, while rejecting expansions, non-symbol search legs, conflicting grep matchers, unsupported redirections, config/docs targets, symlink repo escapes, and unsafe `exec`/FD/glob constructs. It never expands `~` in a command or tool argument, so a `~` word skips the call (also a `workdir` or `search_files` `path` starting with `~`); a `~` in `TERMINAL_CWD`, which is not a tool argument, expands from the process `HOME` as the host expands it on the local backend.
6. Middleware adds `_codegraph_hint` at most once per `(session, repo)` on eligible first-touch reads/searches without spending symbol tiers, requires a verified native base for relative `read_file` paths, adds `_codegraph_nudge` up to the configured cap (default `_CAP = 3`) for qualifying symbol searches, resets streak on `codegraph`, preserves `\n\n---\n\nInstructions from:` footers verbatim via `raw_decode`, and passes through failed or ineligible results unchanged.
7. Two middlewares both see and modify the result, pinning the compose order the host guarantees.
8. Release parity checks verify `0.2.0` versions, `requires-python = ">=3.9"`, `dependencies = []`, and alignment across docs and `CONTRIBUTING.md`.

## Verification

```sh
PYTHONDONTWRITEBYTECODE=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 /usr/bin/python3 -m pytest -q -p no:cacheprovider --basetemp=/tmp/pytest-codegraph
PYTHONDONTWRITEBYTECODE=1 ruff check --no-cache .
git diff --check
PYTHONDONTWRITEBYTECODE=1 hermes plugins validate .
```

Runtime proof: start a fresh Hermes session in an indexed repository and confirm `codegraph` appears in the tool list without `tool_search`, then run one `query` and one `search_files` to observe the nudge, plus one cross-repo `read_file` to observe `_codegraph_hint`.

## Negatives and must-not-touch

- No changes to `read_file` execution, `content`, memory, skills, or other tool results beyond the single additive `_codegraph_hint` / `_codegraph_nudge` JSON member on eligible results.
- No changes to core files, default configuration, or other profiles.
- No network calls.
- No dependency on a running `codegraph` daemon; the CLI is stateless.
- No MCP server is required or configured by this plugin.
- No automatic index initialization or automatic synchronization; `init` and `sync` run only on an explicit tool call.
