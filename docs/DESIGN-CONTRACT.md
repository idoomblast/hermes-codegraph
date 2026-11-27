# CodeGraph plugin design contract

Design constraints and acceptance criteria for the v0.1 implementation. User-facing behavior is documented in [USAGE](USAGE.md); implementation notes are in [DEVELOPMENT](DEVELOPMENT.md).

## Objective

Make code-index exploration the default path for symbol lookup in indexed repositories, without changing how files are read for broader context.

Success criteria:

- `codegraph` calls replace symbol-search loops in indexed repositories.
- `search_files` and terminal symbol lookups in indexed repositories may receive an advisory nudge, with no hard block.
- `read_file` behavior is unchanged. It stays the tool for reading a file end to end.

## Hard constraints

1. **No edits to the Hermes core tree.** The plugin lives in its own repository and integrates through the documented `ctx` surface.
2. **One eager tool, not many.** Tool schemas are sent on every API call. The tool is `codegraph(mode=..., query=..., path=..., repo=...)` with modes `query`, `explore`, `node`, `callers`, `callees`, `impact`, `affected`, `sync`, and `status`.
3. **`read_file` is never blocked, rewritten, or nudged.** Only symbol-search paths are eligible for the advisory nudge.
4. **No automatic `codegraph init`.** A repository without `.codegraph/codegraph.db` is silent.
5. **Fail open.** A missing CLI, non-zero exit, timeout, or exception returns the original tool result or a structured error, never a broken result.
6. **No hard blocking by default.** Any blocking behavior would require an explicit opt-in configuration flag that defaults off. v0.1 does not implement one.
7. **Python 3.9+ compatible source.** The host may run a newer interpreter, but the plugin stays portable.
8. **No network calls and no resident daemon.** The plugin calls the local CLI and nothing else.

## Architecture

### A. Eager multipurpose tool

- Registered with `ctx.register_tool(...)`, toolset `codegraph`.
- Subprocess wrapper around `codegraph`, resolved through `PATH` with `shutil.which`. Never hardcode an absolute path.
- Working directory: an explicit `repo` first, then `TERMINAL_CWD`, then an explicit `path` argument, then the process cwd.
- Per-call timeout: 30 seconds for `explore`, 10 seconds otherwise. Output and diagnostics are capped.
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

### C. System prompt section

- `ctx.register_system_prompt_section("codegraph.index-hint", content, ...)` with `content` as a callable receiving session info (`cwd`, profile name, and similar).
- Emit only when `cwd/.codegraph/codegraph.db` exists.
- Three lines: index available, prefer `codegraph query` for definitions and symbols, `read_file` remains fine for full context.
- Keep under 400 characters; the host section budget is 4,000 characters each and 8,000 total.
- Position is `after_memory`, the only supported value today.
- Known limitation: a callable section is opaque under `plugins.isolation: host`. The supported host configuration is `in_process`.

### D. Search nudge

- `ctx.register_middleware("tool_execution", callback)`, **not** `transform_tool_result`: the latter is first-string-wins, and another plugin may already claim `search_files` and `terminal`.
- Trigger only when:
  - the resolved repository contains `.codegraph/codegraph.db` (the DB file, not just the `.codegraph` directory), and
  - the call is a symbol lookup: `search_files` with a single identifier and no regex metacharacters, or `terminal` running `grep` or `rg` with a single identifier.
- Never fire for regex, multi-word patterns, config-value or text hunts, filename lookup, output redirection, or unindexed repositories.
- Escalation tiers: a neutral note on the first qualifying search in a repository and session, a firmer note on the second, reset when `codegraph` is used in that session, cap at three nudges per `(session, repository)`.
- Dedupe state under a lock, bounded LRU, session-scoped.
- For qualifying results that are one complete JSON object, insert a single additive `_codegraph_nudge` string member before the object's closing brace, preserving all existing bytes and fields. Do not reserialize the original object. Return the exact downstream value unchanged for non-object, malformed, already suffixed, or already annotated results.
- Instrument every firing with a structured log line (`nudge_fired`, repo, tier) so conversion can be measured later.

### E. Auto-sync, out of scope

Debounced `codegraph sync` after `patch` or `write_file` in an indexed repository, one background thread, fail-open. This is not part of v0.1 and must not be advertised.

## Tests

The plugin repository carries its own pytest suite with `--import-mode=importlib`.

Minimum contracts:

1. The tool schema contains every mode and one handler dispatch test per mode, using a fake CLI subprocess.
2. Timeout, non-zero exit, and missing-binary paths return structured errors and never raise.
3. `force_eager` makes a registered tool non-deferrable and visible under `hermes-cli`, is idempotent, tolerates missing private attributes, and clears both caches.
4. The system prompt callable returns content for an indexed repository and empty for a non-indexed one.
5. Middleware returns `None` for non-qualifying calls, adds exactly one `_codegraph_nudge` field to a qualifying `search_files` JSON object, preserves root-anchor match-derived injector instructions, escalates on the second call, resets after a codegraph call, caps at three, and never raises when the CLI is absent.
6. Terminal command parsing rejects pipes, redirects, and regex, and accepts `grep -rn "identifier" path` and `rg identifier path`.
7. Two middlewares both see and modify the result, pinning the compose order the host guarantees.

## Verification

```sh
python -m pytest -q
python -m ruff check .
hermes plugins validate .
```

Runtime proof: start a fresh Hermes session in an indexed repository and confirm `codegraph` appears in the tool list without `tool_search`, then run one `query` and one `search_files` to observe the nudge.

## Negatives and must-not-touch

- No changes to `read_file`, memory, skills, or any other tool result.
- No changes to core files, default configuration, or other profiles.
- No network calls.
- No dependency on a running `codegraph` daemon; the CLI is stateless.
- No MCP server is required or configured by this plugin.
- No automatic index initialization or automatic synchronization.
