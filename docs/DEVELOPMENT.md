# Development

This page is for contributors and maintainers. User-facing behavior lives in the [README](../README.md) and [USAGE](USAGE.md).

## Design goals

- Make symbol lookup in an indexed repository the default path, instead of a grep, read, read, read loop.
- Expose one tool with a small schema, not one tool per operation.
- Keep `read_file` as the way to read a file end to end. Do not block, rewrite, or nudge it.
- Fail open. A missing CLI, timeout, bad path, or incompatible host must not break a normal search or plugin load.
- Never auto-initialize or auto-sync an index. Index lifecycle remains explicit.

## Repository layout

```text
.
├── __init__.py              # register(ctx): tool, middleware, eager registration, prompt section
├── plugin.yaml              # plugin manifest
├── cg_plugin/
│   ├── cli.py               # tool schema, validation, command mapping, subprocess wrapper
│   ├── eager.py             # in-process eager registration adapter
│   ├── nudge.py             # search nudge policy, state, additive JSON member
│   ├── paths.py             # cwd and index resolution
│   ├── prompt.py            # session prompt hint
│   └── search_intent.py     # search_files and terminal grep/rg classifier
├── docs/
│   ├── DESIGN-CONTRACT.md
│   ├── DEVELOPMENT.md
│   └── USAGE.md
└── tests/
```

## Registration flow

`__init__.py::register(ctx)` does four things:

1. Registers the `codegraph` tool with schema `SCHEMA` and handler `make_handler()`.
2. Registers one `tool_execution` middleware when the host exposes `register_middleware`.
3. Calls `force_eager("codegraph")` when the tool handle was accepted.
4. Registers the `codegraph.index-hint` system prompt section when the host exposes a registrar.

If the tool handle is `None`, middleware is still recorded, but as a pure passthrough. An absent or raising middleware registrar disables only the nudge. Eager registration and the prompt hint remain conditional on an accepted tool handle.

## Tool wrapper

`cg_plugin/cli.py` owns the schema, argument validation, command mapping, and subprocess call.

- The schema accepts only `mode`, `query`, `repo`, and `path`.
- Values must be non-empty strings without NUL bytes.
- `sync` and `status` reject `query`; `node` and `affected` require `query` and/or `path`.
- The working directory is an explicit `repo`, then `TERMINAL_CWD`, then `path` (its parent when it is a file), then the process cwd.
- `codegraph` is resolved with `shutil.which` on every call. Do not hardcode an absolute path.
- `explore` has a 30-second timeout; every other mode has 10 seconds.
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
- Wrap the whole operation in a failure guard. On an immutable container or incompatible host surface, log once, roll back any partial mutation, and leave the tool as a normal deferred plugin tool.

The adapter uses private host surfaces. `hermes plugins validate .` reports a warning for those imports by design. A Hermes upgrade can break them; keep the fail-open path and re-run the host compatibility probe after upgrades.

## Prompt hint

`cg_plugin/prompt.py` registers one system prompt section, `codegraph.index-hint`, at `position="after_memory"` with a 400-character cap.

It renders only when the session's logical cwd is absolute and contains `.codegraph/codegraph.db` as a file at exactly that directory. It does not consult `TERMINAL_CWD`, the process cwd, a cache, or the CLI. Probe errors are silent.

A callable prompt section is not available under `plugins.isolation: host`. The hint is expected only with `in_process` isolation.

## Search nudge

`cg_plugin/search_intent.py` classifies a search call; `cg_plugin/nudge.py` owns the tier policy, bounded state, and JSON insertion.

- Use `tool_execution` middleware, not `transform_tool_result`. The latter is first-string-wins and may already be claimed by another plugin.
- Qualify only conservative single-symbol lookups in an indexed repo.
- Never execute the search to decide whether to nudge. The original search still runs.
- Insert a single additive `_codegraph_nudge` member before the closing brace of one complete JSON object. Never reserialize the original object.
- Return the exact downstream value unchanged for non-object, malformed, suffixed, or already annotated results.
- Keep state per `(session_id, canonical_repo)` under a lock, with a bounded LRU and a tombstone bitset so evicted keys do not resurrect.
- Cap at three annotations per key for the process lifetime. A `codegraph` call resets the streak but does not replenish the cap.
- Log `nudge_fired` with repo, tier, session id, and tool call id for observability.
- Fail open. If the policy or insertion fails, return the original result.

## Testing

The suite uses `pytest` with `--import-mode=importlib` and no external services. The CLI is faked in tests; the suite does not require the real `codegraph` binary. GitHub Actions runs the suite and `ruff` on Python 3.9, 3.12, and 3.13.

```sh
export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
PYTHONDONTWRITEBYTECODE=1 python -m pytest -q
python -m ruff check .
git diff --check
hermes plugins validate .
```

Validation must pass `no core override`. The private-core-imports warning is expected.

### Manual QA

Use a disposable indexed fixture and a fresh Hermes process with an isolated `HERMES_HOME`.

1. Confirm `codegraph` appears exactly once under `hermes-cli` without `tool_search`.
2. Confirm the webhook-only toolset does not contain `codegraph`.
3. Run one call in each mode and one `read_file` control.
4. Run a qualifying single-symbol `search_files` and terminal `rg` in the fixture; confirm the result is complete JSON plus one `_codegraph_nudge` field.
5. Confirm regex, multi-word, file-target, config-only, piped, redirected, and unindexed searches are unchanged.
6. Confirm `read_file` output is byte-identical to the control.
7. Confirm editing a file does not trigger an automatic `codegraph sync`.

## Compatibility and failure modes

| Host state | Behavior |
| --- | --- |
| `plugins.isolation: in_process`, compatible core surfaces | Tool is eager, prompt hint may render, nudge may fire. |
| `plugins.isolation: host` | In-process eager change is unavailable; tool remains a normal plugin tool. |
| Immutable core container or changed private interface | Adapter logs once, rolls back partial changes, leaves the tool deferred. |
| Missing `codegraph` binary | Tool returns `binary_missing`; schema remains visible. |
| Non-zero CLI exit or timeout | Structured error; search and other tools are unaffected. |
| Unindexed repo | No prompt hint and no nudge. |
| `tools.tool_search.defer: [codegraph]` | Explicit deferral wins over eager registration. |

## Release checks

Before publishing a release:

```sh
python -m pytest -q
python -m ruff check .
git diff --check
hermes plugins validate .
```

Also verify:

- No secrets, tokens, credentials, private paths, or host-specific state are committed.
- `README.md` describes installation and usage; development details stay in `docs/`.
- `plugin.yaml`, `pyproject.toml`, and `LICENSE` agree on version and license.
- The working tree has no `.codegraph/`, `.hermes/`, `__pycache__/`, or local caches.
- The public repository contains only the intended branches and history.
