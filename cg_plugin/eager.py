"""Opt into direct visibility on compatible in-process Hermes hosts."""

import importlib
import logging
import sys
from collections.abc import Mapping
from threading import Lock

_FULL_CORE_BUNDLES = (
    "hermes-cli", "hermes-cron", "hermes-telegram", "hermes-discord", "hermes-whatsapp",
    "hermes-slack", "hermes-signal", "hermes-bluebubbles", "hermes-email",
    "hermes-mattermost", "hermes-matrix", "hermes-dingtalk", "hermes-feishu",
    "hermes-weixin", "hermes-qqbot", "hermes-wecom", "hermes-wecom-callback",
    "hermes-yuanbao", "hermes-sms",
)
_lock = Lock()
_warned = False


def _select_lists(bundles, core, original):
    eligible = {}
    protected_ids = set()
    for key, entry in bundles.items():
        if not isinstance(entry, Mapping):
            continue
        tools = entry.get("tools")
        if (key in _FULL_CORE_BUNDLES and type(tools) is list
                and not entry.get("includes") and original.issubset(tools)):
            eligible[key] = tools
        else:
            # A future host may share a list rather than copying it per bundle.
            protected_ids.add(id(tools))
        protected_ids.add(id(entry.get("includes")))

    if id(core) in protected_ids:
        raise ValueError("Core tools container aliases a protected surface")
    if "hermes-cli" not in eligible or id(eligible["hermes-cli"]) in protected_ids:
        raise ValueError("No eligible full-core hermes-cli toolset")
    return [eligible[key] for key in _FULL_CORE_BUNDLES
            if key in eligible and id(eligible[key]) not in protected_ids]


def force_eager(name, *, import_module=importlib.import_module, logger=logging.getLogger(__name__)):
    global _warned
    with _lock:
        added = []
        clear_caches = ()
        try:
            toolsets = import_module("toolsets")
            # Discovery can call us while the main thread holds the model_tools
            # import lock, before its definitions cache has been initialized.
            model_tools = sys.modules.get("model_tools")
            if model_tools is None:
                defs_clears = (import_module("model_tools")._clear_tool_defs_cache,)
            elif hasattr(model_tools, "_clear_tool_defs_cache"):
                defs_clears = (model_tools._clear_tool_defs_cache,)
            else:
                defs_clears = ()
            core = toolsets._HERMES_CORE_TOOLS
            bundles = toolsets.TOOLSETS
            clear_caches = (toolsets._resolve_toolset_memo.clear, *defs_clears)
            if type(core) not in (list, set):
                raise TypeError("Unsupported _HERMES_CORE_TOOLS container")
            if not isinstance(bundles, Mapping) or not all(callable(clear) for clear in clear_caches):
                raise TypeError("Unsupported toolset mapping or cache clear surface")
            original = set(core) - {name}
            if not original or not all(isinstance(tool, str) for tool in original):
                raise ValueError("Invalid original core tool names")
            selected = _select_lists(bundles, core, original)

            for container in (core, *selected):
                if name not in container:
                    if type(container) is set:
                        container.add(name)
                    else:
                        container.append(name)
                    added.append(container)
            for clear in clear_caches:
                clear()
        except Exception as exc:
            if added:
                for container in reversed(added):
                    container.remove(name)
                for clear in clear_caches:
                    try:
                        clear()
                    except Exception:
                        pass
            if not _warned:
                _warned = True
                logger.warning("CodeGraph eager registration unavailable; leaving the tool deferred: %s", exc)
