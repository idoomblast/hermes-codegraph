"""Hermes entrypoint for the local CodeGraph tool, prompt hint, and search nudge."""

import logging
from functools import partial

logger = logging.getLogger(__name__)


def _register_prompt_section(ctx, advisory_state):
    try:
        registrar = getattr(ctx, "register_system_prompt_section", None)
        if not callable(registrar):
            logger.warning(
                "CodeGraph prompt section unavailable; host has no system prompt registrar"
            )
            return
        from .cg_plugin.prompt import render_index_hint

        registrar(
            "codegraph.index-hint",
            partial(render_index_hint, advisory_state=advisory_state),
            position="after_memory",
            max_chars=400,
        )
    except Exception as exc:
        logger.warning("CodeGraph prompt section unavailable; tool unaffected: %s", exc)


def register(ctx):
    from .cg_plugin.cli import SCHEMA, make_handler
    from .cg_plugin.eager import force_eager
    from .cg_plugin.nudge import (
        AdvisoryState,
        NudgePolicy,
        make_tool_execution_middleware,
        resolve_cap,
    )

    handle = ctx.register_tool(
        name="codegraph", toolset="codegraph", schema=SCHEMA, handler=make_handler(),
    )
    advisory_state = AdvisoryState() if handle is not None else None

    # C: register one tool_execution middleware. Do not early-return when the
    # tool handle is None: record middleware even in the validation stub, but
    # make that callback pure passthrough (no nudges for a refused tool).
    # Absent or raising middleware registrar disables only C.
    middleware_callback = None
    try:
        registrar = getattr(ctx, "register_middleware", None)
        if callable(registrar):
            if handle is not None:
                policy = NudgePolicy(
                    advisory_state=advisory_state,
                    cap=resolve_cap(getattr(ctx, "get_config", None)),
                )
                callback = make_tool_execution_middleware(policy)
            else:
                # Validation stub: pure passthrough, no nudges.
                callback = make_tool_execution_middleware(None)
            registrar("tool_execution", callback)
            middleware_callback = callback
    except Exception as exc:  # fail open: only C is disabled
        logger.warning("CodeGraph middleware registration unavailable: %s", exc)

    # A + B: keep eager registration and the prompt hint conditional on the
    # accepted tool handle.
    if handle is not None:
        force_eager("codegraph")
        _register_prompt_section(ctx, advisory_state)

    return middleware_callback
