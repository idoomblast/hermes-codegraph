"""Release parity and documentation contract checks for CodeGraph v0.2.0."""

import re
from pathlib import Path

from markdown_it import MarkdownIt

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
    # One unindexed notice for every profile; the per-profile split is gone.
    assert "Every profile receives the same notice" in usage_text
    assert "mode=init" in usage_text and "`not_a_git_repo`" in usage_text
    for stale in ("read-only profile:", "native search and read tools", "never suggesting codegraph init"):
        assert stale not in usage_norm, f"docs/USAGE.md retains the old unindexed notice: {stale}"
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


def _rendered(rel):
    """What a CommonMark + GFM-table renderer shows for one document, block by block.

    Returns ``(heading_path, kind, data)`` in document order. ``heading_path`` is the tuple of
    enclosing heading titles below the document title. Kinds:

    - ``table``: ``{"header": [...], "rows": [[...], ...], "source": [raw lines]}``
    - ``item``: ``(depth, first_line_text)`` for a list item
    - ``para``: paragraph text outside a list item
    - ``code``: fenced or indented code (literal text)
    - ``html``: raw HTML
    - ``quote``: a blockquote opening (its contents are also reported, unmarked)
    - ``title``: a level-1 heading
    """
    text = (REPO_ROOT / rel).read_text(encoding="utf-8")
    tokens = MarkdownIt("commonmark").enable("table").parse(text)
    path, blocks, depth, i = [], [], 0, 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.type == "heading_open":
            level = int(tok.tag[1])
            if level == 1:
                blocks.append(((), "title", tokens[i + 1].content))
            # The document title (h1) is not part of a section path.
            path = [p for p in path if p[0] < level] + ([(level, tokens[i + 1].content)] if level > 1 else [])
        elif tok.type == "list_item_open":
            depth += 1
            if tokens[i + 1].type == "paragraph_open":
                blocks.append((tuple(t for _, t in path), "item", (depth, tokens[i + 2].content)))
                i += 3
                continue
        elif tok.type == "list_item_close":
            depth -= 1
        elif tok.type == "paragraph_open" and depth == 0:
            blocks.append((tuple(t for _, t in path), "para", tokens[i + 1].content))
        elif tok.type in ("fence", "code_block"):
            blocks.append((tuple(t for _, t in path), "code", tok.content))
        elif tok.type == "blockquote_open":
            blocks.append((tuple(t for _, t in path), "quote", None))
        elif tok.type == "html_block":
            blocks.append((tuple(t for _, t in path), "html", tok.content))
        elif tok.type == "inline" and any(child.type == "html_inline" for child in tok.children or ()):
            blocks.append((tuple(t for _, t in path), "html", tok.content))
        elif tok.type == "table_open":
            # ``source`` keeps the table's own Markdown lines: a renderer silently drops cells
            # beyond the header count, so the source is checked too.
            source = text.splitlines()[tok.map[0]:tok.map[1]]
            table, row, head = {"header": [], "rows": [], "source": source}, None, False
            while tokens[i].type != "table_close":
                kind = tokens[i].type
                if kind == "thead_open":
                    head = True
                elif kind == "thead_close":
                    head = False
                elif kind == "tr_open":
                    row = []
                elif kind == "inline":
                    row.append(tokens[i].content)
                elif kind == "tr_close":
                    if head:
                        table["header"] = row
                    else:
                        table["rows"].append(row)
                i += 1
            blocks.append((tuple(t for _, t in path), "table", table))
        i += 1
    return blocks


def _section_text(blocks, heading_path):
    """Rendered prose (paragraphs and list items, never code) under one heading path."""
    n = len(heading_path)
    return "\n".join(data if kind == "para" else data[1] for path, kind, data in blocks
                     if path[:n] == heading_path and kind in ("para", "item"))


_TIERS_PATH = ("Search nudge", "Tiers, reset, and cap")
_HINT_PATH = ("Passive first-touch hints (`_codegraph_hint`)", "Lazy cross-repo discovery vs unindexed Git status")
_INDEXED_BULLET = "**Indexed cross-repo touch (`_codegraph_hint`):**"


def test_docs_render_one_title_and_no_raw_html_or_blockquotes():
    # Raw HTML (a comment, a <details>) can hide what the checks read, a blockquote can present
    # quoted text as if it were the guide's own, and a second title restarts every section path.
    # None of the four documents uses them, so they are refused outright.
    for name in ("README.md", "docs/USAGE.md", "docs/DEVELOPMENT.md", "docs/DESIGN-CONTRACT.md"):
        kinds = [kind for _, kind, _ in _rendered(name)]
        assert kinds.count("title") == 1, f"{name} must render exactly one level-1 title"
        assert "html" not in kinds and "quote" not in kinds, f"{name} renders raw HTML or a blockquote"


def test_usage_tier_table_is_exactly_the_live_wording(load_plugin):
    nudge = load_plugin("nudge")
    blocks = _rendered("docs/USAGE.md")
    expected = []
    for name in ("T1", "T2", "T3"):
        text = getattr(nudge, name)
        assert "|" not in text and "`" not in text
        expected.append([name, _TIER_WHEN[name], f"`{text}`"])
    tier_tables = [(path, data) for path, kind, data in blocks
                   if kind == "table" and data["header"] == ["Tier", "When", "Text"]]
    assert len(tier_tables) == 1, "docs/USAGE.md must render exactly one tier table"
    path, table = tier_tables[0]
    assert path == _TIERS_PATH, f"the tier table renders under {path}, not {_TIERS_PATH}"
    assert table["rows"] == expected, "the rendered tier table must be exactly one row per live tier"
    # A renderer drops cells beyond the header count, so count the source cells as well: every
    # source line of the table holds exactly three cells (escaped pipes are not separators).
    for line in table["source"]:
        body = line.strip()
        body = body[1:] if body.startswith("|") else body
        body = body[:-1] if body.endswith("|") and not body.endswith("\\|") else body
        cells = re.split(r"(?<!\\)\|", body)
        assert len(cells) == 3, f"tier table line {line!r} must have exactly three cells"
    # No other rendered table row, paragraph or list item may define a tier. Copy/paste and bad
    # merges add ordinary rows (`| `T2` | stale |`, or a `Tier` column after a timing column),
    # paragraphs (`T2:` / `**T2:**`) and bullets (`- **T2**: stale`) that a renderer happily
    # displays; only the live table may carry them. Incidental references (`... when T2 fires`)
    # stay allowed: only a label-led definition form is rejected.
    def _visible(cell):
        return cell.replace("`", "").replace("*", "").strip()

    for path, kind, data in blocks:
        if kind == "table" and data is not table:
            assert not any(re.fullmatch(r"T[1-9]", _visible(cell))
                           for row in data["rows"] if row for cell in row), path
        elif kind in ("para", "item"):
            text = data if kind == "para" else data[1]
            assert not re.search(r"(?m)^\|?\s*T[1-9]\s*\|", text), f"a tier row renders as text under {path}"
            bare = text.replace("`", "").replace("*", "")
            assert not re.search(r"(?m)^\s*T[1-9]\s*(?::|\||—)\s", bare), \
                f"a tier definition renders as text under {path}"


def test_usage_quotes_the_live_hint_at_its_emission_point(load_plugin):
    nudge = load_plugin("nudge")
    blocks = _rendered("docs/USAGE.md")
    heading, advisory = nudge._INDEXED_HINT.split("\n")
    emitted = f'`"{heading}\\n{advisory}"`'
    items = [(i, path) for i, (path, kind, data) in enumerate(blocks)
             if kind == "item" and data == (1, _INDEXED_BULLET)]
    assert len(items) == 1, "docs/USAGE.md must render exactly one indexed cross-repo touch bullet"
    index, path = items[0]
    assert path == _HINT_PATH, f"the indexed hint bullet renders under {path}, not {_HINT_PATH}"
    children = [data[1] for _, kind, data in blocks[index + 1:index + 3] if kind == "item" and data[0] == 2]
    assert len(children) == 2, "the indexed hint bullet needs its two emission sub-bullets"
    assert children[0] == (
        "On `read_file`, `search_files`, or a terminal search outside the session's startup root "
        "(and unseen in `observed_startup`), the plugin emits " + emitted
        + " (a heading line, then the advisory) once per `(session_id, canonical_repo)`."
    ), "docs/USAGE.md indexed hint emission bullet is stale"
    read_prefix = ("On a qualifying terminal read (`cat`, `head`, `tail`, `sed`, `awk`, `less`, `more`, `bat`, `nl`), "
                   "including inside an indexed startup root, the plugin emits the same indexed hint plus `\"")
    read_tail = "\"` once per `(session_id, canonical_repo)`."
    assert children[1].startswith(read_prefix) and children[1].endswith(read_tail), \
        "docs/USAGE.md shell-read emission bullet is stale"
    documented_suffix = children[1][len(read_prefix):-len(read_tail)]
    assert nudge._READ_HINT == nudge._INDEXED_HINT + documented_suffix, \
        "the live shell-read hint must be the documented indexed hint plus the documented suffix"
    # Each live string is shown exactly once: no stale primary beside a live aside, no fenced copy.
    # Count the DISPLAYED advisory and suffix (whatever Markdown quoting a copy uses: code span,
    # bold, or bare text), not one exact spelling — an unquoted "for reference" copy must fail too.
    usage = (REPO_ROOT / "docs/USAGE.md").read_text(encoding="utf-8")
    shown = usage.replace("`", "").replace("*", "")
    # The document spells the newline literally inside the quoted hint (`...\n...`), so the
    # needle does too; `*` is stripped from the needle for the same reason as from `shown`.
    needle = (heading + "\\n" + advisory).replace("*", "")
    assert shown.count(needle) == 1, "the indexed hint renders more than once"
    # The suffix is counted over rendered prose only: the fenced startup-prompt example in the
    # hint section shows the same sentence on a different surface (index-hint, not middleware).
    prose = "\n".join(data if kind == "para" else data[1] for _, kind, data in blocks
                      if kind in ("para", "item"))
    assert prose.replace("`", "").replace("*", "").count(documented_suffix) == 1, \
        "the documented shell-read suffix renders more than once in prose"


_TILDE_RULE = "never expands `~`"
_TILDE_SKIP = "a `~` word skips the call"
# Every sentence of these docs that mentions `~` (outside code fences), verbatim. Changing what any
# of them says about tilde must update this pin, so a sentence promising an expansion cannot slip in
# beside the rule, and the workdir/path coverage cannot be dropped silently.
_TILDE_SENTENCES = {
    "README.md": [
        "`~` in these tool arguments expands from the gateway process `HOME` (the search classifier below never expands `~` in the commands and arguments it reads).",
        "The classifier never expands `~` in a command or tool argument (the terminal's `HOME` is not visible to a tool middleware), so a `~` word skips the call, as does a `workdir` or `search_files` `path` starting with `~`;",
        "`TERMINAL_CWD` is not a tool argument: on the local backend the host expands its `~` in the gateway process, so the classifier anchors relative paths there too."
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
        "It never expands `~` in a command or tool argument, so a `~` word skips the call (also a `workdir` or `search_files` `path` starting with `~`);",
        "a `~` in `TERMINAL_CWD`, which is not a tool argument, expands from the process `HOME` as the host expands it on the local backend."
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


_CLASSIFIER_SECTIONS = {
    # The section of each document that describes the search classifier (rendered prose only).
    "README.md": ("Search nudge",),
    "docs/USAGE.md": ("Search nudge", "Accepted grammar"),
    "docs/DEVELOPMENT.md": ("Static shell inspection and path resolution",),
}


def _classifier_section(name):
    blocks = _rendered(name)
    if name == "docs/DESIGN-CONTRACT.md":
        items = [data[1] for path, kind, data in blocks if kind == "item"
                 and path == ("Tests",) and data[1].startswith("Static shell inspection ")]
        assert len(items) == 1, "docs/DESIGN-CONTRACT.md lost its static shell inspection test item"
        return items[0]
    section = _section_text(blocks, _CLASSIFIER_SECTIONS[name])
    assert section, f"{name} lost its {_CLASSIFIER_SECTIONS[name][-1]!r} section"
    return section


# The local-process `TERMINAL_CWD` exception must live IN the classifier prose of its owning
# section (or the design-contract test item), not merely somewhere in the document: a bare
# `TERMINAL_CWD` reference beside a relocated exception must fail.
_CWD_EXCEPTION = {
    "README.md": "expands its `~` in the gateway process",
    "docs/USAGE.md": "expands its `~` with `os.path.expanduser`",
    "docs/DEVELOPMENT.md": "expanded from the process `HOME`",
    "docs/DESIGN-CONTRACT.md": "expands from the process `HOME`",
}


def test_docs_state_that_tilde_skips_the_call():
    # The plugin never sees the terminal's HOME, so no document may promise a tilde expansion.
    # (The `codegraph` tool's own `repo`/`path` arguments are a separate surface, so the rule
    # is checked in the rendered section describing the search classifier, never in code.)
    for name in ("README.md", "docs/USAGE.md", "docs/DEVELOPMENT.md", "docs/DESIGN-CONTRACT.md"):
        section = _classifier_section(name)
        for phrase in (_TILDE_RULE, _TILDE_SKIP, "`TERMINAL_CWD`"):
            assert phrase in section, f"{name} must state {phrase!r} where it describes the classifier"
        assert _CWD_EXCEPTION[name].replace("`", "") in section.replace("`", ""), \
            f"{name} moved the local-process `TERMINAL_CWD` exception out of its classifier section"
        text = (REPO_ROOT / name).read_text(encoding="utf-8")
        assert _tilde_sentences(text) == _TILDE_SENTENCES[name], f"{name}: a sentence about `~` changed"
        norm = _normalize(text)
        for stale in ("canonical-home", "canonical home", "call environment's home", "call-environment home",
                      "~/ expansion"):
            assert stale not in norm, f"{name} still documents tilde expansion ({stale!r})"


_EXCLUSIONS = ("Search nudge", "Exclusions and skip classes")


def _exclusion_items(blocks, subsection):
    return [data[1] for path, kind, data in blocks if kind == "item" and path == _EXCLUSIONS + (subsection,)]


def test_usage_puts_the_tilde_rule_under_skipped_calls():
    blocks = _rendered("docs/USAGE.md")
    skipped, passive = _exclusion_items(blocks, "Skipped calls"), _exclusion_items(blocks, "No symbol tier")
    assert any(_TILDE_RULE in item for item in skipped), "the tilde rule must be a Skipped calls item"
    assert not any(_TILDE_RULE in item for item in passive)
    # Nothing under the exclusions heading but outside its two subsections may carry the rule.
    loose = [data for path, kind, data in blocks if path == _EXCLUSIONS and kind in ("para", "item")]
    assert not any(_TILDE_RULE in (data if isinstance(data, str) else data[1]) for data in loose)


def test_usage_exclusions_keep_passive_touches_out_of_the_skipped_class():
    blocks = _rendered("docs/USAGE.md")
    skipped, passive = _exclusion_items(blocks, "Skipped calls"), _exclusion_items(blocks, "No symbol tier")
    assert skipped and passive, "docs/USAGE.md must separate skipped calls from passive touches"
    intro = _section_text(blocks, _EXCLUSIONS + ("Skipped calls",))
    assert "No `_codegraph_nudge` or `_codegraph_hint` is added" in intro
    for touch in ('`target="files"`', "`files_only`", "`count`", "text pattern", "Unindexed Git",
                  "Static terminal reads"):
        assert not any(touch in item for item in skipped), f"{touch} is a passive touch, not a skipped call"
        assert any(touch in item for item in passive), f"{touch} is missing from the no-symbol-tier class"
    loose = [data for path, kind, data in blocks if path == _EXCLUSIONS and kind == "item"]
    assert loose == [], "every exclusion must sit under Skipped calls or No symbol tier"


# The bold lead label of every Skipped calls bullet, and one identifying substring per No symbol
# tier bullet. Every exclusion's class is pinned: a moved bullet (copy/paste, bad merge) must
# change this pin, so the guide cannot quietly reclassify what the plugin does.
_SKIPPED_LEADS = (
    "Remote, dynamic, or malformed syntax",
    "Unsupported redirections and pipelines",
    "Ambiguous or restricted paths",
    "Terminal non-symbol searches",
    "Config vetoes",
    "Non-Git targets",
)
_PASSIVE_KEYS = (
    "`search_files` with a text pattern",
    "Static terminal reads",
    "Unindexed Git repositories",
)


def test_usage_exclusion_classes_are_pinned_for_every_bullet():
    blocks = _rendered("docs/USAGE.md")
    skipped, passive = _exclusion_items(blocks, "Skipped calls"), _exclusion_items(blocks, "No symbol tier")
    leads = [m.group(1) if (m := re.match(r"\*\*(.+?):\*\*", item)) else None for item in skipped]
    assert None not in leads, "a Skipped calls bullet lost its bold lead label"
    assert sorted(leads) == sorted(_SKIPPED_LEADS), f"Skipped calls bullets changed: {leads}"
    assert len(passive) == len(_PASSIVE_KEYS), f"No symbol tier has {len(passive)} items"
    for key in _PASSIVE_KEYS:
        assert any(key in item for item in passive), f"passive touch missing from No symbol tier: {key}"
        assert not any(key in item for item in skipped), f"passive touch moved into Skipped calls: {key}"
    for lead in _SKIPPED_LEADS:
        assert not any(lead in item for item in passive), f"skipped exclusion moved into the passive class: {lead}"
    # Clause ownership, not just bullet labels: a veto can ride into a passive bullet without the
    # bullet's label changing. The config vetoes must stay skipped-only.
    for veto in ("config word in any looked-up name", "config/text file name"):
        assert not any(veto in item for item in passive), f"skipped-call veto moved into the passive class: {veto}"
    stray = [data[1] for path, kind, data in blocks
             if kind == "item" and path[:len(_EXCLUSIONS)] == _EXCLUSIONS
             and path not in (_EXCLUSIONS + ("Skipped calls",), _EXCLUSIONS + ("No symbol tier",))]
    assert stray == [], f"exclusion items under an unexpected subsection: {stray}"


def test_development_routing_paragraph_allows_identifier_alternations():
    development = (REPO_ROOT / "docs/DEVELOPMENT.md").read_text(encoding="utf-8")
    routing = next(line for line in development.splitlines() if "apply `_codegraph_nudge`" in line)
    norm = _normalize(routing)
    assert "single" not in norm, "routing paragraph still restricts nudges to a single symbol"
    assert "alternation" in norm and "first alternative" in norm
