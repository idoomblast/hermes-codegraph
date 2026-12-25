# Usage

This page documents the `codegraph` tool, its argument handling, output contract, session prompt hint, passive first-touch hints, and search nudge. For installation, see the [README](../README.md).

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
| `init` | none | Build an index at the root of the Git repository enclosing the selected directory. |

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

The accepted fields are `mode`, `query`, `repo`, and `path`. All supplied fields must be non-empty strings without NUL bytes. Extra fields are rejected. `sync`, `status`, and `init` do not accept `query`.

The working directory is selected in this order:

1. `repo`
2. the session's declared cwd (the host's pinned runtime cwd, when the host pins one)
3. `TERMINAL_CWD`
4. `path` (its parent when it is a file)
5. the process cwd

A gateway keeps `TERMINAL_CWD` at its own launch directory for the whole process, so it can name a tree other than the one a given session works in. The session's declared cwd therefore outranks it; an explicit `repo` still outranks both. On a host that pins no session cwd, resolution falls back to `TERMINAL_CWD` exactly as before.

An invalid selected directory is an error; it is not a reason to try another repository. Relative cwd hints resolve from the process cwd. For `node` and `affected`, a relative source path is resolved against the selected cwd, or from the process cwd if that path supplied the cwd hint. Additional `affected` paths resolve from the selected cwd. `~` in these tool arguments expands from the gateway process `HOME` (the search classifier never expands `~` in the commands and arguments it reads; see [Accepted grammar](#accepted-grammar)).

An index is identified by a `.codegraph/codegraph.db` file, not just the `.codegraph` directory name. An unindexed Git repository is identified by a `.git` directory or worktree file.

`init` walks up from the selected directory to the nearest `.git` directory or worktree file and indexes that root. A Git root that is the home directory is refused with `home_directory`. Every other mode stops at the same Git boundary as the startup notice: when the selected directory belongs to a Git repository (a `.git` directory, worktree or submodule `.git` file) that has no `.codegraph/codegraph.db` of its own, the call returns `not_indexed` without launching the CLI, instead of letting the CLI walk past `.git` to a parent repository's index and answer with that repository's symbols. A directory outside any Git repository is passed to the CLI unchanged. A directory outside any Git repository is refused with `not_a_git_repo` before the CLI starts. When the root already holds `.codegraph/codegraph.db`, nothing is launched: the call returns ok with `"already_indexed": true` and a message to explore with codegraph. The plugin never rebuilds an index (codegraph 1.5.0 `index` deletes the database before it takes its own lock); to rebuild a damaged one, run the shell-quoted `codegraph index -- <repo>` command the answer contains. Before launching anything, `init` and `sync` take an exclusive, non-blocking `flock` on the repository root directory itself (opened read-only, so nothing is written to hold it). Every process of every Hermes profile shares that lock whatever its `TMPDIR` is, so a second `init` or `sync` of the same root returns `busy`. Both return `unsafe_index_location` without launching anything when `.codegraph` is not a real directory or any entry inside it is not a regular file or directory (a tracked link survives `git clone`, and codegraph writes `.codegraph/.gitignore` and the SQLite side files by name, following links), and when `CODEGRAPH_DIR` is set to anything but `.codegraph`. The repository you work in is trusted: these checks are not a sandbox against a hostile local layout. Every CLI child runs with `DO_NOT_TRACK=1`, `CODEGRAPH_TELEMETRY=0` and `CODEGRAPH_NO_UPDATE_CHECK=1` set over the inherited environment: codegraph 1.5.0 sends telemetry and checks for updates by default, and the plugin is local-only. After a successful run, and on an already indexed root, the plugin appends `.codegraph/` once to the repository's local `.git/info/exclude` (the common Git directory for a worktree, locked while it is read and appended so linked worktrees initialising together write it once; an existing `.codegraph`, `.codegraph/`, `/.codegraph` or `/.codegraph/` rule counts, with trailing spaces ignored as Git ignores them, while a leading space or a trailing tab makes a different pattern) so the index stays out of `git status` without a tracked diff. This is best effort. It writes only into a directory that looks like a real Git directory (`HEAD`, `objects/`, `refs/`), never follows a symlinked `info` or `exclude`, never blocks on a special file, skips an `exclude` larger than 1 MiB, and a failure or refusal there never fails the call.

The CLI runs without a shell or stdin. The timeout is 600 seconds for `init`, 30 seconds for `explore`, and 10 seconds for every other mode.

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
| `not_indexed` | `sync` could not find an existing index, or the selected directory is in a Git repository without its own index (call `mode=init` first). |
| `not_a_git_repo` | `init` was called outside any Git repository. |
| `home_directory` | The Git root `init` found is the home directory (a dotfiles repository); init the project repository instead. |
| `busy` | Another `init` or `sync` of the same repository (any profile, any process) is running. Retry when it finishes. |
| `unsafe_index_location` | `.codegraph` is not a real directory, an entry inside it is a link or special file, or `CODEGRAPH_DIR` names another directory. Read modes and `sync` return it too when the Git repository's own `.codegraph` is a link, instead of following it. |
| `binary_missing` | `codegraph` is not on `PATH`. |
| `timeout` | The CLI exceeded the mode timeout. |
| `nonzero_exit` | The CLI exited unsuccessfully. The error includes `returncode`. |
| `execution_error` | The subprocess could not be started or failed unexpectedly. |

Output is capped at 24,000 characters and diagnostics at 1,024 characters. A capped output ends with the marker `[codegraph output truncated]`. These are returned-text caps, not subprocess pipe-memory limits.

## Exact-cwd startup hint (`codegraph.index-hint`)

After a tool registration is accepted, the plugin registers one system prompt section named `codegraph.index-hint` at `position="after_memory"` with a 400-character cap. The registrar is optional: a host without one still gets the tool, and the plugin logs a warning that the prompt section is unavailable. A prompt registration failure also logs a warning and leaves the tool and its eager visibility intact.

The startup section is rendered from the session's logical working directory:

- **Indexed cwd anywhere in the tree:** the section resolves the session cwd with the same `inspect_repo` walk-up the tool path uses, climbing to the first `<repo>/.codegraph/codegraph.db` marker and stopping at a `.git` boundary. The repo root and any subdirectory of it (`apps/web`, a nested package) all count as that repository. When indexed, the section emits:

  ```text
  # Exploring Codebase (MANDATORY)
  This repo has a CodeGraph index.
  **You must** call codegraph (query/explore/callers/callees/impact) BEFORE search_files, grep, or rg for symbol, definition, caller, callee or impact questions in this repo.
  Use read_file for full-file context.
  Use search_files or rg only for non-code files (*.md, *.yaml, *.json) or after codegraph returns nothing.
  ```

  It also records `(session_id, repository root)` in `observed_startup` so later cross-repo passive hints do not repeat the notice for that root, and sibling subdirectories of one repository share a single advisory.
- **Unindexed Git startup:** when the walk-up finds an unindexed `.git` root (directory or worktree file) and no index, `codegraph.index-hint` emits a one-time notice telling the agent to build the index through the tool: `This Git repository has no CodeGraph index yet. **You must** call codegraph with mode=init once, then use codegraph (query/explore/callers/callees/impact) to explore.` A nested Git repository inside an indexed working tree is a different repository: it gets the status notice, not the parent's indexed hint.
- **Non-Git or invalid cwd:** an unindexed non-Git directory, missing/relative/invalid cwd, or probe error produces `""` (silent). The check does not consult `TERMINAL_CWD`, the process cwd, or the CLI.

Core renders plugin prompt sections once when a new session's prompt is first built and persists the result verbatim. Later turns reuse the frozen startup snapshot. However, a frozen startup snapshot does not prevent a new first-touch `_codegraph_hint` in a different repository root later in the same session.

Known limitation: a callable prompt section is not a supported plugin-isolation surface under `plugins.isolation: host`. The hint is only expected where the plugin runs `in_process`.

## Passive first-touch hints (`_codegraph_hint`)

When a session touches a repository via `read_file`, `search_files`, or a qualifying static `terminal` read or search call, the plugin may insert one additive `_codegraph_hint` JSON member into the tool result before its closing brace. Existing fields and bytes are preserved; `read_file` is never blocked, file content remains unchanged, and no symbol nudge tier (`_codegraph_nudge`) is spent.

### Lazy cross-repo discovery vs unindexed Git status

- **Indexed cross-repo touch (`_codegraph_hint`):**
  - On `read_file`, `search_files`, or a terminal search outside the session's startup root (and unseen in `observed_startup`), the plugin emits `"# Exploring Codebase (MANDATORY)\nThis repo has a CodeGraph index. **You must** call codegraph (query/explore/callers/callees/impact) BEFORE search_files, grep or rg for code symbols; text search is for non-code files (*.md, *.yaml, *.json) or after codegraph returns nothing."` (a heading line, then the advisory) once per `(session_id, canonical_repo)`.
  - On a qualifying terminal read (`cat`, `head`, `tail`, `sed`, `awk`, `less`, `more`, `bat`, `nl`), including inside an indexed startup root, the plugin emits the same indexed hint plus `" Use read_file for full-file context."` once per `(session_id, canonical_repo)`.
  - Indexed `_codegraph_hint` requires `codegraph` on `PATH` and does not spend a `_CAP = 3` symbol tier.
- **Unindexed Git status notice (`_codegraph_hint`):**
  - On `search_files` or a qualifying terminal read/search inside an unindexed Git repository (`.git` directory or worktree file, even when `codegraph` is not on `PATH`), the plugin emits one status notice per `(session_id, canonical_repo)`.
  - Every profile receives the same notice as the startup section: call `codegraph` with `mode=init` once, then explore with `codegraph`. `init` runs through the tool, so a profile without a terminal can follow it.
  - The notice never starts an index itself; the plugin performs no automatic initialization or synchronization.
- **Non-Git directories:** paths outside any `.codegraph/codegraph.db` or `.git` boundary stay silent with no `_codegraph_hint` and no `_codegraph_nudge`.

### Passive scopes for native `read_file`

- Eligible **absolute** native `read_file` paths (pointing to an existing regular non-config/non-docs source file without crossing a repository boundary via symlink) need no host base metadata.
- **Relative** native `read_file` paths remain byte-identical unchanged unless the host supplies the verified effective native base via `native_read_base` (`native_read_base` defaults to `None` on current Hermes).
- Native `read_file` calls in the startup root, config/docs files, failed reads (`exit_code != 0` or missing string `content`), unindexed Git repos, and non-Git directories stay byte-identical.

## Search nudge

When a `search_files` or qualifying static terminal symbol search inside an indexed repository is not already consumed by a first-touch `_codegraph_hint`, the plugin inserts one additive `_codegraph_nudge` string member before the result JSON's closing brace. Existing fields and bytes are preserved; the original object is never reserialized. The nudge is a note, never a hard block. The search still runs and returns its full result.

### Accepted grammar

A call qualifies only when all of the following hold:

- **`search_files`**:
  - For symbol nudges (`_codegraph_nudge`): `pattern` names identifiers, either one full-match non-config ASCII identifier `[A-Za-z_][A-Za-z0-9_]*` or a regex alternation of them (`pollOrders|startPolling`). Each alternative may be member-qualified with escaped dots (`API_ENDPOINTS\.PRODUCT`, `\.poll`), end in an escaped call suffix (`\(` or `\(\)`), and carry `\b` at either end. Any other regex syntax in any alternative makes the pattern a text search, and a config word in any name vetoes the call (no nudge and no first-touch hint), as on the terminal path. Config/text filename clues judge a text pattern as a whole, never the names of a qualifying alternation (`Widget|API\.JSON` routes `Widget`). `target` defaults to or is `content`; `output_mode` is `content` (or omitted); `path` (default `.`) does not start with `~` and is not a config/text-only path or glob; `file_glob` (when set) is a simple filename glob, not multiline, shell, or config-only.
  - For passive first-touch `_codegraph_hint` (indexed cross-repo or unindexed Git): `target="files"` (simple filename glob) and `output_mode` of `files_only` or `count` also qualify as repository touches without spending a symbol tier.
  - Config/text clues are rejected case-insensitively: `.env` and `.env.*`, `config`/`configs`/`settings`/`docs` path components (including filenames whose stem matches such as `settings.py` or `config.yaml`), and `*.json`/`*.yaml`/`*.yml`/`*.toml`/`*.ini`/`*.cfg`/`*.conf`/`*.md`/`*.txt` and their concrete files.
- **`terminal` (static foreground calls under 8 KiB)**:
  - **Supported programs:** searchers `grep`, `egrep`, `fgrep`, `rg`, `ag`, `ack`; standalone read-only viewers `cat`, `head`, `tail`, `sed`, `awk`, `less`, `more`, `bat`, `nl`; neutral `echo`, `printf` (static format only), and `cat <<'EOF'` (unexpanded/quoted stdin heredocs).
  - **Supported wrappers and shell chains:** `env` (`-C`/`--chdir`, locale variables), `timeout`, `sudo`, `nice`, `ionice`, `time`, `command`, `exec` (only terminating the active shell leg unless confined to a pipeline subshell), `nohup`, `builtin` (`cd`/`pushd` only); logical `cd`/`pushd` across `&&`, `||`, `;`, `&` chains; and pipelines whose downstream stages are stdin-only filters from `head`, `tail`, `wc`, `cat`, `sed`, `awk` (with no heredoc and no file operands, or `-`).
  - **Explicit read-only and search examples:**
    - `cd repo && rg -n -A 3 Widget src | head -40`
    - `sed -n '1,50p' src/main.py`
  - **Allowed options and syntax:** shared flags `-nwiHF` / `--line-number` / `--fixed-strings` / `--word-regexp` / `--ignore-case` / `--with-filename`, recursive flags (`-r`/`-R`/`--recursive` where supported), context `-A`/`-B`/`-C` (`--after-context`/`--before-context`/`--context`) with decimal counts, `-e`/`--regexp` (one pattern; several skip the call), grep-family `-E`/`--extended-regexp`, grep `--include=...` / rg `-g`/`--glob` with simple source globs (`*.ext` or literal filenames), `head`/`tail` numeric shorthand (`-50`), `sed -n` print/quit scripts (`1,50p`, `10q`), and `awk` `NR`/`FNR` print-only scripts (`NR<=50{print}`).
  - **Pattern dialects:** a search pattern follows the same identifier grammar as `search_files`, read in the searcher's own dialect. `grep` is basic regex (`\|` alternates and `(`/`)` are literal), `egrep`, `grep -E`, `rg`, `ag` and `ack` are extended regex (`|` alternates and `\(`/`\)` are literal), and `-F`/`--fixed-strings`/`fgrep` match one plain identifier. Two grep matchers (`-E` with `-F`, `egrep -F`, `fgrep -E`) skip the call, as GNU grep rejects them.
  - **Non-symbol search legs:** every search leg in the command must be a symbol lookup. A search whose pattern is not one (a regex, several `-e` patterns, a pattern argument holding a newline, which GNU grep reads as a pattern list) skips the whole call, in any leg, whether or not that leg can run, and including `&` legs.
  - **Tilde:** The classifier never expands `~` in a command or tool argument: Bash expands it from the terminal's own `HOME`, which a tool middleware is never given, so a `~` word skips the call. This covers any unquoted `~` in a command word (at a word start, mid-word, or after `=` or `:`), a `workdir` starting with `~`, and a `search_files` `path` starting with `~`. Bash never expands a quoted or escaped `~`, or one in a `#` comment or a heredoc body, so these stay ordinary text. `TERMINAL_CWD` is not a tool argument: on the local backend the host expands its `~` with `os.path.expanduser` in the gateway process, so the classifier anchors relative paths there too. Spell the path absolutely to qualify.
- All resolved target anchors must exist on disk and resolve to the same `RepoStatus` (same indexed repository or same unindexed Git repository, found by walking up to `.codegraph/codegraph.db` or `.git`, without symlink repository-boundary escapes).

The classifier never executes the search command, examines result metadata, consults index contents, or auto-initializes or auto-syncs an index. Not every identifier-shaped word is treated as reliably symbolic; unknown natural-language cases are a heuristic limitation and are skipped.

### Exclusions and skip classes

#### Skipped calls

No `_codegraph_nudge` or `_codegraph_hint` is added, and the original result is returned unchanged, for:

- **Remote, dynamic, or malformed syntax:** remote/URI targets containing `:` or starting with `//`; path-qualified commands (`/usr/bin/rg`); `$`, `` ` ``, subshells `()`, brace expansions `{}`, any unquoted `~`, a `workdir` or `search_files` `path` starting with `~` (the classifier never expands `~` in a command or tool argument, so a `~` word skips the call; see the tilde rule above); unquoted glob metacharacters (`*?[]`) outside grep `--include=`; active `$`/` `` ` inside double quotes or unquoted heredocs; malformed quotes, dangling escapes, unfinished connectors, commands over 8 KiB, NUL bytes, or non-false `background`.
- **Unsupported redirections and pipelines:** `<`, `>`, numeric input descriptors (`0<`), non-filter pipeline stages, `wc` as a standalone reader, or `sed`/`awk` scripts outside the print-only allowlist.
- **Ambiguous or restricted paths:** config/docs components, stems, or suffixes; `CDPATH` ambiguity on bare relative `cd`/`pushd`; `..` traversal across a symlinked logical cwd whose logical parent differs from its physical parent; symlinks crossing repository boundaries; or targets spanning multiple repositories.
- **Terminal non-symbol searches:** a terminal command with any search leg that is not a symbol lookup (regex patterns other than identifier alternations, several `-e` patterns, a pattern argument holding a newline, multi-word patterns), in any leg, reachable or not; unknown flags; implicit-stdin grep; and two grep matchers.
- **Config vetoes:** a config word in any looked-up name, on both `search_files` and terminal paths, and a `search_files` regex that is, as a whole, a config/text file name (`README.md`, `package.json`, `.env`).
- **Non-Git targets:** a target with no `.codegraph/codegraph.db` and no `.git` (directory or worktree file) in its directory or any ancestor stays completely silent. A `.codegraph` directory without `codegraph.db` is not an index marker; the walk continues to the parent directories.

#### No symbol tier

These calls are still repository touches. They never get `_codegraph_nudge`, but they may get the one passive first-touch `_codegraph_hint` described in [Passive first-touch hints](#passive-first-touch-hints-_codegraph_hint):

- `search_files` with a text pattern (a regex that is not an identifier alternation, or a multi-word pattern), `target="files"` (simple filename glob), or `output_mode` of `files_only` or `count`.
- Static terminal reads (`cat`, `head`, `sed -n`, and the other allowlisted viewers).
- Unindexed Git repositories: one status notice per session and repository, and no symbol nudge for any search.

A `codegraph` call itself resets the streak but returns its own result unchanged.

### Tiers, reset, and cap

The symbol nudge policy is tracked per `(session_id, canonical_repo)`:

| Tier | When | Text |
| --- | --- | --- |
| T1 | First qualifying search after a reset | `This repo is indexed. **You must** call codegraph (query/explore/callers) BEFORE search_files or grep for code symbols.` |
| T2 | Second consecutive qualifying search | `Still searching by text: **You must** call codegraph (query/explore/callers/callees/impact) BEFORE search_files or grep for code symbols.` |
| T3 | Third consecutive qualifying search | `Stop using search_files or rg for code symbols here: **You must** call codegraph (query/explore/callers/callees/impact); text search only for *.md, *.yaml, *.json or after codegraph returns nothing.` |

By default, after the third annotation (`_CAP = 3`) the key is quiet for the rest of the process lifetime. The cap is configurable through `plugins.entries.codegraph.settings.nudge_cap` (for example `hermes config set plugins.entries.codegraph.settings.nudge_cap 5`) or the `CODEGRAPH_NUDGE_CAP` environment override; `0` disables symbol nudges, invalid values fall back to 3, and a gateway reload or restart applies a changed setting. A `codegraph` tool call resets the streak to zero for all resident keys in that session, but the total lifetime count is preserved and `AdvisoryState` buckets (`observed_startup`, `indexed_passive`, `unindexed_notice`) are not reset. Passive `_codegraph_hint` annotations never increment or spend a symbol tier.

### Bounded state

Both `NudgePolicy` and each of the three `AdvisoryState` buckets (`observed_startup`, `indexed_passive`, `unindexed_notice`) keep state in a `threading.Lock`-guarded `OrderedDict` capped at 1,024 `(session_id, canonical_repo)` keys with least-recently-used eviction. On eviction the key's slot is marked in a fixed 65,536-bit tombstone `bytearray` (`key_hash(key) % 65536`); a cache miss into a marked slot suppresses the advisory for the rest of the process lifetime. This has no false negatives within a process; a hash collision only skips an advisory rather than over-nudging. `key_hash` is injectable for deterministic tests.

### Additive JSON member and footer preservation

For a qualifying result that is a complete JSON object (`dict` with no duplicate keys or `NaN`/`Infinity` constants), has no top-level `_codegraph_nudge` or `_codegraph_hint`, and is not an unsuccessful, approval, or background response (`error`, `ok: false`, `success: false`, `approval_required`/`blocked`/`running`, non-0/1 `exit_code`, or `exit_code != 0` / missing string `content` on `read_file` and shell reads), the member `"_codegraph_nudge": "<tier text>"` or `"_codegraph_hint": "<hint text>"` is inserted before the closing brace via `raw_decode` offset splicing. Only the new string value is serialized; the original object and its fields are never reserialized. For an empty object `{}` the member is inserted with no leading comma.

Trailing text after the JSON object is accepted only when it is whitespace-only or starts with the exact `agents-md-injector` footer prefix `\n\n---\n\nInstructions from:`, and any such footer is preserved verbatim after the closing brace. Non-object, malformed, other suffixed prose, failed, or already-annotated results are passed through byte-identical with no log or budget use.

### Middleware ordering

The plugin runs as `tool_execution` middleware, not `transform_tool_result`. It calls `next_call(args)` exactly once, outside the plugin failure guard, and asks the policy to annotate the downstream result:

- **Outer `tool_execution` before host `transform_tool_result`:** `agents-md-injector` (on `transform_tool_result`) runs after the `tool_execution` middleware chain produces the result string; it receives valid complete JSON with `_codegraph_nudge` or `_codegraph_hint` already present and may append a trailing `\n\n---\n\nInstructions from:` footer.
- **Outer `tool_execution` around an inner injector / wrapper:** if an inner `tool_execution` wrapper or `next_call` already appended an `agents-md-injector` footer (`\n\n---\n\nInstructions from:`), `raw_decode` splices the additive member before the JSON object's closing brace and preserves the trailing footer verbatim. A composed inner wrapper returning JSON followed by any other non-whitespace prose is passed through unchanged.

The middleware never retries, forwards modified args, intercepts downstream errors, or attempts to recover a result from a later transform.

### Middleware registration

The plugin registers one `tool_execution` callback via `ctx.register_middleware` when the registrar is callable. If the tool handle is `None` because registration was refused, middleware is still recorded but its callback is a pure `next_call(args)` passthrough with no advisories. An absent or raising registrar disables only the middleware advisories; the tool and eager visibility remain conditional on the accepted handle.

## Compatibility and limitations

- `plugins.isolation: in_process` is required for eager visibility and the prompt hint.
- Eager registration mutates private Hermes core containers in place. If the host container is immutable or an interface is incompatible, the adapter logs once and leaves the tool as a normal deferred plugin tool.
- Hosted isolation cannot apply an in-process change to the main Hermes process.
- An explicit `tools.tool_search.defer: [codegraph]` still takes precedence over eager registration.
- The plugin does not start an MCP server, need a daemon, auto-initialize an index, or auto-sync after edits (`init` and `sync` run only when an agent calls them).
- `read_file` is never blocked, file content remains unchanged, and relative native reads remain byte-identical unless the host provides a verified effective base.
