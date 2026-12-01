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
    for tier in (nudge.T1, nudge.T2, nudge.T3):
        assert f"`{tier}`" in usage, f"docs/USAGE.md tier table is stale: {tier!r}"
    heading, advisory = nudge._INDEXED_HINT.split("\n")
    assert f'"{heading}\\n{advisory}"' in usage, "docs/USAGE.md indexed hint text is stale"
