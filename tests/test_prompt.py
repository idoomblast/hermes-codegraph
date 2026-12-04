"""Contract tests for the conditional indexed-session prompt section."""

import sys
from types import MappingProxyType, ModuleType, SimpleNamespace

import pytest

HINT_LINES = [
    "# Exploring Codebase (MANDATORY)",
    "This repo has a CodeGraph index.",
    "**You must** call codegraph (query/explore/callers/callees/impact) BEFORE search_files, grep, "
    "or rg for symbol, definition, caller, callee or impact questions in this repo.",
    "Use read_file for full-file context.",
    "Use search_files or rg only for non-code files (*.md, *.yaml, *.json) or after codegraph "
    "returns nothing.",
]
CORE = ("read_file", "terminal", "web_search", "web_extract", "vision_analyze", "clarify")


def mark_indexed(directory):
    marker = directory / ".codegraph" / "codegraph.db"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("")
    return directory


def session_info(cwd):
    return MappingProxyType({
        "cwd": cwd,
        "profile_name": "prompt-profile",
        "session_id": "prompt-session",
    })


def test_indexed_session_cwd_renders_five_lines_under_400_chars(load_plugin, tmp_path):
    repo = mark_indexed(tmp_path / "repo")
    render = load_plugin("prompt").render_index_hint
    info = session_info(str(repo))
    before = dict(info)

    hint = render(info)

    assert hint.splitlines() == HINT_LINES
    assert hint.count("\n") == 4
    assert len(hint) < 400
    assert str(repo) not in hint
    assert "prompt-profile" not in hint
    assert "prompt-session" not in hint
    assert dict(info) == before


def test_nested_session_cwd_inherits_its_own_indexed_root(load_plugin, tmp_path):
    """A session opened inside an indexed repo must still learn it is indexed.

    The cwd need not be the repository root: ``apps/web`` in a monorepo is the
    same repository as the root, and the tool path already resolves it that way.
    """
    render = load_plugin("prompt").render_index_hint
    indexed = mark_indexed(tmp_path / "indexed")
    (indexed / ".git").mkdir()
    nested = indexed / "src" / "pkg"
    nested.mkdir(parents=True)
    deep = indexed / "apps" / "web"
    deep.mkdir(parents=True)

    for cwd in (indexed, indexed / "src", nested, deep):
        hint = render(session_info(str(cwd)))
        assert hint.splitlines() == HINT_LINES


def test_unindexed_session_cwd_returns_empty_even_with_an_indexed_parent(
    load_plugin, tmp_path,
):
    render = load_plugin("prompt").render_index_hint
    indexed = mark_indexed(tmp_path / "indexed")
    (indexed / ".git").mkdir()

    # Decoys outside any indexed repository stay silent: a bare ``.codegraph``
    # directory and a directory merely *named* ``codegraph.db`` are not indexes.
    bare_marker = tmp_path / "bare-marker"
    (bare_marker / ".codegraph").mkdir(parents=True)
    db_shaped = tmp_path / "db-shaped"
    (db_shaped / ".codegraph" / "codegraph.db").mkdir(parents=True)
    for cwd in (bare_marker, db_shaped):
        assert render(session_info(str(cwd))) == ""

    # A nested Git repository is a different repository from its indexed
    # ancestor: an indexed parent must not lend it startup guidance.
    vendored = indexed / "vendor"
    (vendored / ".git").mkdir(parents=True)
    assert render(session_info(str(vendored))) == ""


def test_indexed_hint_is_deduplicated_per_repository_root(load_plugin, tmp_path):
    """Sibling subdirectories share one advisory; the key is the repo root.

    The ``observed_startup`` key must be the repository root so the result
    policy's passive first-touch hint is suppressed for a repo the startup
    prompt already announced.
    """
    prompt = load_plugin("prompt")
    nudge = load_plugin("nudge")
    indexed = mark_indexed(tmp_path / "indexed")
    (indexed / ".git").mkdir()
    one = indexed / "apps" / "web"
    two = indexed / "packages" / "ui"
    one.mkdir(parents=True)
    two.mkdir(parents=True)
    state = nudge.AdvisoryState()

    assert prompt.render_index_hint(session_info(str(one)), advisory_state=state)
    root_key = ("prompt-session", str(indexed.resolve()))
    assert state.seen(nudge.OBSERVED_STARTUP, root_key)
    # A sibling subdirectory is the same repository: already observed.
    assert state.seen(nudge.OBSERVED_STARTUP, ("prompt-session", str(indexed.resolve())))
    assert prompt.render_index_hint(session_info(str(two)), advisory_state=state)
    # A different session is independent.
    other = {"cwd": str(two), "session_id": "other-session"}
    assert prompt.render_index_hint(other, advisory_state=state)
    assert state.seen(nudge.OBSERVED_STARTUP, ("other-session", str(indexed.resolve())))


def test_invalid_session_cwd_or_marker_probe_error_returns_empty(
    load_plugin, tmp_path, monkeypatch,
):
    render = load_plugin("prompt").render_index_hint
    paths = load_plugin("paths")
    indexed = mark_indexed(tmp_path / "indexed")
    monkeypatch.setenv("TERMINAL_CWD", str(indexed))
    monkeypatch.chdir(indexed)
    malformed = (
        None,
        [],
        {},
        MappingProxyType({}),
        {"cwd": None},
        {"cwd": 7},
        {"cwd": b"/tmp"},
        {"cwd": ""},
        {"cwd": "   "},
        {"cwd": "relative/repo"},
        {"cwd": str(indexed) + "\x00suffix"},
    )
    for info in malformed:
        assert render(info) == ""
    assert render({}, inspect=lambda directory: paths.inspect_repo(tmp_path)) == ""

    def failing_probe(directory):
        raise OSError("probe failed")

    assert render(session_info(str(indexed)), inspect=failing_probe) == ""

    unindexed = tmp_path / "unindexed"
    unindexed.mkdir()
    assert render(session_info(str(unindexed))) == ""


class FakeToolsets(ModuleType):
    """Minimal mutable host surface so eager registration succeeds deterministically."""

    def __init__(self):
        super().__init__("toolsets")
        self._HERMES_CORE_TOOLS = list(CORE)
        self.TOOLSETS = {"hermes-cli": {"tools": list(CORE)}}
        self._resolve_toolset_memo = {}


class FakeModelTools(ModuleType):
    def __init__(self):
        super().__init__("model_tools")
        self.clears = 0

    def _clear_tool_defs_cache(self):
        self.clears += 1


class ToolContext:
    """B-only stub for a host without prompt sections."""

    def __init__(self, *, accept=True):
        self.tools = []
        self.accept = accept

    def register_tool(self, *, name, toolset, schema, handler, override=False):
        assert override is False
        self.tools.append((name, toolset))
        return object() if self.accept else None


class PromptContext(ToolContext):
    def __init__(self, *, accept=True, prompt_error=None):
        super().__init__(accept=accept)
        self.prompt_error = prompt_error
        self.prompt_sections = []

    def register_system_prompt_section(
        self, id, content, *, position="after_memory", max_chars=2000,
    ):
        if self.prompt_error is not None:
            raise self.prompt_error
        self.prompt_sections.append({
            "id": id, "content": content, "position": position, "max_chars": max_chars,
        })
        return object()


@pytest.fixture
def host(monkeypatch):
    toolsets = FakeToolsets()
    model_tools = FakeModelTools()
    monkeypatch.setitem(sys.modules, "toolsets", toolsets)
    monkeypatch.setitem(sys.modules, "model_tools", model_tools)
    return SimpleNamespace(toolsets=toolsets, model_tools=model_tools)


def test_registers_one_callable_after_memory_and_keeps_eager_tool(load_plugin, host, tmp_path):
    plugin = load_plugin()
    ctx = PromptContext()

    plugin.register(ctx)

    assert [name for name, _ in ctx.tools] == ["codegraph"]
    assert len(ctx.prompt_sections) == 1
    section = ctx.prompt_sections[0]
    assert section["id"] == "codegraph.index-hint"
    assert callable(section["content"])
    repo = mark_indexed(tmp_path / "repo")
    assert section["content"](session_info(str(repo))) == "\n".join(HINT_LINES)
    assert section["position"] == "after_memory"
    assert section["max_chars"] == 400
    assert "codegraph" in host.toolsets._HERMES_CORE_TOOLS


@pytest.mark.parametrize("git_file", [False, True])
@pytest.mark.parametrize("alias_first", [False, True])
@pytest.mark.parametrize("profile", ["explorer", "reviewer", "plan-reviewer", "librarian",
                                     "oracle", "ordinary"])
def test_unindexed_git_prompt_is_status_only_deduped_per_session_root(
    load_plugin, tmp_path, monkeypatch, git_file, alias_first, profile,
):
    prompt = load_plugin("prompt")
    parent = mark_indexed(tmp_path / "parent")
    child = parent / "child"
    subdir = child / "src"
    subdir.mkdir(parents=True)
    git = child / ".git"
    if git_file:
        git.write_text("gitdir: /example/worktrees/child\n")
    else:
        git.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(child, target_is_directory=True)
    other = tmp_path / "other"
    (other / ".git").mkdir(parents=True)
    scratch = tmp_path / "scratch"
    (scratch / ".codegraph" / "codegraph.db").mkdir(parents=True)
    before = set(tmp_path.rglob("*"))
    state = load_plugin("nudge").AdvisoryState()

    def render(cwd, sid="private-session", **kwargs):
        info = {"cwd": cwd, "session_id": sid, "profile_name": profile}
        return prompt.render_index_hint(info, advisory_state=state, **kwargs)

    first, second = (alias / "src", subdir) if alias_first else (subdir, alias / "src")
    for invalid in (None, "", "relative", str(tmp_path / "missing"), str(git) + "\0"):
        assert render(invalid) == ""
    # ``scratch`` holds only a directory named ``codegraph.db``, which is not an
    # index: it stays silent. ``parent/.codegraph`` sits inside an indexed
    # repository, so it now inherits that root instead of staying silent.
    for silent in (str(scratch), str(scratch / ".codegraph")):
        assert render(silent) == ""
    assert render(str(parent / ".codegraph")) == "\n".join(HINT_LINES)
    assert render(str(first), None) == ""
    with monkeypatch.context() as mp:
        def failing_probe(*args):
            raise OSError("probe failed")

        mp.setattr(prompt, "inspect_repo", failing_probe)
        assert render(str(first)) == ""
    hint = render(str(first))
    assert 0 < len(hint) < 400
    assert "no CodeGraph index" in hint and "mode=init" in hint
    assert "native search" not in hint
    assert all(token not in hint.lower() for token in (profile, "private-session"))
    assert render(str(first)) == render(str(second)) == render(str(child)) == ""
    assert render(str(second), "new-session") == render(str(other)) == hint
    assert render(str(parent)) == render(str(parent)) == "\n".join(HINT_LINES)
    assert set(tmp_path.rglob("*")) == before


def test_refused_tool_registration_does_not_advertise_prompt_section(load_plugin, host):
    ctx = PromptContext(accept=False)

    load_plugin().register(ctx)

    assert ctx.tools == [("codegraph", "codegraph")]
    assert ctx.prompt_sections == []
    assert "codegraph" not in host.toolsets._HERMES_CORE_TOOLS


@pytest.mark.parametrize("mode", ["missing", "raising"])
def test_missing_or_raising_prompt_registrar_keeps_tool_registration(
    load_plugin, host, caplog, mode,
):
    if mode == "missing":
        ctx = ToolContext()
    else:
        ctx = PromptContext(prompt_error=RuntimeError("prompt registrar failure"))

    load_plugin().register(ctx)

    assert [name for name, _ in ctx.tools] == ["codegraph"]
    assert "codegraph" in host.toolsets._HERMES_CORE_TOOLS
    assert any(
        "prompt section" in record.getMessage().lower() for record in caplog.records
    )
