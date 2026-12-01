"""Release parity and documentation contract checks for CodeGraph v0.2.0."""

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("`", "")).strip().lower()


def _section(text: str, heading: str) -> str:
    pattern = re.compile(
        rf"(?ms)^## {re.escape(heading)}\s*\n(.*?)(?=^## |\Z)"
    )
    match = pattern.search(text)
    assert match is not None, f"Missing '## {heading}' section"
    return match.group(1)


def test_v020_manifest_versions_and_runtime_constraints():
    plugin_yaml = (REPO_ROOT / "plugin.yaml").read_text(encoding="utf-8")
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")

    manifest_versions = re.findall(r"(?m)^version:\s*(\S+)\s*$", plugin_yaml)
    assert manifest_versions == ["0.2.0"]
    assert re.search(r"(?m)^provides_tools:\s*\[codegraph\]\s*$", plugin_yaml)
    assert re.search(
        r"(?m)^provides_middleware:\s*\[tool_execution\]\s*$", plugin_yaml
    )

    project_match = re.search(
        r"(?ms)^\[project\]\s*\n(.*?)(?=^\[|\Z)", pyproject
    )
    assert project_match is not None, "Missing [project] table in pyproject.toml"
    project_body = project_match.group(1)

    project_versions = re.findall(
        r'(?m)^version\s*=\s*"([^"]+)"\s*$', project_body
    )
    assert project_versions == ["0.2.0"]
    assert re.search(
        r'(?m)^requires-python\s*=\s*">=3\.9"\s*$', project_body
    )
    assert re.search(r"(?m)^dependencies\s*=\s*\[\]\s*$", project_body)


def test_v020_docs_describe_passive_hints_and_preserve_read_file_contract():
    doc_paths = (
        "docs/DESIGN-CONTRACT.md",
        "docs/DEVELOPMENT.md",
        "docs/USAGE.md",
        "README.md",
    )
    stale_phrases = (
        "never blocked, rewritten, or nudged",
        "never rewritten, blocked, or nudged",
        "do not block, rewrite, or nudge",
        "read_file is never nudged",
        "without .codegraph/codegraph.db is silent",
        "piped, redirected, and unindexed searches are skipped",
        "rejects pipes, redirects, and regex",
        "unindexed, marker-only, or multi-root targets are quiet",
        "v0.1",
    )

    loaded = {}
    for rel in doc_paths:
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        norm = _normalize(text)
        loaded[rel] = (text, norm)

        assert "_codegraph_hint" in text, f"{rel} missing _codegraph_hint"
        assert "first-touch" in norm or "first touch" in norm, (
            f"{rel} missing first-touch passive hint behavior"
        )
        assert "read_file" in text, f"{rel} missing read_file"
        assert "never blocked" in norm or "never blocks" in norm, (
            f"{rel} must state read_file is never blocked"
        )
        assert "content" in norm and (
            "unchanged" in norm
            or "never changed" in norm
            or "byte-identical" in norm
        ), f"{rel} must state read_file content remains unchanged"
        assert "unindexed" in norm and "git" in norm and "non-git" in norm, (
            f"{rel} must distinguish unindexed Git status from non-Git"
        )
        assert "silent" in norm or "quiet" in norm, (
            f"{rel} must state non-Git repositories stay silent"
        )
        assert (
            ("no automatic" in norm or "never auto-" in norm or "auto-init" in norm)
            and "sync" in norm
        ), f"{rel} must state no automatic init or sync"

        for phrase in stale_phrases:
            assert phrase not in norm, f"{rel} retains stale claim: {phrase}"

    usage_text, usage_norm = loaded["docs/USAGE.md"]
    assert "Instructions from:" in usage_text
    assert r"\n\n---\n\nInstructions from:" in usage_text
    for profile in (
        "explorer",
        "reviewer",
        "plan-reviewer",
        "librarian",
        "oracle",
    ):
        assert profile in usage_text, f"docs/USAGE.md missing profile {profile}"
    assert (
        "relative" in usage_norm
        and "verified" in usage_norm
        and "native" in usage_norm
        and "base" in usage_norm
    ), "docs/USAGE.md must state verified-base requirement for relative native reads"


def test_v020_contributing_allows_only_the_passive_native_read_hint():
    contributing = (REPO_ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    norm_all = _normalize(contributing)
    assert "do not block, rewrite, or nudge" not in norm_all

    constraints = _section(contributing, "Design constraints")
    norm = _normalize(constraints)

    assert "_codegraph_hint" in constraints
    assert "one additive" in norm
    assert "per session" in norm and "canonical indexed repo" in norm
    assert "first-touch" in norm or "first touch" in norm
    assert "never blocks read_file" in norm
    assert "content" in norm and (
        "unchanged" in norm or "changes its content" in norm or "never changes" in norm
    )
    assert "tier" in norm
    assert (
        "relative" in norm
        and "verified" in norm
        and "byte-identical" in norm
    )


_TIER_WHEN = {
    "T1": "First qualifying search after a reset",
    "T2": "Second consecutive qualifying search",
    "T3": "Third consecutive qualifying search",
}


def _usage_section(usage, heading):
    """Body of one ``### heading`` section of docs/USAGE.md (up to the next heading)."""
    marker = f"\n### {heading}\n"
    assert usage.count(marker) == 1, f"docs/USAGE.md needs exactly one '### {heading}' section"
    return re.split(r"\n#{1,6} ", usage.split(marker, 1)[1], maxsplit=1)[0]


def test_usage_tier_table_is_exactly_the_live_wording(load_plugin):
    nudge = load_plugin("nudge")
    usage = (REPO_ROOT / "docs/USAGE.md").read_text(encoding="utf-8")
    section = _usage_section(usage, "Tiers, reset, and cap")
    # Every table-shaped line in the section, whatever its spacing or cell count.
    table = [line for line in section.splitlines() if line.lstrip().startswith("|")]
    expected = ["| Tier | When | Text |", "| --- | --- | --- |"]
    for name in ("T1", "T2", "T3"):
        text = getattr(nudge, name)
        assert "|" not in text and "`" not in text
        expected.append(f"| {name} | {_TIER_WHEN[name]} | `{text}` |")
    assert table == expected, "docs/USAGE.md tier table must be exactly one three-cell row per live tier"
    # A tier name may not appear as a row anywhere else in the guide, in any spacing.
    rows = [line for line in usage.splitlines() if re.match(r"\s*\|\s*T[1-9]\s*\|", line)]
    assert rows == expected[2:], "docs/USAGE.md has a tier row outside the tier table"


def test_usage_quotes_the_live_hint_at_its_emission_point(load_plugin):
    nudge = load_plugin("nudge")
    usage = (REPO_ROOT / "docs/USAGE.md").read_text(encoding="utf-8")
    heading, advisory = nudge._INDEXED_HINT.split("\n")
    suffix = nudge._READ_HINT[len(nudge._INDEXED_HINT):]
    emitted = f'`"{heading}\\n{advisory}"`'
    read_suffix = f'`"{suffix}"`'
    expected = [
        "- **Indexed cross-repo touch (`_codegraph_hint`):**",
        "  - On `read_file`, `search_files`, or a terminal search outside the session's startup root "
        "(and unseen in `observed_startup`), the plugin emits " + emitted
        + " (a heading line, then the advisory) once per `(session_id, canonical_repo)`.",
        "  - On a qualifying terminal read (`cat`, `head`, `tail`, `sed`, `awk`, `less`, `more`, `bat`, `nl`), "
        "including inside an indexed startup root, the plugin emits the same indexed hint plus " + read_suffix
        + " once per `(session_id, canonical_repo)`.",
    ]
    lines = usage.splitlines()
    starts = [i for i, line in enumerate(lines) if line == expected[0]]
    assert len(starts) == 1, "docs/USAGE.md needs exactly one indexed cross-repo touch bullet"
    assert lines[starts[0]:starts[0] + 3] == expected, "docs/USAGE.md emission bullets are stale"
    # Each live string is quoted exactly once in the guide: no stale primary with a live aside.
    assert usage.count(emitted) == 1 and usage.count(read_suffix) == 1


_TILDE_RULE = "never expands `~`"
_TILDE_SKIP = "a `~` word skips the call"
# Every sentence of these docs that mentions `~` (outside code fences), verbatim. Changing what any
# of them says about tilde must update this pin, so a sentence promising an expansion cannot slip in
# beside the rule, and the workdir/path coverage cannot be dropped silently.
_TILDE_SENTENCES = {
    "README.md": [
        "`~` in these tool arguments expands from the gateway process `HOME` (the search classifier below never expands `~` in the commands and arguments it reads).",
        "The classifier never expands `~` in a command or tool argument (the terminal's `HOME` is not visible to a tool middleware), so a `~` word skips the call, as does a `workdir` or `search_files` `path` starting with `~`;"
    ],
    "docs/USAGE.md": [
        "`~` in these tool arguments expands from the gateway process `HOME` (the search classifier never expands `~` in the commands and arguments it reads;",
        "`path` (default `.`) does not start with `~` and is not a config/text-only path or glob;",
        "- **Tilde:** The classifier never expands `~` in a command or tool argument: Bash expands it from the terminal's own `HOME`, which a tool middleware is never given, so a `~` word skips the call.",
        "This covers any unquoted `~` in a command word (at a word start, mid-word, or after `=` or `:`), a `workdir` starting with `~`, and a `search_files` `path` starting with `~`.",
        "Bash never expands a quoted or escaped `~`, or one in a `#` comment or a heredoc body, so these stay ordinary text.",
        "`TERMINAL_CWD` is not a tool argument: on the local backend the host expands its `~` with `os.path.expanduser` in the gateway process, so the classifier anchors relative paths there too.",
        "`$`, `` ` ``, subshells `()`, brace expansions `{}`, any unquoted `~`, a `workdir` or `search_files` `path` starting with `~` (the classifier never expands `~` in a command or tool argument, so a `~` word skips the call;"
    ],
    "docs/DEVELOPMENT.md": [
        "The classifier never expands `~` in a command or tool argument: Bash expands it from the terminal's own `HOME`, and the host passes a tool middleware no environment (every `run_tool_execution_middleware` caller sends identity fields only), so the gateway's process `HOME` would be a guess.",
        "Any unquoted `~` in a word therefore raises (a superset of the word-start and assignment positions Bash expands;",
        "`#` comments and heredoc bodies are skipped before words are read, and Bash never expands `~` there), and `_terminal_workdir` and `_search_files_path` refuse a `workdir` or `path` starting with `~` the same way;",
        "a `~` word skips the call.",
        "A `~` in `TERMINAL_CWD` is still expanded from the process `HOME`: on the local backend the host expands that variable with `os.path.expanduser` in the gateway process too, so the same `TERMINAL_CWD` value names the same directory in both.",
        "Rejects `()`, `$`, `` ` ``, `{}`, `\\r`, `~`, unquoted `*?[]` outside `--include=`, numeric input FDs (`0<`), and unsupported redirections (`<`, `>`)."
    ],
    "docs/DESIGN-CONTRACT.md": [
        "It never expands `~` in a command or tool argument, so a `~` word skips the call (also a `workdir` or `search_files` `path` starting with `~`)."
    ]
}


def _tilde_sentences(text):
    sentences, fence = [], False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fence = not fence
            continue
        if fence or "~" not in line:
            continue
        sentences += [part for part in re.split(r"(?<=[.;])\s+", line.strip()) if "~" in part]
    return sentences


def test_docs_state_that_tilde_skips_the_call():
    # The plugin never sees the terminal's HOME, so no document may promise a tilde expansion.
    # (The `codegraph` tool's own `repo`/`path` arguments are a separate surface, so the rule
    # is checked in the section describing the search classifier, not anywhere in the file.)
    sections = {
        "README.md": ("\n## Search nudge\n", "\n## "),
        "docs/USAGE.md": ("\n### Accepted grammar\n", "\n### "),
        "docs/DEVELOPMENT.md": ("\n## Static shell inspection and path resolution\n", "\n## "),
        "docs/DESIGN-CONTRACT.md": ("\n5. Static shell inspection ", "\n6. "),
    }
    for name, (start, end) in sections.items():
        text = (REPO_ROOT / name).read_text(encoding="utf-8")
        assert text.count(start) == 1, f"{name} lost its {start.strip()!r} section"
        section = text.split(start, 1)[1].split(end, 1)[0]
        assert _TILDE_RULE in section and _TILDE_SKIP in section, \
            f"{name} must state in {start.strip()!r} that the classifier {_TILDE_RULE} and that {_TILDE_SKIP}"
        assert _tilde_sentences(text) == _TILDE_SENTENCES[name], f"{name}: a sentence about `~` changed"
        norm = _normalize(text)
        for stale in ("canonical-home", "canonical home", "call environment's home", "call-environment home",
                      "~/ expansion"):
            assert stale not in norm, f"{name} still documents tilde expansion ({stale!r})"


def test_usage_puts_the_tilde_rule_under_skipped_calls():
    usage = (REPO_ROOT / "docs/USAGE.md").read_text(encoding="utf-8")
    section = usage.split("\n### Exclusions and skip classes\n", 1)[1].split("\n### ", 1)[0]
    skipped, _, passive = section.partition("\n#### No symbol tier")
    assert _TILDE_RULE in skipped and _TILDE_RULE not in passive


def test_usage_exclusions_keep_passive_touches_out_of_the_skipped_class():
    usage = (REPO_ROOT / "docs/USAGE.md").read_text(encoding="utf-8")
    section = usage.split("\n### Exclusions and skip classes\n", 1)[1].split("\n### ", 1)[0]
    skipped, _, passive = section.partition("\n#### No symbol tier")
    assert "\n#### Skipped calls" in skipped and passive, \
        "docs/USAGE.md must separate skipped calls from passive touches"
    assert "No `_codegraph_nudge` or `_codegraph_hint` is added" in skipped
    for touch in ('`target="files"`', "`files_only`", "`count`", "text pattern", "Unindexed Git"):
        assert touch not in skipped, f"{touch} is a passive touch, not a skipped call"
        assert touch in passive, f"{touch} is missing from the no-symbol-tier class"


def test_development_routing_paragraph_allows_identifier_alternations():
    development = (REPO_ROOT / "docs/DEVELOPMENT.md").read_text(encoding="utf-8")
    routing = next(line for line in development.splitlines() if "apply `_codegraph_nudge`" in line)
    norm = _normalize(routing)
    assert "single" not in norm, "routing paragraph still restricts nudges to a single symbol"
    assert "alternation" in norm and "first alternative" in norm
