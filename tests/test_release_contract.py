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


def test_usage_quotes_the_live_advisory_wording(load_plugin):
    nudge = load_plugin("nudge")
    usage = (REPO_ROOT / "docs/USAGE.md").read_text(encoding="utf-8")
    lines = usage.splitlines()
    for name in ("T1", "T2", "T3"):
        text = getattr(nudge, name)
        assert "|" not in text and "`" not in text
        rows = [line for line in lines if line.startswith(f"| {name} |")]
        assert len(rows) == 1, f"docs/USAGE.md needs exactly one {name} tier row"
        cells = [cell.strip() for cell in rows[0].strip().strip("|").split("|")]
        assert len(cells) == 3 and cells[0] == name, f"docs/USAGE.md {name} row is not a three-cell tier row"
        assert cells[2] == f"`{text}`", f"docs/USAGE.md {name} row is stale"
    # Each bullet quotes exactly one emitted string, and it is the live one.
    quoted = re.compile(r'`("[^`]*")`')
    heading, advisory = nudge._INDEXED_HINT.split("\n")
    emits = next((i for i, line in enumerate(lines) if "Indexed cross-repo touch" in line), None)
    assert emits is not None, "docs/USAGE.md has no indexed cross-repo touch bullet"
    assert quoted.findall(lines[emits + 1]) == [f'"{heading}\\n{advisory}"'], \
        "docs/USAGE.md indexed hint text is stale"
    suffix = nudge._READ_HINT[len(nudge._INDEXED_HINT):]
    assert quoted.findall(lines[emits + 2]) == [f'"{suffix}"'], "docs/USAGE.md read hint suffix is stale"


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
