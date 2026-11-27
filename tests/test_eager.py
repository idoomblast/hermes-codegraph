import importlib
import json
import subprocess
import sys
from types import ModuleType

import pytest

CORE = ("read_file", "terminal", "web_search", "web_extract", "vision_analyze", "clarify")
WEBHOOK = ["web_search", "web_extract", "vision_analyze", "clarify"]


class NoRebind(ModuleType):
    def __setattr__(self, name, value):
        raise AssertionError(f"Attempt to assign {self.__name__}.{name}")

    def __delattr__(self, name):
        raise AssertionError(f"Attempt to delete {self.__name__}.{name}")


def forbidden(*args, **kwargs):
    raise AssertionError("Unexpected host or tool-search call")


class FakeHost:
    def __init__(self, ctx, core_type=list):
        self.ctx = ctx
        self.core = core_type(CORE)
        self.bundles = {
            "hermes-cli": {"tools": list(CORE)},
            "hermes-telegram": {"tools": list(CORE)},
            "hermes-gateway": {"tools": [], "includes": ["hermes-telegram"]},
            "other": {"tools": list(CORE)},
            "hermes-webhook": {"tools": list(WEBHOOK)},
        }
        for name in CORE:
            ctx.tools[name] = ("core", {"name": name}, None)
        self.memo = {}
        self.defs = {}
        self.clear_calls = 0
        self.fail_clear = False
        self.was_deferred = None
        self.initial = None
        self.defer = set()
        self.modules = {name: NoRebind(name) for name in ("toolsets", "model_tools")}
        self.modules["toolsets"].__dict__.update(
            _HERMES_CORE_TOOLS=self.core, TOOLSETS=self.bundles,
            _resolve_toolset_memo=self.memo, resolve_toolset=self.resolve,
        )
        self.modules["model_tools"].__dict__.update(
            _clear_tool_defs_cache=self.clear, get_tool_definitions=self.get_tool_definitions,
            tool_search=forbidden,
        )
        ctx.on_register = self.prewarm

    def resolve(self, name):
        if name not in self.memo:
            bundle = self.bundles.get(name, {})
            items = set(bundle.get("tools", ()))
            for child in bundle.get("includes", ()):
                items.update(self.resolve(child))
            items.update(n for n, (toolset, _, _) in self.ctx.tools.items() if toolset == name)
            self.memo[name] = items
        return self.memo[name]

    def is_deferrable(self, name):
        toolset, _, _ = self.ctx.tools[name]
        return name in self.defer or (toolset != "core" and name not in self.core)

    def get_tool_definitions(self, enabled_toolsets, quiet_mode=True):
        key = tuple(enabled_toolsets)
        if key not in self.defs:
            chosen = set().union(*(self.resolve(name) for name in key))
            self.defs[key] = [
                {"type": "function", "function": self.ctx.tools[name][1]}
                for name in sorted(chosen & self.ctx.tools.keys())
                if not self.is_deferrable(name)
            ]
        return self.defs[key]

    def names(self, bundle):
        return [d["function"]["name"] for d in self.get_tool_definitions([bundle])]

    def prewarm(self):
        self.was_deferred = self.is_deferrable("codegraph")
        self.initial = self.names("hermes-cli")
        self.names("hermes-webhook")

    def clear(self):
        self.clear_calls += 1
        if self.fail_clear:
            raise RuntimeError("cache clear failure")
        self.defs.clear()

    def install(self, monkeypatch):
        for name, module in self.modules.items():
            monkeypatch.setitem(sys.modules, name, module)

    def register_ordinary(self):
        self.ctx.register_tool(name="codegraph", toolset="codegraph",
                               schema={"name": "codegraph"}, handler=forbidden)

    def deferred_registration_is_intact(self):
        assert self.is_deferrable("codegraph")
        assert self.ctx.tools["codegraph"][0] == "codegraph"
        assert self.resolve("codegraph") == {"codegraph"}
        assert "codegraph" not in self.names("hermes-cli")


def test_hermes_cli_shows_registered_tool_without_tool_search(load_plugin, ctx, monkeypatch, tmp_path):
    host = FakeHost(ctx)
    host.install(monkeypatch)
    cli = load_plugin("cli")
    plugin = load_plugin()
    real_make = cli.make_handler

    def run(argv, **kwargs):
        assert argv[-2:] == ["--", "symbol"]
        return subprocess.CompletedProcess(argv, 0, "fake output", "")

    monkeypatch.setattr(cli, "make_handler", lambda: real_make(
        which=lambda name: "/fake/codegraph", run=run, getcwd=lambda: str(tmp_path),
    ))
    plugin.register(ctx)
    assert host.was_deferred and "codegraph" not in host.initial
    assert host.memo == {} and host.defs == {} and host.clear_calls == 1
    assert host.names("hermes-cli").count("codegraph") == 1
    assert not host.is_deferrable("codegraph")
    assert json.loads(ctx.tools["codegraph"][2]({"query": "symbol"}, session_id="test")) == {
        "ok": True, "mode": "query", "output": "fake output", "truncated": False,
    }


def test_force_eager_does_not_reimport_partially_initialized_model_tools(
    load_plugin, ctx, monkeypatch, caplog,
):
    host = FakeHost(ctx)
    host.modules["model_tools"] = NoRebind("model_tools")
    monkeypatch.setitem(sys.modules, "model_tools", host.modules["model_tools"])
    ctx.on_register = lambda: None  # The definitions cache is not initialized yet.
    host.register_ordinary()
    host.resolve("hermes-cli")
    lists = {name: entry["tools"] for name, entry in host.bundles.items()}
    originals = {name: list(tools) for name, tools in lists.items()}
    imports = []

    def import_module(name):
        imports.append(name)
        return host.modules[name]

    load_plugin("eager").force_eager("codegraph", import_module=import_module)

    assert "model_tools" not in imports
    assert sys.modules["model_tools"] is host.modules["model_tools"]
    assert host.modules["toolsets"]._HERMES_CORE_TOOLS is host.core
    assert host.core == [*CORE, "codegraph"]
    assert host.modules["toolsets"].TOOLSETS is host.bundles
    for name, tools in lists.items():
        assert host.bundles[name]["tools"] is tools
        if name in ("hermes-cli", "hermes-telegram"):
            originals[name].append("codegraph")
        assert tools == originals[name]
    assert not host.memo and host.clear_calls == 0
    assert not caplog.records


@pytest.mark.parametrize("core_type", [list, set])
def test_force_eager_is_idempotent_for_mutable_core_list_and_set(load_plugin, ctx, core_type):
    host = FakeHost(ctx, core_type)
    host.register_ordinary()
    ids = {name: entry["tools"] for name, entry in host.bundles.items()}
    includes = host.bundles["hermes-gateway"]["includes"]
    eager = load_plugin("eager").force_eager
    for _ in range(2):
        eager("codegraph", import_module=host.modules.__getitem__)
    assert host.modules["toolsets"]._HERMES_CORE_TOOLS is host.core
    assert list(host.core).count("codegraph") == 1
    for name, tools in ids.items():
        assert host.bundles[name]["tools"] is tools
        if name in ("hermes-cli", "hermes-telegram"):
            assert tools == [*CORE, "codegraph"]
    assert host.bundles["hermes-gateway"]["tools"] == []
    assert host.bundles["hermes-gateway"]["includes"] is includes
    assert includes == ["hermes-telegram"]
    assert "codegraph" in host.resolve("hermes-gateway")
    assert ids["other"] == list(CORE)


@pytest.mark.parametrize("core_type", [tuple, frozenset])
def test_immutable_core_warns_once_without_rebinding_and_leaves_tool_deferred(
    load_plugin, ctx, core_type, caplog,
):
    host = FakeHost(ctx, core_type)
    host.register_ordinary()
    eager = load_plugin("eager").force_eager
    originals = {name: list(entry["tools"]) for name, entry in host.bundles.items()}
    for _ in range(2):
        eager("codegraph", import_module=host.modules.__getitem__)
    assert host.modules["toolsets"]._HERMES_CORE_TOOLS is host.core
    assert host.core == core_type(CORE)
    assert {name: entry["tools"] for name, entry in host.bundles.items()} == originals
    assert host.clear_calls == 0 and "hermes-cli" in host.memo and host.defs
    assert [r.levelname for r in caplog.records] == ["WARNING"]
    host.deferred_registration_is_intact()


def test_webhook_toolset_remains_exactly_four_tools_and_never_gets_codegraph(
    load_plugin, ctx, monkeypatch,
):
    host = FakeHost(ctx)
    host.install(monkeypatch)
    raw = host.bundles["hermes-webhook"]["tools"]
    assert host.resolve("hermes-webhook") == set(WEBHOOK)
    assert set(host.names("hermes-webhook")) == set(WEBHOOK)
    load_plugin().register(ctx)
    assert host.bundles["hermes-webhook"]["tools"] is raw and raw == WEBHOOK
    assert host.resolve("hermes-webhook") == set(WEBHOOK)
    assert set(host.names("hermes-webhook")) == set(WEBHOOK)
    assert host.names("hermes-cli").count("codegraph") == 1


@pytest.mark.parametrize("cli", ["eligible", "absent", "drifted", "aliased"])
def test_bundle_selection_leaves_restricted_unknown_and_drifted_entries_unchanged(
    load_plugin, ctx, caplog, cli,
):
    host = FakeHost(ctx)
    host.bundles.update({
        "hermes-acp": {"tools": list(CORE)},
        "hermes-api-server": {"tools": list(CORE)},
        "hermes-future": {"tools": list(CORE)},
        "hermes-signal": {"tools": list(CORE[:-1])},
        "hermes-cron": {"tools": list(CORE), "includes": ["hermes-telegram"]},
        "hermes-slack": {"tools": host.bundles["other"]["tools"]},
    })
    if cli == "absent":
        del host.bundles["hermes-cli"]
    elif cli == "drifted":
        host.bundles["hermes-cli"]["tools"].pop()
    elif cli == "aliased":
        host.bundles["hermes-cli"]["tools"] = host.bundles["hermes-acp"]["tools"]
    host.register_ordinary()
    originals = {name: list(entry["tools"]) for name, entry in host.bundles.items()}
    eager = load_plugin("eager").force_eager
    for _ in range(2):
        eager("codegraph", import_module=host.modules.__getitem__)
    if cli == "eligible":
        for name in ("hermes-cli", "hermes-telegram"):
            originals[name].append("codegraph")
        assert not caplog.records
    else:
        assert host.core == list(CORE) and host.clear_calls == 0
        assert [r.levelname for r in caplog.records] == ["WARNING"]
        host.deferred_registration_is_intact()
    assert {name: entry["tools"] for name, entry in host.bundles.items()} == originals


@pytest.mark.parametrize("fault", ["import", "member", "cache"])
def test_force_eager_fails_open_once_and_preserves_registration(load_plugin, ctx, fault, caplog):
    host = FakeHost(ctx)
    host.register_ordinary()
    if fault == "import":
        del host.modules["model_tools"]
    elif fault == "member":
        del host.modules["toolsets"].__dict__["_resolve_toolset_memo"]
    else:
        host.fail_clear = True
        host.bundles["hermes-telegram"]["tools"].append("codegraph")
    originals = {name: list(entry["tools"]) for name, entry in host.bundles.items()}
    eager = load_plugin("eager").force_eager
    for _ in range(2):
        eager("codegraph", import_module=host.modules.__getitem__)
    assert host.core == list(CORE)
    assert {name: entry["tools"] for name, entry in host.bundles.items()} == originals
    assert [r.levelname for r in caplog.records] == ["WARNING"]
    assert host.clear_calls == (4 if fault == "cache" else 0)
    host.deferred_registration_is_intact()


def test_refused_registration_never_mutates_eager_surfaces(load_plugin, ctx, monkeypatch):
    calls = []

    def probe(name):
        calls.append(name)
        return forbidden()

    monkeypatch.setattr(importlib, "import_module", probe)
    ctx.accept = False
    load_plugin().register(ctx)
    assert ctx.calls == ["codegraph"] and not ctx.tools and not calls


def test_entrypoint_registers_only_codegraph_without_host_import_at_import_time(
    load_plugin, ctx, monkeypatch,
):
    calls = []
    host = FakeHost(ctx)

    def probe(name):
        calls.append(name)
        assert "codegraph" in ctx.tools
        return host.modules[name]

    monkeypatch.setattr(importlib, "import_module", probe)
    plugin = load_plugin()
    assert not calls
    plugin.register(ctx)
    assert calls == ["toolsets", "model_tools"]
    assert ctx.calls == ["codegraph"]
    toolset, schema, handler = ctx.tools["codegraph"]
    assert toolset == schema["name"] == "codegraph"
    assert json.loads(handler({}, session_id="ignored"))["error"]["code"] == "invalid_arguments"
