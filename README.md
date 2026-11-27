# CodeGraph for Hermes

A Hermes plugin that exposes a local CodeGraph index as one eager `codegraph` tool. Use it to find symbols, inspect source and graph context, trace callers and callees, measure blast radius, and check or sync an index without leaving the agent.

The plugin is a thin wrapper around the `codegraph` CLI. It has no Python runtime dependencies, makes no network calls, and needs no resident daemon. It leaves `read_file` unchanged: symbol lookup goes to `codegraph`, and full-file reading stays in `read_file`.

## Requirements

- Hermes Agent with plugin support for tools and middleware.
- Python 3.9 or newer.
- The [CodeGraph CLI](https://github.com/colbymchenry/codegraph) on the Hermes process `PATH`. For example: `npm install -g @colbymchenry/codegraph`.
- A repository initialized with `codegraph init`.

Check the CLI and the index:

```sh
codegraph --version
codegraph status /path/to/repo
```

`Project:` must point at the repository root. The index is the file `<repo>/.codegraph/codegraph.db`.

## Install

```sh
git clone https://github.com/idoomblast/hermes-codegraph.git ~/.hermes/plugins/codegraph
hermes plugins enable codegraph --no-allow-tool-override
hermes config set plugins.isolation in_process
hermes gateway restart
```

Start a new Hermes session after the restart. `plugins.isolation: in_process` is required for the eager tool and the session prompt hint.

Keep `codegraph` out of restricted platform toolsets such as `hermes-webhook` and `hermes-gateway`. Only `platform_toolsets.cli` should include it. Some Hermes versions spread `hermes plugins enable` across every platform toolset; remove the entry from non-CLI toolsets if that happens.

Verify:

```sh
hermes plugins list | grep codegraph
hermes tools list | grep codegraph
```

The first command should show `enabled`; the second should list `codegraph` as an enabled tool. In a new CLI/TUI session the tool is in the base tool list, not behind `tool_search`.

## Index a repository

```sh
cd /path/to/repo
codegraph init .
printf '\n.codegraph/\n' >> .gitignore
codegraph status .
```

Run `codegraph sync .` after larger edits, or call the tool with `mode="sync"`.

## Usage

Ask Hermes to use `codegraph`, or call the tool directly with JSON arguments:

```json
{"mode":"query","repo":"/work/project","query":"load_config"}
```

| Mode | What it does | Required fields |
| --- | --- | --- |
| `query` | Find a symbol. This is the default mode. | `query` |
| `explore` | Return source and graph context for a phrase or group of symbols. | `query` |
| `node` | Inspect a symbol, a file, or both. | `query` and/or `path` |
| `callers` | Show callers of a symbol. | `query` |
| `callees` | Show callees of a symbol. | `query` |
| `impact` | Inspect downstream impact. | `query` |
| `affected` | Find effects of explicit changed files. | `query` newline-separated paths and/or `path` |
| `sync` | Sync an existing local index. | none |
| `status` | Report index status for a directory. | none |

Only these fields are accepted: `mode`, `query`, `repo`, and `path`. Values must be non-empty strings without NUL bytes; unknown fields are rejected. `sync` and `status` do not accept `query`.

The working directory is selected in this order: `TERMINAL_CWD`, then `repo`, then `path` (its parent when it is a file), then the process cwd. Relative paths resolve from the selected directory; `~` is expanded. An index is identified by `.codegraph/codegraph.db`, not by the `.codegraph` directory name alone.

### Examples

```json
{"mode":"explore","repo":"/work/project","query":"load_config validate_config"}
```

```json
{"mode":"node","repo":"/work/project","path":"src/config.py","query":"load_config"}
```

```json
{"mode":"affected","repo":"/work/project","query":"src/startup.py\nsrc/cli.py"}
```

```json
{"mode":"sync","repo":"/work/project"}
```

```json
{"mode":"status","repo":"/work/project"}
```

## Output

Successful calls return JSON:

```json
{"ok":true,"mode":"query","output":"...","truncated":false}
```

Failures return `ok:false` with an error code and message:

```json
{"ok":false,"mode":"query","error":{"code":"not_indexed","message":"..."}}
```

Error codes are `invalid_arguments`, `invalid_cwd`, `not_indexed`, `binary_missing`, `timeout`, `nonzero_exit`, and `execution_error`. The timeout is 30 seconds for `explore` and 10 seconds for every other mode. Output is capped at 24,000 characters; diagnostics are capped at 1,024 characters. A capped output ends with `[codegraph output truncated]`.

## Session prompt hint

A new session whose working directory contains `.codegraph/codegraph.db` receives a short prompt hint:

```text
This repository has a CodeGraph index.
Prefer codegraph in query mode for definitions and symbol lookup.
Use read_file for full-file context.
```

The hint is registered only when the host exposes a system prompt section API. It does not change `read_file`, and it does not probe an index mid-session. Start a new session after indexing or moving into a different repository.

## Search nudge

When a `search_files` or terminal `grep`/`rg` call is a conservative single-symbol lookup inside an indexed repository, the plugin adds one advisory `_codegraph_nudge` string field to the result JSON. The search still runs and returns its complete result; nothing is blocked.

The nudge is limited to three annotations per session and repository. A `codegraph` call resets the streak but does not replenish the lifetime cap. Regex, multi-word, filename, config/text, piped, redirected, and unindexed searches are skipped.

See [docs/USAGE.md](docs/USAGE.md#search-nudge) for the exact grammar, tiers, and skip classes.

## Compatibility

- `plugins.isolation: in_process` is the supported mode for eager registration and the prompt hint.
- Eager registration uses private Hermes core surfaces. If those surfaces change, the plugin logs one warning and leaves the tool as a normal deferred plugin tool; it does not fail plugin load.
- The plugin never starts an MCP server, needs no daemon, and does not auto-initialize or auto-sync an index.
- `read_file` is never rewritten, blocked, or nudged.
- Hosted isolation cannot apply an in-process change to the main process, so the eager tool and prompt hint are not expected there.

## Documentation

- [Usage](docs/USAGE.md): modes, cwd resolution, output contract, prompt hint, and nudge details.
- [Development](docs/DEVELOPMENT.md): architecture, registration internals, testing, and release checks.
- [Design contract](docs/DESIGN-CONTRACT.md): design constraints and acceptance criteria.
- [Security](SECURITY.md): private vulnerability reporting and security-sensitive areas.

## License

MIT. See [LICENSE](LICENSE).
