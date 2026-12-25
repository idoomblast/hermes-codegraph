"""Phase C3 — exactly-once wrapper, composed result, manifest and registration."""

import json
import logging

import pytest

FIELD = "_codegraph_nudge"
T1 = (
    "This repo is indexed. **You must** call codegraph (query/explore/callers) BEFORE search_files or grep "
    "for code symbols."
)


class FakeIntent:
    __slots__ = ("symbol", "repo")

    def __init__(self, symbol, repo):
        self.symbol = symbol
        self.repo = repo


def _nudge_module(load_plugin):
    return load_plugin("nudge")


def _policy(load_plugin, repo="/repo"):
    module = _nudge_module(load_plugin)

    def classifier(tool_name, args, **kw):
        # Mirror the real classifier's conservative gate: only symbol
        # search_files / terminal calls qualify.
        if tool_name == "search_files":
            pat = args.get("pattern") if isinstance(args, dict) else None
            if isinstance(pat, str) and pat == "load_config":
                return FakeIntent("load_config", repo)
        return None
    return module.NudgePolicy(
        classifier=classifier,
        which=lambda name: "/bin/codegraph",
        logger=logging.getLogger("cg-mw-test"),
    )


def _search_json():
    return '{"matches":[{"path":"src/a.py","line":1}]}'


# ---------------------------------------------------------------------------
# wrapper contract
# ---------------------------------------------------------------------------


def test_tool_execution_wrapper_preserves_identity_and_never_redispatches(load_plugin):
    module = _nudge_module(load_plugin)
    policy = _policy(load_plugin)
    wrap = module.make_tool_execution_middleware(policy)
    calls = []

    def make_next(result):
        counter = {"n": 0}

        def next_call(args):
            counter["n"] += 1
            calls.append(("next", args, counter["n"]))
            return result
        return next_call

    base = {"pattern": "load_config"}

    # read_file -> passthrough (not a search tool)
    original = '{"content":"x"}'
    out = wrap(tool_name="read_file", args={"path": "x"},
               next_call=make_next(original), session_id="s", tool_call_id="t")
    assert out is original
    assert calls[-1] == ("next", {"path": "x"}, 1)

    # nonqualified search input (no pattern) -> original, one dispatch
    out = wrap(tool_name="search_files", args={},
               next_call=make_next(original), session_id="s", tool_call_id="t")
    assert out is original
    assert calls[-1][2] == 1

    # non-string result -> original, one dispatch
    out = wrap(tool_name="search_files", args=base,
               next_call=make_next({"dict": "result"}), session_id="s",
               tool_call_id="t")
    assert out == {"dict": "result"}

    # injected policy exception -> original, exactly one downstream exec
    class Boom(Exception):
        pass

    class ExplodingPolicy:
        def maybe_annotate(self, *a, **k):
            raise Boom("nope")
    wrap_boom = module.make_tool_execution_middleware(ExplodingPolicy())
    out = wrap_boom(tool_name="search_files", args=base,
                    next_call=make_next(original), session_id="s", tool_call_id="t")
    assert out is original
    assert calls[-1][2] == 1


def test_downstream_exception_is_not_swallowed_or_retried(load_plugin):
    module = _nudge_module(load_plugin)
    policy = _policy(load_plugin)
    wrap = module.make_tool_execution_middleware(policy)

    class DownstreamError(Exception):
        pass

    counter = {"n": 0}

    def next_call(args):
        counter["n"] += 1
        raise DownstreamError("boom")

    with pytest.raises(DownstreamError):
        wrap(tool_name="search_files", args={"pattern": "load_config"},
             next_call=next_call, session_id="s", tool_call_id="t")
    assert counter["n"] == 1


def test_codegraph_call_resets_after_dispatch_without_modifying_its_result(load_plugin):
    module = _nudge_module(load_plugin)
    policy = _policy(load_plugin)
    wrap = module.make_tool_execution_middleware(policy)
    cg_result = '{"ok":true,"mode":"query","output":"x"}'
    out = wrap(tool_name="codegraph", args={"mode": "query"},
               next_call=lambda args: cg_result,
               session_id="s", tool_call_id="cg")
    assert out is cg_result
    # next tier after reset is T1, not a replenished cap
    annotated = wrap(tool_name="search_files", args={"pattern": "load_config"},
                     next_call=lambda args: _search_json(),
                     session_id="s", tool_call_id="t1")
    assert annotated is not None
    assert json.loads(annotated)[FIELD] == T1


def test_single_use_next_call_identity(load_plugin):
    module = _nudge_module(load_plugin)
    policy = _policy(load_plugin)
    wrap = module.make_tool_execution_middleware(policy)
    sentinel = _search_json()
    calls = {"n": 0}

    def next_call(args):
        calls["n"] += 1
        return sentinel
    out = wrap(tool_name="search_files", args={"pattern": "load_config"},
               next_call=next_call, session_id="s", tool_call_id="t")
    assert calls["n"] == 1
    assert json.loads(out)[FIELD] == T1


# ---------------------------------------------------------------------------
# middleware composition
# ---------------------------------------------------------------------------


def _other_field_wrap(load_plugin, field="other_note", value="hi"):
    """A sibling middleware that adds a different JSON field, mirroring the
    host chain with single-use continuations and literal None replacement."""
    def wrap(*, tool_name, args, next_call, **context):
        original = next_call(args)
        if not isinstance(original, str):
            return original
        try:
            data = json.loads(original)
        except (json.JSONDecodeError, TypeError):
            return original
        if not isinstance(data, dict) or field in data:
            return original
        close = len(original.rstrip(" \t\r\n")) - 1
        member = f', "{field}": ' + json.dumps(value)
        return original[:close] + member + original[close:]
    return wrap


def test_two_execution_middlewares_compose_with_outer_enter_inner_exit_order(
    load_plugin,
):
    module = _nudge_module(load_plugin)
    other_wrap = _other_field_wrap(load_plugin)
    base = _search_json()
    trace = []

    def base_next(args):
        trace.append("dispatch")
        return base

    def run(order, outer, inner):
        trace.clear()
        # outer wraps inner; inner wraps base_next
        def inner_next(args):
            trace.append("B-in" if order == "cg_outer" else "A-in")
            r = base_next(args)
            trace.append("B-out" if order == "cg_outer" else "A-out")
            return r
        composed = outer(tool_name="search_files", args={"pattern": "load_config"},
                         next_call=(
            lambda a: inner(tool_name="search_files",
                            args={"pattern": "load_config"},
                            next_call=inner_next, session_id="s",
                            tool_call_id="t")),
            session_id="s", tool_call_id="t")
        return composed

    for order in ("cg_outer", "other_outer"):
        # fresh policy per order so each starts at T1
        fresh_policy = _policy(load_plugin)
        fresh_cg = module.make_tool_execution_middleware(fresh_policy)
        if order == "cg_outer":
            outer, inner = fresh_cg, other_wrap
        else:
            outer, inner = other_wrap, fresh_cg
        result = run(order, outer, inner)
        decoded = json.loads(result)
        assert decoded[FIELD] == T1
        assert decoded["other_note"] == "hi"
        assert decoded["matches"] == [{"path": "src/a.py", "line": 1}]
        assert trace.count("dispatch") == 1

    # Verify the outer wrapper sees the inner field for cg_outer ordering
    fresh_policy = _policy(load_plugin)
    fresh_cg = module.make_tool_execution_middleware(fresh_policy)
    result_cg_outer = run("cg_outer", fresh_cg, other_wrap)
    decoded = json.loads(result_cg_outer)
    assert "other_note" in decoded and FIELD in decoded


def test_inner_wrapper_returning_json_plus_prose_is_passed_through_by_codegraph(
    load_plugin,
):
    module = _nudge_module(load_plugin)
    policy = _policy(load_plugin)
    cg_wrap = module.make_tool_execution_middleware(policy)
    json_plus_prose = '{"matches":[]}\nextra prose'

    def inner_wrap(*, tool_name, args, next_call, **context):
        next_call(args)
        return json_plus_prose  # not a single complete object

    out = cg_wrap(tool_name="search_files", args={"pattern": "load_config"},
                  next_call=lambda a: inner_wrap(tool_name="search_files",
                                                 args={"pattern": "load_config"},
                                                 next_call=lambda x: _search_json(),
                                                 session_id="s", tool_call_id="t"),
                  session_id="s", tool_call_id="t")
    assert out is json_plus_prose


@pytest.mark.parametrize("inject_inside", [True, False], ids=["inner", "later"])
def test_inner_agents_footer_survives_and_later_transform_gets_valid_json(
    load_plugin, inject_inside,
):
    module = _nudge_module(load_plugin)
    cg_wrap = module.make_tool_execution_middleware(_policy(load_plugin))
    args = {"pattern": "load_config", "path": "src"}
    downstream = ' {"matches":[{"path":"src/café.py","line":1}]} \r\n'
    footer = '\n\n---\n\nInstructions from: /repo/src/AGENTS.md\nExample: {"clé": 1}  \r\n'
    dispatched = []

    def dispatch(forwarded_args):
        assert forwarded_args is args
        assert forwarded_args == {"pattern": "load_config", "path": "src"}
        dispatched.append(forwarded_args)
        return downstream

    def inner(forwarded_args):
        return dispatch(forwarded_args) + footer

    expected_object = {**json.loads(downstream), FIELD: T1}

    def later_transform(result):
        assert json.loads(result) == expected_object
        return result + footer

    out = cg_wrap(tool_name="search_files", args=args,
                  next_call=inner if inject_inside else dispatch,
                  session_id="s", tool_call_id="t")
    if not inject_inside:
        out = later_transform(out)

    close = downstream.index(']}') + 1
    member = f', "{FIELD}": ' + json.dumps(T1)
    expected = downstream[:close] + member + downstream[close:] + footer
    assert out.encode("utf-8") == expected.encode("utf-8")
    assert json.loads(out[:-len(footer)]) == expected_object
    assert out.count(f'"{FIELD}"') == 1
    assert len(dispatched) == 1
    assert args == {"pattern": "load_config", "path": "src"}


# ---------------------------------------------------------------------------
# root-anchor injector regression (test-local stub, not the real plugin)
# ---------------------------------------------------------------------------


def _injector_stub_append_nested(result, anchor, nested_marker_text):
    """A test-local stand-in for the real root-anchor injector.

    It uses full-string ``json.loads`` to locate match parents and falls back
    to the root on decode failure; on success it appends the nested marker to
    the *complete received string* (trailing prose after the JSON object).
    On decode failure it falls back to the root anchor and only appends a
    marker if that root directory itself contains an ``AGENTS.md``."""
    from pathlib import Path
    try:
        data = json.loads(result)
    except (json.JSONDecodeError, TypeError):
        data = None
    if isinstance(data, dict):
        matches = data.get("matches") if isinstance(data, dict) else None
        nested = anchor
        if isinstance(matches, list):
            for m in matches:
                if isinstance(m, dict) and isinstance(m.get("path"), str):
                    nested = Path(m["path"]).parent
                    break
        marker_file = Path(nested) / "AGENTS.md"
        if marker_file.is_file():
            return result + "\n\nInstructions from: " + str(nested) + "\n" + nested_marker_text
        return result
    # Fallback: root anchor only; loses the nested marker when root has none.
    root_marker = Path(anchor) / "AGENTS.md"
    if root_marker.is_file():
        return result + "\n\nInstructions from: " + str(anchor) + "\n" + root_marker.read_text().strip()
    return result


def test_root_anchor_transform_still_injects_nested_match_instructions(
    load_plugin, tmp_path,
):
    module = _nudge_module(load_plugin)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".codegraph").mkdir()
    (repo / ".codegraph" / "codegraph.db").touch()
    (repo / ".git").mkdir()
    pkg_nested = repo / "pkg" / "nested"
    pkg_nested.mkdir(parents=True)
    source = pkg_nested / "source.py"
    source.touch()
    marker_text = "UNIQUE_NESTED_MARKER_42"
    (pkg_nested / "AGENTS.md").write_text(marker_text)

    policy = _policy(load_plugin, repo=str(repo))
    policy.classifier = lambda tool, args, **k: FakeIntent("load_config", str(repo))
    cg_wrap = module.make_tool_execution_middleware(policy)

    downstream = json.dumps({
        "matches": [{"path": str(source), "line": 1, "preview": "load_config"}],
    })

    def baseline_next(args):
        return downstream

    # Baseline: annotation disabled (policy.maybe_annotate short-circuited)
    disabled_policy = module.NudgePolicy(
        classifier=lambda *a, **k: None,  # never qualifies
        which=lambda name: "/bin/codegraph",
        logger=logging.getLogger("cg-baseline"),
    )
    disabled_wrap = module.make_tool_execution_middleware(disabled_policy)
    baseline_input = disabled_wrap(
        tool_name="search_files",
        args={"pattern": "load_config", "path": str(repo)},
        next_call=baseline_next, session_id="s", tool_call_id="t0")
    baseline_final = _injector_stub_append_nested(
        baseline_input, repo, marker_text)
    # Baseline: the stub parses the complete JSON and selects the nested dir.
    assert marker_text in baseline_final
    assert FIELD not in baseline_input

    # C-enabled path
    c_input = cg_wrap(
        tool_name="search_files",
        args={"pattern": "load_config", "path": str(repo)},
        next_call=lambda a: downstream, session_id="s", tool_call_id="t1")
    c_final = _injector_stub_append_nested(c_input, repo, marker_text)

    # The stub parses successfully in both and selects the same nested dir
    # (the C input is a complete JSON object the stub can decode).
    assert json.loads(baseline_input)["matches"] == json.loads(downstream)["matches"]
    assert json.loads(c_input)["matches"] == json.loads(downstream)["matches"]

    # C input decodes to identical original metadata plus one _codegraph_nudge
    c_decoded = json.loads(c_input)
    assert set(c_decoded.keys()) - {"matches", "line", "preview"} == {FIELD}
    assert c_decoded[FIELD] == T1
    assert c_decoded["matches"] == [{"path": str(source), "line": 1,
                                     "preview": "load_config"}]

    # the final C result contains the nested marker and one nudge
    assert marker_text in c_final
    assert FIELD in c_final
    assert c_final.count(FIELD) == 1

    # Negative control: legacy trailing prose makes the stub fall back to root
    legacy = downstream + "\n\nlegacy trailing prose note"
    legacy_final = _injector_stub_append_nested(legacy, repo, marker_text)
    # the stub falls back to root and loses the nested marker
    assert marker_text not in legacy_final


# ---------------------------------------------------------------------------
# registration / manifest
# ---------------------------------------------------------------------------


def test_register_passes_configured_nudge_cap_to_policy(
    load_plugin, ctx, monkeypatch, tmp_path, caplog,
):
    from tests.test_eager import FakeHost  # reuse the host fixture machinery

    FakeHost(ctx).install(monkeypatch)
    plugin = load_plugin()
    nudge = load_plugin("nudge")
    captured = {}

    class Recorder:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(nudge, "NudgePolicy", Recorder)
    ctx.config["nudge_cap"] = 5
    plugin.register(ctx)
    assert captured["cap"] == 5

    captured.clear()
    ctx.config["nudge_cap"] = 2
    monkeypatch.setenv("CODEGRAPH_NUDGE_CAP", "7")
    plugin.register(ctx)
    assert captured["cap"] == 7


def test_c_registers_one_tool_execution_middleware_and_keeps_a_and_b(
    load_plugin, ctx, monkeypatch, tmp_path,
):
    from tests.test_eager import FakeHost  # reuse the host fixture machinery

    host = FakeHost(ctx)
    host.install(monkeypatch)
    plugin = load_plugin()
    plugin.register(ctx)
    # one middleware registered
    assert ctx.middleware == [("tool_execution", ctx.middleware[0][1])]
    # A still registered
    assert "codegraph" in ctx.tools
    # B still applied (eager)
    assert "codegraph" in host.names("hermes-cli")


@pytest.mark.parametrize("git_file", [False, True])
@pytest.mark.parametrize("tool", ["search_files", "terminal"])
@pytest.mark.parametrize("prompt_first", [False, True])
def test_registered_prompt_and_result_share_unindexed_advisory_dedupe(
    load_plugin, ctx, monkeypatch, tmp_path, git_file, tool, prompt_first,
):
    import subprocess
    from pathlib import Path

    from tests.test_eager import FakeHost

    parent = tmp_path / "indexed"
    repo = parent / "unindexed"
    leaf = repo / "src"
    leaf.mkdir(parents=True)
    source = leaf / "main.py"
    source.touch()
    (parent / ".codegraph").mkdir()
    (parent / ".codegraph" / "codegraph.db").touch()
    git = repo / ".git"
    if git_file:
        git.write_text("gitdir: /example/worktree\n")
    else:
        git.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(repo, target_is_directory=True)
    scratch = tmp_path / "scratch.py"
    scratch.touch()
    before = set(tmp_path.rglob("*"))
    FakeHost(ctx).install(monkeypatch)
    sections = []
    ctx.register_system_prompt_section = lambda *a, **kw: sections.append((a, kw))
    attempts = []

    def forbidden(*a, **kw):
        attempts.append(a)
        raise AssertionError("advisory must not execute or write")

    with monkeypatch.context() as mp:
        mp.setattr(subprocess, "Popen", forbidden)
        for command in ("mkdir", "touch", "write_text", "write_bytes"):
            mp.setattr(Path, command, forbidden)
        load_plugin().register(ctx)
        assert ctx.calls == ["codegraph"]
        [(event, wrap)] = ctx.middleware
        assert event == "tool_execution"
        [((section, prompt), options)] = sections
        assert section == "codegraph.index-hint"
        assert options == {"position": "after_memory", "max_chars": 400}

        def render(sid, cwd=leaf):
            return prompt({"cwd": str(cwd), "session_id": sid, "profile_name": "oracle"})

        result = '{"content":"Widget","exit_code":0}'

        def call(sid, *, target=source, original=result, name=tool):
            args = {
                "search_files": {"path": str(target), "pattern": "Widget"},
                "terminal": {"command": f"rg Widget {target}", "workdir": str(tmp_path)},
                "read_file": {"path": str(target)},
            }[name]
            calls = []

            def downstream(forwarded):
                assert forwarded is args
                calls.append(forwarded)
                return original

            out = wrap(tool_name=name, args=args, next_call=downstream, session_id=sid,
                       session_info={"profile_name": " ORACLE ", "cwd": str(tmp_path)})
            assert calls == [args]
            return out

        assert call("s", name="read_file") is result
        assert call("s", target=scratch) is result
        malformed = '{"content":'
        assert call("s", original=malformed) is malformed
        if prompt_first:
            notice = render("s")
            assert call("s", target=alias / "src" / "main.py") is result
        else:
            annotated = json.loads(call("s", target=alias / "src" / "main.py"))
            assert set(annotated) - set(json.loads(result)) == {"_codegraph_hint"}
            notice = annotated["_codegraph_hint"]
            assert render("s") == ""
        assert "no CodeGraph index" in notice and "mode=init" in notice
        assert "native search" not in notice and "oracle" not in notice.lower()
        assert render("s", alias) == ""
        assert call("s") is result
        assert render("new", alias) == notice
        assert call("new") is result
        assert json.loads(call("result-first"))["_codegraph_hint"] == notice
        assert render("result-first", alias) == ""
        assert render("s", parent).startswith("# Exploring Codebase (MANDATORY)\nThis repo has a CodeGraph index.")
        assert call("s") is result

        def broken_probe(*a):
            raise OSError("broken repo probe")

        mp.setattr(load_plugin("nudge"), "inspect_repo", broken_probe, raising=False)
        assert call("probe-fails") is result

        downstream_calls = []

        def downstream_error(args):
            downstream_calls.append(args)
            raise RuntimeError("downstream error")

        with pytest.raises(RuntimeError, match="downstream error"):
            wrap(tool_name=tool, args={}, next_call=downstream_error, session_id="s")
        assert downstream_calls == [{}]
        assert attempts == []
    assert set(tmp_path.rglob("*")) == before

def test_missing_middleware_registrar_keeps_tool_and_prompt(
    load_plugin, ctx, monkeypatch,
):
    plugin = load_plugin()
    # older host: no register_middleware attribute at all
    monkeypatch.delattr(type(ctx), "register_middleware")
    plugin.register(ctx)
    assert "codegraph" in ctx.tools
    assert not getattr(ctx, "middleware", [])


def test_raising_middleware_registrar_keeps_tool_and_prompt(
    load_plugin, ctx, monkeypatch,
):
    plugin = load_plugin()

    class Boom(Exception):
        pass

    def bad_registrar(name, cb):
        raise Boom("nope")
    ctx.register_middleware = bad_registrar
    plugin.register(ctx)
    assert "codegraph" in ctx.tools
    assert not getattr(ctx, "middleware", [])


def test_validation_context_with_none_handle_records_middleware_without_nudging(
    load_plugin, ctx, monkeypatch, caplog,
):
    # Refused tool handle (validation stub): middleware still recorded but
    # its callback is pure passthrough (no nudges).
    ctx.accept = False
    plugin = load_plugin()
    plugin.register(ctx)
    assert ctx.calls == ["codegraph"]
    assert not ctx.tools  # no accepted handle
    # middleware still recorded
    assert ctx.middleware and ctx.middleware[0][0] == "tool_execution"
    passthrough = ctx.middleware[0][1]
    base = _search_json()
    with caplog.at_level(logging.INFO, logger="cg-mw-test"):
        out = passthrough(tool_name="search_files",
                          args={"pattern": "load_config"},
                          next_call=lambda a: base,
                          session_id="s", tool_call_id="t")
    assert out is base  # exact identity, no annotation
    assert not [r for r in caplog.records
                if getattr(r, "event", None) == "nudge_fired"]
