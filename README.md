# CodeGraph for Hermes

A Hermes plugin that exposes a local CodeGraph index as one eager `codegraph` tool. Use it to find symbols, inspect source and graph context, trace callers and callees, measure blast radius, and check or sync an index without leaving the agent.

The plugin is a thin wrapper around the `codegraph` CLI. It has no Python runtime dependencies, makes no network calls (it switches the CLI's own telemetry and update check off for every call), and needs no resident daemon. It leaves `read_file` unblocked with file content unchanged: symbol lookup goes to `codegraph`, and full-file reading stays in `read_file` (at most one passive `_codegraph_hint` JSON member may be added on an eligible first-touch outside the startup root).

## What's new in v0.2.0

- **ID-001 — Repository status inspection:** `inspect_repo` distinguishes indexed repositories (`.codegraph/codegraph.db`), unindexed Git repositories (`.git` directory or worktree file), and silent non-Git directories without automatic initialization or synchronization (an index is built only when an agent calls `mode="init"`).
- **ID-002 — Static shell inspection:** static shell parsing handles `cd`/`pushd` chains, allowlisted wrappers (`env`, `timeout`, `sudo`, `nice`, `ionice`, `time`, `command`, `exec`, `nohup`, `builtin`), stdin-only filter pipelines (such as `| head -40`), and read-only viewers (`cat`, `head`, `tail`, `sed`, `awk`, `less`, `more`, `bat`, `nl`) alongside `grep`/`rg`/`ag`/`ack`.
- **ID-003 — Lossless JSON splice with footer preservation:** `raw_decode` splices `_codegraph_nudge` or `_codegraph_hint` before the closing brace without reserializing existing fields, preserving `agents-md-injector` `\n\n---\n\nInstructions from:` footers verbatim.
- **ID-004 — Passive first-touch hints (`_codegraph_hint`):** advises once per session and canonical repository when touching an indexed repo from outside the startup root (or an unindexed Git repo with a notice to call `mode="init"`), without blocking `read_file`, changing its content, or spending a symbol nudge tier.

## Requirements

- Hermes Agent with plugin support for tools and middleware.
- Python 3.9 or newer.
- The [CodeGraph CLI](https://github.com/colbymchenry/codegraph) on the Hermes process `PATH` (for example: `npm install -g @colbymchenry/codegraph`) for indexed `codegraph` operations and indexed hints; unindexed Git status notices work even without the CLI.
- An index for indexed operations (`query`, `explore`, `node`, `callers`, `callees`, `impact`, `affected`, `sync`). Agents build it themselves with `mode="init"` inside a Git repository; unindexed Git repositories receive a one-time notice telling them to, while non-Git directories stay silent.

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

An agent indexes an unindexed Git repository by calling the tool with `mode="init"`; no terminal is needed, so every profile with the `codegraph` tool can do it. The plugin never starts one on its own: the unindexed notice only tells the agent to call it. An operator can do the same from a shell:

```sh
cd /path/to/repo
codegraph init .
codegraph status .
```

After a successful `mode="init"` the plugin adds `.codegraph/` to the repository's local `.git/info/exclude` (the shared one for a worktree), so the index normally stays out of `git status` and no tracked file changes. This step is best effort: when the exclude file cannot be written (read-only, oversized, not a regular file) init still succeeds and `.codegraph/` shows as untracked until you add the rule. From a shell, add that line yourself. Calling `mode="init"` on a repository that already has an index launches nothing and answers `already_indexed`: the plugin never rebuilds an index, because `codegraph index` deletes the database before it locks. To rebuild a damaged index, run the `codegraph index -- <repo>` command the answer quotes, from a shell. A repository nested inside another one (a submodule, a clone under `vendor/`) answers `not_indexed` until it has its own index, rather than the parent's symbols. `init` refuses a Git root that is the home directory (`home_directory`), so a dotfiles repository in the home directory is never indexed whole. `init` and `sync` on one repository never overlap, across processes and profiles: the plugin holds an exclusive lock on the repository directory itself while either runs, so a second call returns `busy`. An index location that is not plain files and directories (a symlinked `.codegraph`, or a link inside it such as `.codegraph/.gitignore`) is refused with `unsafe_index_location`, and so is `init` or `sync` while `CODEGRAPH_DIR` names another directory. The plugin treats the repository you work in as trusted: these checks stop accidents and clone-borne links, not a hostile local layout.

Run `codegraph sync .` after larger edits, or call the tool with `mode="sync"` on an already indexed repository.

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
| `init` | Build an index at the enclosing Git repository root. | none |

Only these fields are accepted: `mode`, `query`, `repo`, and `path`. Values must be non-empty strings without NUL bytes; unknown fields are rejected. `sync`, `status`, and `init` do not accept `query`. `init` indexes the root of the Git repository that encloses the selected directory and refuses a directory outside any Git repository (`not_a_git_repo`).

The working directory is selected in this order: `repo`, then the session's declared cwd (the host's pinned runtime cwd, when the host pins one), then `TERMINAL_CWD`, then `path` (its parent when it is a file), then the process cwd. A gateway keeps `TERMINAL_CWD` at its launch directory for the whole process, so the session-scoped cwd outranks it. Relative paths resolve from the selected directory; `~` in these tool arguments expands from the gateway process `HOME` (the search classifier below never expands `~` in the commands and arguments it reads). An index is identified by `.codegraph/codegraph.db`, not by the `.codegraph` directory name alone.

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

Error codes are `invalid_arguments`, `invalid_cwd`, `not_indexed`, `not_a_git_repo`, `home_directory`, `busy`, `unsafe_index_location`, `binary_missing`, `timeout`, `nonzero_exit`, and `execution_error`. The timeout is 600 seconds for `init`, 30 seconds for `explore`, and 10 seconds for every other mode. Output is capped at 24,000 characters; diagnostics are capped at 1,024 characters. A capped output ends with `[codegraph output truncated]`.

## Session prompt hint and passive first-touch discovery

A new session whose startup working directory contains `.codegraph/codegraph.db` receives a short prompt hint (`codegraph.index-hint`):

```text
# Exploring Codebase (MANDATORY)
This repo has a CodeGraph index.
**You must** call codegraph (query/explore/callers/callees/impact) BEFORE search_files, grep, or rg for symbol, definition, caller, callee or impact questions in this repo.
Use read_file for full-file context.
Use search_files or rg only for non-code files (*.md, *.yaml, *.json) or after codegraph returns nothing.
```

If the startup directory is an unindexed Git repository, `codegraph.index-hint` emits a one-time notice instead, telling the agent to call `mode="init"` and then explore with `codegraph`, while non-Git directories stay silent. The hint is registered only when the host exposes a system prompt section API, and does not probe the filesystem again when core reuses the frozen startup prompt.

Across repositories in the same session, eligible first-touch `read_file`, `search_files`, or `terminal` read/search calls outside the startup root can insert one passive `_codegraph_hint` JSON member per session and canonical repository (or a one-time unindexed Git notice; non-Git paths stay silent). On current Hermes hosts, passive first-touch discovery on `read_file` requires an absolute path (relative `read_file` paths remain byte-identical unless the host supplies a verified effective base). `read_file` is never blocked and file content remains unchanged.

## Search nudge

When a `search_files` or qualifying terminal `grep`/`rg`/`ag`/`ack` call is a conservative symbol lookup (one identifier, or an alternation of identifiers such as `pollOrders|startPolling`) inside an indexed repository (including allowlisted wrappers and stdin-filter pipelines such as `| head`), the plugin inserts one advisory `_codegraph_nudge` string field into the result JSON while preserving any trailing `agents-md-injector` footer. The search still runs and returns its complete result; nothing is blocked.

The nudge is limited to three annotations per session and repository by default (`_CAP = 3`, configurable via `plugins.entries.codegraph.settings.nudge_cap` or `CODEGRAPH_NUDGE_CAP`; `0` disables symbol nudges; `_codegraph_hint` does not spend a symbol tier). A `codegraph` call resets the streak but does not replenish the lifetime cap. Other regex, multi-word, filename, config/text, unsupported redirects/pipes, and non-indexed symbol searches skip `_codegraph_nudge`; in a shell command, one non-symbol search leg skips the whole call. The classifier never expands `~` in a command or tool argument (the terminal's `HOME` is not visible to a tool middleware), so a `~` word skips the call, as does a `workdir` or `search_files` `path` starting with `~`; spell the path absolutely. `TERMINAL_CWD` is not a tool argument: on the local backend the host expands its `~` in the gateway process, so the classifier anchors relative paths there too.

See [docs/USAGE.md](docs/USAGE.md#search-nudge) for the exact grammar, passive hints, tiers, and skip classes.

## Compatibility

- `plugins.isolation: in_process` is the supported mode for eager registration and the prompt hint.
- Eager registration uses private Hermes core surfaces. If those surfaces change, the plugin logs one warning and leaves the tool as a normal deferred plugin tool; it does not fail plugin load.
- The plugin never starts an MCP server, needs no daemon, and does not auto-initialize or auto-sync an index (`init` and `sync` run only when an agent calls them).
- `read_file` is never blocked and file content remains unchanged; only eligible absolute first-touch native reads outside the startup root may receive one passive `_codegraph_hint` member on current Hermes.
- Hosted isolation cannot apply an in-process change to the main process, so the eager tool and prompt hint are not expected there.

## Documentation

- [Usage](docs/USAGE.md): modes, cwd resolution, output contract, prompt hint, and nudge details.
- [Development](docs/DEVELOPMENT.md): architecture, registration internals, testing, and release checks.
- [Design contract](docs/DESIGN-CONTRACT.md): design constraints and acceptance criteria.
- [Security](SECURITY.md): private vulnerability reporting and security-sensitive areas.

## License

MIT. See [LICENSE](LICENSE).
