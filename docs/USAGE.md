# Usage

This page documents the `codegraph` tool, its argument handling, output contract, session prompt hint, and search nudge. For installation, see the [README](../README.md).

## Tool modes

The tool has one JSON schema. `mode` defaults to `query`.

| Mode | Input | Behavior |
| --- | --- | --- |
| `query` | `query` | Find a symbol. This is the default mode. |
| `explore` | `query` | Return source and graph context for a phrase or group of symbols. |
| `node` | `query` and/or `path` | Inspect a symbol, a file, or both. |
| `callers` | `query` | Show callers of a symbol. |
| `callees` | `query` | Show callees of a symbol. |
| `impact` | `query` | Inspect downstream impact. |
| `affected` | `query` newline-separated paths and/or `path` | Find effects of explicit changed files. Files are normalized and deduplicated in order; there is no implicit VCS scan. |
| `sync` | none | Sync an existing local index. A nested cwd resolves to its indexed root without crossing an unindexed checkout boundary. |
| `status` | none | Report index status for the selected directory. |

Examples:

```json
{"query":"load_config"}
```

```json
{"mode":"explore","query":"load_config validate_config"}
```

```json
{"mode":"node","path":"src/config.py","query":"load_config"}
```

```json
{"mode":"affected","path":"src/config.py","query":"src/startup.py\nsrc/cli.py"}
```

```json
{"mode":"sync","repo":"/work/project"}
```

```json
{"mode":"status","repo":"/work/project"}
```

## Arguments and working directory

The accepted fields are `mode`, `query`, `repo`, and `path`. All supplied fields must be non-empty strings without NUL bytes. Extra fields are rejected. `sync` and `status` do not accept `query`.

The working directory is selected in this order:

1. `repo`
2. `TERMINAL_CWD`
3. `path` (its parent when it is a file)
4. the process cwd

An invalid selected directory is an error; it is not a reason to try another repository. Relative cwd hints resolve from the process cwd. For `node` and `affected`, a relative source path is resolved against the selected cwd, or from the process cwd if that path supplied the cwd hint. Additional `affected` paths resolve from the selected cwd. `~` is expanded.

An index is identified by a `.codegraph/codegraph.db` file, not just the `.codegraph` directory name.

The CLI runs without a shell or stdin. The timeout is 30 seconds for `explore` and 10 seconds for every other mode.

## Output contract

Successful calls return a JSON string:

```json
{"ok":true,"mode":"query","output":"...","truncated":false}
```

Failures return `ok:false` with an error object:

```json
{"ok":false,"mode":"query","error":{"code":"not_indexed","message":"..."}}
```

Error codes:

| Code | Meaning |
| --- | --- |
| `invalid_arguments` | The argument object is malformed or a required field is missing. |
| `invalid_cwd` | The selected working directory is not a directory. |
| `not_indexed` | `sync` could not find an existing index. |
| `binary_missing` | `codegraph` is not on `PATH`. |
| `timeout` | The CLI exceeded the mode timeout. |
| `nonzero_exit` | The CLI exited unsuccessfully. The error includes `returncode`. |
| `execution_error` | The subprocess could not be started or failed unexpectedly. |

Output is capped at 24,000 characters and diagnostics at 1,024 characters. A capped output ends with the marker `[codegraph output truncated]`. These are returned-text caps, not subprocess pipe-memory limits.

## Session prompt hint

After a tool registration is accepted, the plugin registers one system prompt section named `codegraph.index-hint` at `position="after_memory"` with a 400-character cap. The registrar is optional: a host without one still gets the tool, and the plugin logs a warning that the prompt section is unavailable. A prompt registration failure also logs a warning and leaves the tool and its eager visibility intact.

The section is rendered from the session's logical working directory. It is present only when `<session cwd>/.codegraph/codegraph.db` is a file at that exact directory. An empty `.codegraph/` directory, a directory named `codegraph.db`, a nested cwd under an indexed parent, or a relative, missing, or invalid cwd produces no section. The check does not consult `TERMINAL_CWD`, environment fallbacks, the process cwd, a cache, or the CLI; a probe error is silent.

The section is exactly three lines and under 400 characters:

```text
This repository has a CodeGraph index.
Prefer codegraph in query mode for definitions and symbol lookup.
Use read_file for full-file context.
```

Core renders plugin prompt sections once when a new session's prompt is first built and persists the result verbatim. Later turns reuse the frozen bytes, and an ordinary resume restores them from the persisted prompt instead of probing again. An index that appears or disappears mid-session therefore does not change the current session's hint. Start a new session in the indexed directory to get it, or in an unindexed directory to omit it.

Known limitation: a callable prompt section is not a supported plugin-isolation surface under `plugins.isolation: host`. The hint is only expected where the plugin runs `in_process`.

## Search nudge

When a `search_files` or terminal `grep`/`rg` call is a conservative single-symbol lookup inside an indexed repository, the plugin appends one additive `_codegraph_nudge` string member to the result JSON before its closing brace. Existing fields and bytes are preserved; the original object is never reserialized. The nudge is a note, never a hard block. The search still runs and returns its full result.

### Accepted grammar

A call qualifies only when all of the following hold:

- **`search_files`**: `pattern` is a full-match ASCII identifier `[A-Za-z_][A-Za-z0-9_]*`; `target` defaults to or is `content`; `output_mode` is `content` (not `files_only` or `count`); `path` (default `.`) is not a config/text-only path or glob; `file_glob` (when set) is a simple filename glob, not multiline, shell, or config-only. Config/text clues are rejected case-insensitively: `.env` and `.env.*`, `config`/`configs`/`settings`/`docs` path components (including filenames whose stem matches), and `*.json`/`*.yaml`/`*.yml`/`*.toml`/`*.ini`/`*.cfg`/`*.conf`/`*.md`/`*.txt` and their concrete files.
- **`terminal`**: the command is `grep` or `rg` at `argv[0]`, under 8 KiB of raw text, with no shell control characters (`|&;<>`, newlines), expansions, backticks, backslashes, comments, glob metacharacters, or non-false `background`. Only clustered short flags from `rRnwiHF` (grep) / `nwiHF` (rg), standalone `--`, and the long forms `--line-number`, `--fixed-strings`, `--word-regexp`, `--ignore-case`, `--with-filename`, plus `--recursive` (grep only) are accepted. The identifier is a full-match ASCII symbol; subsequent operands are existing local path operands (not options, config/text paths, or multiple roots). No operands means cwd for `rg` or recursive grep.
- The resolved anchor or anchors canonicalize to the same indexed repo: a directory containing `.codegraph/codegraph.db`, found by walking up to a `.git` boundary. Unindexed, marker-only, or multi-root targets are quiet.

The classifier never executes the search command, examines result metadata, consults index contents, or auto-initializes an index. Not every identifier-shaped word is treated as reliably symbolic; unknown natural-language cases are a heuristic limitation and are skipped.

### Skip classes

No nudge is added, and the original result is returned unchanged, for: regex or multi-word patterns; `target="files"` or `output_mode` of `files_only`/`count`; filename, config-value, or text hunts; config/text-only paths and globs; pipes, redirects, semicolons, command substitution, globbing, env prefixes, `cd`, `sudo`, `find`, malformed quotes, `-e`/`-f` pattern sources, `--files`, `-l`/`-c`, background flags, implicit-stdin grep, unknown flags, non-string arguments, commands over 8 KiB, unindexed repos, marker-only directories, unindexed nested Git roots, and targets spanning multiple roots. A `codegraph` call itself resets the streak but returns its own result unchanged.

### Tiers, reset, and cap

The policy is tracked per `(session_id, canonical_repo)`:

| Tier | When | Text |
| --- | --- | --- |
| T1 | First qualifying search after a reset | This repo is indexed; try codegraph in query mode for symbol definitions. |
| T2 | Second consecutive qualifying search | Prefer codegraph in query mode for the next symbol lookup in this repo. |
| T3 | Third consecutive qualifying search | Use codegraph in query mode for indexed symbols; use read_file for full-file context. |

After the third annotation the key is quiet for the rest of the process lifetime. A `codegraph` tool call resets the streak to zero for all resident keys in that session, but the total lifetime count is preserved. The cap of three annotations per key is never replenished by a reset.

### Bounded state

Dedup state lives in a `threading.Lock`-guarded `OrderedDict` capped at 1,024 `(session_id, canonical_repo)` keys with least-recently-used eviction. On eviction the key's slot is marked in a fixed 65,536-bit tombstone `bytearray` (`key_hash(key) % 65536`); a cache miss into a marked slot suppresses the nudge for the rest of the process lifetime. This has no false negatives within a process; a hash collision only skips an advisory nudge rather than over-nudging. `key_hash` is injectable for deterministic tests.

### Additive JSON member

For a qualifying result that is exactly one complete JSON object, a dict with no top-level `_codegraph_nudge`, and not an unsuccessful, approval, or background response, the member `"_codegraph_nudge": "<tier text>"` is inserted before the closing brace. Only the new string value is serialized; the original object and its fields are never reserialized. For an empty object `{}` the member is inserted with no leading comma. Non-object, malformed, suffixed (JSON followed by prose), or already-annotated results are passed through unchanged with no log or budget use.

### Middleware ordering

The nudge runs as `tool_execution` middleware, not `transform_tool_result`. It calls `next_call(args)` exactly once, outside the plugin failure guard, and asks the policy to annotate the downstream result. A plugin that owns `transform_tool_result` runs after the execution middleware chain produces the final string: it receives valid complete JSON with the nudge member already present and may append trailing prose. The nudge never retries, forwards modified args, intercepts downstream errors, or attempts to recover a result from a later transform. A composed inner wrapper returning JSON plus prose is passed through unchanged.

### Middleware registration

The plugin registers one `tool_execution` callback via `ctx.register_middleware` when the registrar is callable. If the tool handle is `None` because registration was refused, middleware is still recorded but its callback is a pure `next_call(args)` passthrough with no nudges. An absent or raising registrar disables only the search nudge; the tool and eager visibility remain conditional on the accepted handle.

## Compatibility and limitations

- `plugins.isolation: in_process` is required for eager visibility and the prompt hint.
- Eager registration mutates private Hermes core containers in place. If the host container is immutable or an interface is incompatible, the adapter logs once and leaves the tool as a normal deferred plugin tool.
- Hosted isolation cannot apply an in-process change to the main Hermes process.
- An explicit `tools.tool_search.defer: [codegraph]` still takes precedence over eager registration.
- The plugin does not start an MCP server, need a daemon, auto-initialize an index, or auto-sync after edits.
- `read_file` is never blocked, rewritten, or nudged.
