"""Exercise the same package layout as the Hermes plugin loader."""

import importlib
import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[1]
PACKAGE = "hermes_plugins.codegraph"


@pytest.fixture
def load_plugin(monkeypatch):
    monkeypatch.delenv("TERMINAL_CWD", raising=False)
    monkeypatch.delenv("CODEGRAPH_NUDGE_CAP", raising=False)
    created_namespace = "hermes_plugins" not in sys.modules
    if created_namespace:
        namespace = ModuleType("hermes_plugins")
        namespace.__path__ = []
        sys.modules["hermes_plugins"] = namespace

    def load(internal=None):
        if internal:
            if PACKAGE not in sys.modules:
                package = ModuleType(PACKAGE)
                package.__path__ = [str(PLUGIN_DIR)]
                sys.modules[PACKAGE] = package
            return importlib.import_module(f"{PACKAGE}.cg_plugin.{internal}")
        spec = importlib.util.spec_from_file_location(
            PACKAGE, PLUGIN_DIR / "__init__.py",
            submodule_search_locations=[str(PLUGIN_DIR)],
        )
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[PACKAGE] = module
        spec.loader.exec_module(module)
        return module

    try:
        yield load
    finally:
        for name in list(sys.modules):
            if name == PACKAGE or name.startswith(PACKAGE + "."):
                sys.modules.pop(name)
        if created_namespace:
            sys.modules.pop("hermes_plugins")


@pytest.fixture
def ctx():
    class Context:
        def __init__(self):
            self.calls = []
            self.tools = {}
            self.accept = True
            self.on_register = lambda: None
            self.middleware = []
            self._middleware_registrar = True
            self.config = {}

        def get_config(self, key, default=None):
            return self.config.get(key, default)

        def register_tool(self, *, name, toolset, schema, handler, override=False):
            self.calls.append(name)
            assert override is False
            if not self.accept:
                return None
            self.tools[name] = (toolset, schema, handler)
            self.on_register()
            return object()

        def register_middleware(self, name, callback):
            if not self._middleware_registrar:
                raise RuntimeError("middleware registrar unavailable")
            self.middleware.append((name, callback))

    return Context()
