"""Contract tests for the conditional indexed-session prompt section."""

import sys
from types import MappingProxyType, ModuleType, SimpleNamespace

import pytest

HINT_LINES = [
    "This repository has a CodeGraph index.",
    "Prefer codegraph in query mode for definitions and symbol lookup.",
    "Use read_file for full-file context.",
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


def test_indexed_session_cwd_renders_three_lines_under_400_chars(load_plugin, tmp_path):
    repo = mark_indexed(tmp_path / "repo")
    render = load_plugin("prompt").render_index_hint
    info = session_info(str(repo))
    before = dict(info)

    hint = render(info)

    assert hint.splitlines() == HINT_LINES
    assert hint.count("\n") == 2
    assert len(hint) < 400
    assert str(repo) not in hint
    assert "prompt-profile" not in hint
    assert "prompt-session" not in hint
    assert dict(info) == before


def test_unindexed_session_cwd_returns_empty_even_with_an_indexed_parent(
    load_plugin, tmp_path,
):
    render = load_plugin("prompt").render_index_hint
    indexed = mark_indexed(tmp_path / "indexed")

    bare_marker = indexed / "bare-marker"
    (bare_marker / ".codegraph").mkdir(parents=True)
    db_shaped = indexed / "db-shaped"
    (db_shaped / ".codegraph" / "codegraph.db").mkdir(parents=True)
    nested = indexed / "src" / "pkg"
    nested.mkdir(parents=True)

    for cwd in (bare_marker, db_shaped, nested):
        assert render(session_info(str(cwd))) == ""


def test_invalid_session_cwd_or_marker_probe_error_returns_empty(
    load_plugin, tmp_path, monkeypatch,
):
    render = load_plugin("prompt").render_index_hint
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
    assert render({}, index_present=lambda directory: True) == ""

    def failing_probe(directory):
        raise OSError("probe failed")

    assert render(session_info(str(indexed)), index_present=failing_probe) == ""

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


def test_registers_one_callable_after_memory_and_keeps_eager_tool(load_plugin, host):
    plugin = load_plugin()
    ctx = PromptContext()

    plugin.register(ctx)

    assert [name for name, _ in ctx.tools] == ["codegraph"]
    assert len(ctx.prompt_sections) == 1
    section = ctx.prompt_sections[0]
    assert section["id"] == "codegraph.index-hint"
    assert section["content"] is load_plugin("prompt").render_index_hint
    assert callable(section["content"])
    assert section["position"] == "after_memory"
    assert section["max_chars"] == 400
    assert "codegraph" in host.toolsets._HERMES_CORE_TOOLS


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
