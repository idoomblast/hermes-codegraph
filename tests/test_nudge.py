"""Phase C2 — staging, reset, cap, LRU bound and logging of nudge decisions."""

import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

T1 = (
    "This repo is indexed. **You must** call codegraph (query/explore/callers) BEFORE search_files or grep "
    "for code symbols."
)
T2 = (
    "Still searching by text: **You must** call codegraph (query/explore/callers/callees/impact) BEFORE "
    "search_files or grep for code symbols."
)
T3 = (
    "Stop using search_files or rg for code symbols here: **You must** call codegraph "
    "(query/explore/callers/callees/impact); text search only for *.md, *.yaml, *.json or after "
    "codegraph returns nothing."
)
TIERS = [T1, T2, T3]
FIELD = "_codegraph_nudge"
_FOOTER_HEADER = "\n\n---\n\nInstructions from:"


class FakeIntent:
    __slots__ = ("symbol", "repo")

    def __init__(self, symbol, repo):
        self.symbol = symbol
        self.repo = repo


def _policy(load_plugin, **kw):
    module = load_plugin("nudge")
    repo = kw.pop("repo", "/repo")
    defaults = dict(
        classifier=lambda *a, **k: FakeIntent("load_config", repo),
        which=lambda name: "/bin/codegraph",
        logger=logging.getLogger("cg-test"),
    )
    defaults.update(kw)
    return module.NudgePolicy(**defaults)


def _search_result(*, distinctive=False):
    if distinctive:
        return (
            '{"matches":[{"path":"src/a.py","line":1}], '
            '"escaped":"a\\tb\\u00e9", "unicode":"\u00e9", '
            '"trailing_ws":"x   "   }'
        )
    return '{"matches":[{"path":"src/a.py","line":1}]}'


def _term_result():
    return '{"cwd":"/repo","output":"src/a.py:1:load_config","exit_code":0}'


UNINDEXED_NOTICE = (
    "This Git repository has no CodeGraph index yet. **You must** call codegraph with "
    "mode=init once, then use codegraph (query/explore/callers/callees/impact) to explore."
)


def test_unindexed_notice_tells_every_profile_to_init_through_the_tool(load_plugin):
    # One notice for every profile: init runs through the codegraph tool, so a
    # profile without a terminal (oracle) can follow it too.
    module = load_plugin("nudge")
    assert module.UNINDEXED_NOTICE_TEXT == UNINDEXED_NOTICE
    assert not hasattr(module, "resolve_profile_name")
    assert not hasattr(module, "format_unindexed_notice")
    assert "native search" not in UNINDEXED_NOTICE
    assert "terminal" not in UNINDEXED_NOTICE.lower()


def test_passive_seen_state_is_bounded_atomic_and_not_reset(load_plugin, tmp_path):
    module = load_plugin("nudge")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    a, b, collide = (("s", str(repo)), ("s", "/r2"), ("s", "/r3"))
    state = module.AdvisoryState(capacity=1, key_hash=_SlotHash({a: 3, b: 4, collide: 3}))
    render = load_plugin("prompt").render_index_hint
    info = {"cwd": str(repo), "session_id": "s"}
    assert render(info, advisory_state=state)
    db = repo / ".codegraph" / "codegraph.db"
    db.parent.mkdir()
    db.touch()
    assert render(info, advisory_state=state).startswith("# Exploring Codebase (MANDATORY)\nThis repo has a CodeGraph index.")
    assert state.seen("observed_startup", a)

    kind = "indexed_passive"
    assert not state.emit_once(kind, a, lambda: "")
    with pytest.raises(RuntimeError):
        def fail():
            raise RuntimeError("build failed")

        state.emit_once(kind, a, fail)
    builds = []
    barrier = threading.Barrier(4, timeout=5)

    def build():
        builds.append(True)
        return "hint"

    def worker(_):
        barrier.wait()
        return state.emit_once(kind, a, build)

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert [result for result in pool.map(worker, range(4)) if result] == ["hint"]
    assert builds == [True]
    policy = _policy(load_plugin, repo=str(repo), advisory_state=state, capacity=1)
    assert _tier_of(_fire(policy, "s")) == T1
    policy.reset_session("s")
    assert _tier_of(_fire(policy, "s")) == T1
    assert not state.emit_once(kind, a, build)
    assert state.emit_once(kind, b, build) == "hint"
    assert not state.emit_once(kind, a, build)
    assert not state.emit_once(kind, collide, build)
    assert not state.emit_once(kind, b, build)
    assert builds == [True, True]
    assert state.seen("unindexed_notice", a) and state.seen("observed_startup", a)


def test_splice_serializes_member_name(load_plugin):
    policy = _policy(load_plugin)
    field = 'quote" and tab\t'
    replacement = policy._insert_member("{}", ({}, 1), "note", field)
    assert json.loads(replacement) == {field: "note"}


HINT_FIELD = "_codegraph_hint"


def _source_file(repo, *, indexed=True, git=True):
    source = repo / "src" / "main.py"
    source.parent.mkdir(parents=True)
    source.write_text(f"class Widget: pass  # {repo.name}\n")
    if git:
        (repo / ".git").mkdir()
    if indexed:
        (repo / ".codegraph").mkdir()
        (repo / ".codegraph" / "codegraph.db").touch()
    return source


def _dispatch(wrap, tool, args, original, **context):
    calls = []
    saved = dict(args)

    def downstream(forwarded):
        assert forwarded is args
        calls.append(forwarded)
        return original

    result = wrap(tool_name=tool, args=args, next_call=downstream, **context)
    assert calls == [args] and args == saved
    return result


def _passive_member(original, annotated):
    start = len(original) - len(original.lstrip())
    before, end = json.JSONDecoder().raw_decode(original, start)
    after, _ = json.JSONDecoder().raw_decode(annotated, start)
    assert set(after) - set(before) == {HINT_FIELD}
    hint = after.pop(HINT_FIELD)
    member = (", " if before else "") + json.dumps(HINT_FIELD) + ": " + json.dumps(hint)
    assert before == after
    assert annotated[:end - 1] + annotated[end - 1 + len(member):] == original
    assert 0 < len(hint) < 400
    return hint


@pytest.mark.parametrize("footer", ["", _FOOTER_HEADER + " /repo/AGENTS.md\nnotes }\n"])
def test_native_read_file_is_passive_once_outside_indexed_root(
    load_plugin, tmp_path, monkeypatch, footer,
):
    module = load_plugin("nudge")
    repo = tmp_path / "a"
    source = _source_file(repo)
    other = _source_file(tmp_path / "b")
    unindexed = _source_file(tmp_path / "unindexed", indexed=False)
    scratch = _source_file(tmp_path / "scratch", indexed=False, git=False)
    alias = tmp_path / "alias"
    alias.symlink_to(repo, target_is_directory=True)
    escaped = source.parent / "escaped.py"
    escaped.symlink_to(other)
    escaped_dir = repo / "linked-src"
    escaped_dir.symlink_to(other.parent, target_is_directory=True)
    docs = repo / "docs" / "main.py"
    docs.parent.mkdir()
    docs.touch()
    config = repo / "settings.py"
    config.symlink_to(source)
    doc_alias = repo / "doc_alias.py"
    doc_alias.symlink_to(docs)
    original = ' \t{ "content" : "a\\tb\\u00e9 }", "ok": true  }\r\n' + footer
    classifier_calls = []
    policy = _policy(load_plugin, classifier=lambda *a, **kw: classifier_calls.append(a))
    wrap = module.make_tool_execution_middleware(policy)

    def read(path, result=original, sid="s", cwd=tmp_path, **kw):
        return _dispatch(wrap, "read_file", {"path": str(path)}, result, session_id=sid,
                         session_info={"cwd": str(cwd)}, environ={"TERMINAL_CWD": str(repo)}, **kw)

    for path in (unindexed, scratch, docs, config, doc_alias, source.parent, repo / "missing.py",
                 escaped, escaped_dir / "main.py", str(source) + "/.", "relative.py", ""):
        assert read(path) is original
    for result in ('{"content":"x"} prose', '{"content":"a","content":"b"}',
                   '{"content":"x","ok":false}', '{"content":"x","error":"failed"}',
                   '{"content":"x","success":false}', '{"content":"x","blocked":true}'):
        assert read(source, result) is result
    assert read(source, sid=None) is original
    with monkeypatch.context() as mp:
        def fail(*args):
            raise OSError("probe failed")

        mp.setattr(module, "inspect_repo", fail, raising=False)
        assert read(source) is original
    with monkeypatch.context() as mp:
        mp.setattr(policy, "which", lambda name: None)
        assert read(source) is original
    assert read(source, cwd=repo) is original
    assert read(source, cwd=alias) is original
    hint = _passive_member(original, read(source))
    assert "codegraph" in hint.lower()
    assert read(alias / "src" / "main.py") is original
    _passive_member(original, read(source, sid="new"))
    _passive_member(original, read(other))

    render = load_plugin("prompt").render_index_hint
    state = getattr(policy, "advisory_state", None)
    # A cwd inside the repo is that repo: the startup prompt announces the
    # index, so the passive first-touch hint for the same repo stays quiet.
    assert render({"cwd": str(source.parent), "session_id": "nested"},
                  advisory_state=state) == "\n".join(
        load_plugin("prompt").INDEX_HINT.splitlines())
    assert read(source, sid="nested", cwd=source.parent) is original
    assert render({"cwd": str(repo), "session_id": "startup"}, advisory_state=state)
    assert read(source, sid="startup", cwd=source.parent) is original
    _passive_member(original, read(other, sid="startup", cwd=repo))
    assert classifier_calls == []


def test_relative_native_read_never_guesses_which_checkout_served_the_result(
    load_plugin, tmp_path, monkeypatch,
):
    module = load_plugin("nudge")
    a, b = (_source_file(tmp_path / name) for name in ("a", "b"))
    root_a, root_b = a.parents[1], b.parents[1]
    base = {"environ": {"TERMINAL_CWD": str(root_a)}, "getcwd": lambda: str(root_a)}
    logical = {"session_info": {"cwd": str(tmp_path)}}
    result_a, result_b = (json.dumps({"content": p.read_text()}) for p in (a, b))
    assert result_a != result_b
    probes, classified = [], []
    probe = load_plugin("paths").inspect_repo

    def spy(anchor):
        probes.append(anchor)
        return probe(anchor)

    monkeypatch.setattr(module, "inspect_repo", spy, raising=False)

    def wrap(**kw):
        policy = _policy(load_plugin, classifier=lambda *a, **k: classified.append(a), **kw)
        return module.make_tool_execution_middleware(policy)

    def read(callback, operand, original, **context):
        return _dispatch(callback, "read_file", {"path": str(operand)}, original, **base, **context)

    default = wrap()
    validation_calls = []

    def unexpected_validation(*args):
        validation_calls.append(args)
        raise AssertionError("unverified relative read must skip result validation")

    with monkeypatch.context() as mp:
        mp.setattr(module.NudgePolicy, "_validate_result", unexpected_validation)
        assert read(default, "src/main.py", result_b, session_id="default", **logical) is result_b
    assert validation_calls == []
    for context in (logical, {"tool_call_id": "c"},
                    {**logical, "cwd": str(root_b), "workdir": str(root_b), "native_base": str(root_b)}):
        assert read(default, "src/main.py", result_b, session_id="default", **context) is result_b
    assert probes == []
    _passive_member(result_a, read(default, a, result_a, session_id="default", **logical))
    _passive_member(result_b, read(default, b, result_b, session_id="default", **logical))

    trusted = object()
    adapted = wrap(native_read_base=lambda ctx: ctx.get(trusted_key) if ctx.get("verified") is trusted else None)
    trusted_key = "test_host_base"
    probes.clear()
    for extra in ({}, {trusted_key: str(root_b)}, {"verified": trusted, trusted_key: "relative"},
                  {"verified": trusted, trusted_key: str(b)},
                  {"verified": trusted, trusted_key: str(tmp_path / "missing")},
                  {"verified": trusted, trusted_key: str(root_b) + "\0"}):
        assert read(adapted, "src/main.py", result_b, session_id="trusted", **logical, **extra) is result_b
    assert probes == []
    _passive_member(result_b, read(adapted, "src/main.py", result_b, session_id="trusted",
                                   **logical, verified=trusted, **{trusted_key: str(root_b)}))
    # With no logical cwd, the verified base is also the suppression cwd.
    assert read(adapted, "src/main.py", result_b, session_id="no-logical", verified=trusted,
                **{trusted_key: str(root_b)}) is result_b
    assert read(adapted, b, result_b, session_id="trusted", **logical) is result_b
    _passive_member(result_a, read(adapted, a, result_a, session_id="trusted", **logical))
    assert classified == []


def test_read_file_never_spends_or_depends_on_search_tier_budget(load_plugin, tmp_path, caplog):
    module = load_plugin("nudge")
    repo = tmp_path / "repo"
    source = _source_file(repo)
    policy = module.NudgePolicy(which=lambda _: "/bin/codegraph")
    wrap = module.make_tool_execution_middleware(policy)
    result = '{"content":"class Widget: pass"}'

    def read(sid, original=result):
        return _dispatch(wrap, "read_file", {"path": str(source)}, original,
                         session_id=sid, cwd=str(tmp_path))

    def search(sid):
        return _dispatch(wrap, "search_files", {"path": str(source), "pattern": "Widget"},
                         _search_result(), session_id=sid, cwd=str(repo))

    with caplog.at_level(logging.INFO):
        for field in (HINT_FIELD, FIELD):
            already_annotated = json.dumps({"content": "x", field: "existing"})
            assert read("s", already_annotated) is already_annotated
        _passive_member(result, read("s"))
        policy.reset_session("s")
        assert read("s") is result
        assert not [r for r in caplog.records if getattr(r, "event", None) == "nudge_fired"]
        assert [_tier_of(search("s")) for _ in range(3)] == TIERS
        assert [_tier_of(search("spent")) for _ in range(3)] == TIERS
        _passive_member(result, read("spent"))
        policy.reset_session("spent")
        assert FIELD not in search("spent") and read("spent") is result
        assert _tier_of(search("reset")) == T1
        _dispatch(wrap, "codegraph", {}, "{}", session_id="reset")
        assert _tier_of(search("reset")) == T1
        assert [r.tier for r in caplog.records if getattr(r, "event", None) == "nudge_fired"] == [
            1, 2, 3, 1, 2, 3, 1, 1,
        ]


@pytest.mark.parametrize("first", ["search_files", "terminal", "read_file"])
def test_first_touch_search_and_terminal_use_one_passive_slot_across_tools(load_plugin, tmp_path, first,
                                                                         monkeypatch):
    module = load_plugin("nudge")
    repo = tmp_path / "repo"
    source = _source_file(repo)
    other = _source_file(tmp_path / "other")
    inside_alias = repo / "escape.py"
    inside_alias.symlink_to(other)
    docs = repo / "docs"
    docs.mkdir()
    read = {"path": str(source)}
    search = {"pattern": "Widget", "path": str(source.parent)}
    terminal = {"command": f"cd {repo} && rg Widget src | head -5"}
    result = '{"content":"Widget", "exit_code":0}'
    policy = module.NudgePolicy(which=lambda _: "/bin/codegraph")
    wrap = module.make_tool_execution_middleware(policy)
    inspector = load_plugin("search_intent").inspect_terminal_call
    analyses = []

    def inspect(*args, **kw):
        analyses.append(args[0])
        return inspector(*args, **kw)

    monkeypatch.setattr(module, "inspect_terminal_call", inspect, raising=False)

    def fire(tool, args, sid="s", cwd=tmp_path, **context):
        return _dispatch(wrap, tool, args, result, session_id=sid, cwd=str(cwd),
                         environ={"CDPATH": ""}, getcwd=lambda: str(cwd), **context)

    args = {"search_files": search, "terminal": terminal, "read_file": read}
    _passive_member(result, fire(first, args[first]))
    assert fire("read_file", read) is result
    assert _tier_of(fire("terminal", terminal)) == T1
    assert _tier_of(fire("search_files", search)) == T2
    assert analyses == [terminal] * (2 if first == "terminal" else 1)

    sid = "startup"
    render = load_plugin("prompt").render_index_hint
    assert render({"cwd": str(repo), "session_id": sid}, advisory_state=policy.advisory_state)
    assert fire("read_file", read, sid, repo) is result
    shell_read = {"command": "sed -n '1,50p' src/main.py"}
    assert "read_file" in _passive_member(result, fire("terminal", shell_read, sid, repo))
    assert fire("terminal", shell_read, sid, repo) is result
    assert fire("read_file", read, sid, repo) is result
    assert _tier_of(fire("search_files", search, sid, repo)) == T1

    for rejected in ({**search, "file_glob": "*.yaml"}, {**search, "path": str(docs)},
                     {**search, "path": str(inside_alias)}, {**search, "path": str(repo / "missing")},
                     {**search, "file_glob": "settings.py"}, {**search, "pattern": "config"},
                     {**search, "target": "unknown"}, {**search, "output_mode": "unknown"}):
        assert fire("search_files", rejected, "quiet") is result
    for cmd in (f"rg Widget {source} {other}", f"cat {inside_alias}",
                f"rg Widget {inside_alias}", f"rg Widget {source}; touch marker"):
        assert fire("terminal", {"command": cmd}, "quiet") is result
    for fields in ({"pattern": "W.*get"}, {"pattern": "*.py", "target": "files"},
                   {"pattern": "Widget", "output_mode": "count"}):
        # Safe non-symbol searches may advise, but do not use a symbol tier.
        safe = {"path": str(other.parent), **fields}
        _passive_member(result, fire("search_files", safe, str(fields), repo))
        assert fire("search_files", safe, str(fields), repo) is result


# ---------------------------------------------------------------------------
# insertion: exactly one member, byte preservation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("result", [_search_result(), _search_result(distinctive=True)])
def test_inserts_one_json_member_without_reencoding_existing_bytes(
    load_plugin, result,
):
    policy = _policy(load_plugin)
    annotated = policy.maybe_annotate(
        "search_files", {"pattern": "load_config"}, result,
        session_id="s1", tool_call_id="t1",
    )
    assert annotated is not None
    decoded = json.loads(annotated)
    original = json.loads(result)
    for key, value in original.items():
        assert decoded[key] == value
    assert FIELD in decoded
    assert set(decoded.keys()) - set(original.keys()) == {FIELD}
    assert decoded[FIELD] == T1
    # Deleting only the insertion restores the original byte-for-byte.
    close = len(result.rstrip(" \t\r\n")) - 1
    sep = ", " if original else ""
    member = f'"{FIELD}": ' + json.dumps(T1)
    restored = annotated[:close] + annotated[close + len(sep) + len(member):]
    assert restored == result


def test_empty_object_insertion_boundary(load_plugin):
    policy = _policy(load_plugin)
    annotated = policy.maybe_annotate(
        "search_files", {"pattern": "load_config"}, "{}",
        session_id="s1", tool_call_id="t1",
    )
    assert annotated is not None
    assert json.loads(annotated) == {FIELD: T1}
    # no leading comma for empty object
    assert '", " ' + FIELD not in annotated


@pytest.mark.parametrize("object_text", [
    "{}",
    "{ \t\r\n  }",
    ' \t\r\n{"nested": {"braces": "}{", "escaped": "\\\"\\t\\u00e9", '
    '"unicode": "café"}, "rows": [{"n": 1}]}',
], ids=["empty", "interior-whitespace", "nested"])
@pytest.mark.parametrize("padding", ["", " \t\r\n  "], ids=["exact", "padded"])
def test_inserts_before_first_object_close_preserving_agents_footer_bytes(
    load_plugin, object_text, padding,
):
    footer = (
        _FOOTER_HEADER + ' /repo/AGENTS.md\nExample: {"clé": "{value}"}  \r\n'
        + _FOOTER_HEADER + " /repo/src/AGENTS.md\nKeep braces } { and spaces   \r\n \t"
    )
    original = json.loads(object_text)
    result = object_text + padding + footer
    annotated = _fire(_policy(load_plugin), "s1", result=result)
    assert annotated is not None

    decoded, end = json.JSONDecoder().raw_decode(annotated, len(object_text) - len(
        object_text.lstrip(" \t\r\n")
    ))
    assert decoded == {**original, FIELD: T1}
    close = len(object_text) - 1
    insertion = (", " if original else "") + f'"{FIELD}": ' + json.dumps(T1)
    assert annotated[close:end - 1] == insertion
    assert annotated[:close].encode("utf-8") == result[:close].encode("utf-8")
    assert annotated[end - 1:].encode("utf-8") == result[close:].encode("utf-8")


# ---------------------------------------------------------------------------
# no-op / unavailable CLI / invalid ids
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("result", "tool", "args", "kw", "cli_missing"), [
    ("plain text", "search_files", {"pattern": "load_config"}, {}, False),
    ('["a list"]', "search_files", {"pattern": "load_config"}, {}, False),
    ('"a scalar"', "search_files", {"pattern": "load_config"}, {}, False),
    ("{bad json", "search_files", {"pattern": "load_config"}, {}, False),
    ('{"matches":[]}\nprose', "search_files", {"pattern": "load_config"}, {}, False),
    (json.dumps({"matches": [], FIELD: "x"}), "search_files",
     {"pattern": "load_config"}, {}, False),
    ('{"error":"boom"}', "search_files", {"pattern": "load_config"}, {}, False),
    ('{"success":false}', "search_files", {"pattern": "load_config"}, {}, False),
    ('{"approval_required":true}', "search_files",
     {"pattern": "load_config"}, {}, False),
    ('{"blocked":true}', "search_files", {"pattern": "load_config"}, {}, False),
    ('{"running":true}', "search_files", {"pattern": "load_config"}, {}, False),
    ('{"exit_code":2}', "terminal", {"command": "rg x src"}, {}, False),
    ("", "search_files", {"pattern": "load_config"}, {}, False),
    (_search_result(), "search_files", {"pattern": "load_config"},
     {"session_id": ""}, False),
    (_search_result(), "search_files", {"pattern": "load_config"}, {}, True),
])
def test_noop_result_and_unavailable_cli_do_not_spend_budget(
    load_plugin, result, tool, args, kw, cli_missing,
):
    which = (lambda name: None) if cli_missing else (lambda name: "/bin/codegraph")
    policy = _policy(load_plugin, which=which)
    annotated = policy.maybe_annotate(tool, args, result, **kw)
    assert annotated is None


def test_missing_cli_first_usable_search_is_t1(load_plugin):
    policy = _policy(load_plugin, which=lambda name: None)
    assert policy.maybe_annotate(
        "search_files", {"pattern": "load_config"}, _search_result(),
        session_id="s1", tool_call_id="t1",
    ) is None
    # switch CLI on
    policy.which = lambda name: "/bin/codegraph"
    annotated = policy.maybe_annotate(
        "search_files", {"pattern": "load_config"}, _search_result(),
        session_id="s1", tool_call_id="t2",
    )
    assert annotated is not None
    assert json.loads(annotated)[FIELD] == T1


@pytest.mark.parametrize(("result",), [
    ("plain text",),
    ('["a list"]',),
    ('"scalar"',),
    ("{bad json",),
    ('{"matches":[]}\nprose',),
    (json.dumps({"matches": [], FIELD: "x"}),),
])
def test_skips_non_object_malformed_suffixed_and_already_annotated_results(
    load_plugin, result, caplog,
):
    policy = _policy(load_plugin)
    with caplog.at_level(logging.DEBUG, logger="cg-test"):
        annotated = policy.maybe_annotate(
            "search_files", {"pattern": "load_config"}, result,
            session_id="s1", tool_call_id="t1",
        )
    assert annotated is None
    assert not [r for r in caplog.records if r.event == "nudge_fired"] \
        if hasattr(caplog.records[0] if caplog.records else object(), "event") else True


def test_string_mentioning_field_name_inside_value_does_not_count(load_plugin):
    policy = _policy(load_plugin)
    result = json.dumps({"matches": [{"path": "src/x.py"}], "note": FIELD})
    annotated = policy.maybe_annotate(
        "search_files", {"pattern": "load_config"}, result,
        session_id="s1", tool_call_id="t1",
    )
    assert annotated is not None
    assert json.loads(annotated)[FIELD] == T1


@pytest.mark.parametrize("result", [
    pytest.param('{} {"second": true}', id="second-object"),
    pytest.param('{} {"second": true}' + _FOOTER_HEADER, id="second-object-before-footer"),
    pytest.param("{}\nextra prose", id="prose"),
    pytest.param("{}\nextra prose" + _FOOTER_HEADER, id="prose-before-footer"),
    pytest.param("{}\n\n---\n\nInstruction from:", id="misspelled-header"),
    pytest.param("{}\n\n---\n\nInstructions from :", id="changed-colon-boundary"),
    pytest.param("{}\n\n----\n\nInstructions from:", id="changed-separator"),
    pytest.param("{}\n---\n\nInstructions from:", id="missing-leading-newline"),
    pytest.param("{}\n\n---\nInstructions from:", id="missing-header-newline"),
    pytest.param("{}\r\n\r\n---\r\n\r\nInstructions from:", id="crlf-separator"),
    pytest.param("{}\u00a0" + _FOOTER_HEADER, id="non-json-padding"),
    pytest.param("{}\v", id="non-json-trailing-whitespace"),
    pytest.param("\v{}" + _FOOTER_HEADER, id="non-json-leading-whitespace"),
    pytest.param("\ufeff{}" + _FOOTER_HEADER, id="bom"),
    pytest.param('{"number":NaN}' + _FOOTER_HEADER, id="nan"),
    pytest.param('{"number":Infinity}' + _FOOTER_HEADER, id="infinity"),
    pytest.param('{"number":-Infinity}' + _FOOTER_HEADER, id="negative-infinity"),
    pytest.param('{"number":+Infinity}' + _FOOTER_HEADER, id="explicit-positive-infinity"),
    pytest.param("[{}]" + _FOOTER_HEADER, id="array"),
    pytest.param('{"match":}' + _FOOTER_HEADER, id="malformed"),
    pytest.param('{"matches": []', id="truncated"),
    pytest.param(json.dumps({FIELD: "existing"}) + _FOOTER_HEADER, id="already-annotated"),
    pytest.param('{"error":"boom"}' + _FOOTER_HEADER, id="error"),
    pytest.param('{"success":false}' + _FOOTER_HEADER, id="unsuccessful"),
    pytest.param('{"approval_required":true}' + _FOOTER_HEADER, id="approval"),
    pytest.param('{"blocked":true}' + _FOOTER_HEADER, id="blocked"),
    pytest.param('{"running":true}' + _FOOTER_HEADER, id="background"),
    pytest.param('{"exit_code":2}' + _FOOTER_HEADER, id="exit-code"),
])
def test_rejects_non_injector_suffixes_and_nonstandard_json_without_budget(
    load_plugin, caplog, result,
):
    policy = _policy(load_plugin)
    with caplog.at_level(logging.DEBUG, logger="cg-test"):
        assert _fire(policy, "s1", tool="terminal", args={"command": "rg x src"},
                     result=result) is None
        assert not caplog.records
        # Mentioning the header in a JSON string value does not create a footer.
        valid = {"note": _FOOTER_HEADER}
        annotated = _fire(policy, "s1", result=json.dumps(valid))
    assert json.loads(annotated) == {**valid, FIELD: T1}
    record, = caplog.records
    assert (record.event, record.tier) == ("nudge_fired", 1)


# ---------------------------------------------------------------------------
# tiers, reset, cap
# ---------------------------------------------------------------------------


def _fire(policy, session, tool="search_files", result=None, args=None):
    if args is None:
        args = {"pattern": "load_config"}
    if result is None:
        result = _search_result()
    return policy.maybe_annotate(tool, args, result, session_id=session,
                                 tool_call_id=f"{session}-x")


def _tier_of(annotated):
    return json.loads(annotated)[FIELD] if annotated else None


def test_tiers_reset_per_session_but_total_cap_stays_three(load_plugin):
    policy = _policy(load_plugin)
    # independent no-reset series is T1, T2, T3, then quiet
    assert _tier_of(_fire(policy, "s1")) == T1
    assert _tier_of(_fire(policy, "s1")) == T2
    assert _tier_of(_fire(policy, "s1")) == T3
    assert _fire(policy, "s1") is None
    # another session independent
    assert _tier_of(_fire(policy, "s2")) == T1
    # reset after second in session s2 and next for s2 is T1 (third total), then quiet
    assert _tier_of(_fire(policy, "s2")) == T2
    policy.maybe_annotate("codegraph", {"mode": "query", "query": "x"}, "{}",
                          session_id="s2", tool_call_id="s2-cg")
    assert _tier_of(_fire(policy, "s2")) == T1  # third lifetime annotation
    assert _fire(policy, "s2") is None


def test_configured_cap_controls_symbol_nudge_budget(load_plugin):
    policy = _policy(load_plugin, cap=5)
    assert [_tier_of(_fire(policy, "s")) for _ in range(6)] == [T1, T2, T3, T3, T3, None]

    policy = _policy(load_plugin, cap=1)
    assert [_tier_of(_fire(policy, "s")) for _ in range(2)] == [T1, None]

    policy = _policy(load_plugin, cap=0)
    assert _fire(policy, "s") is None


def test_cap_coercion_and_resolution(load_plugin):
    module = load_plugin("nudge")
    assert module.coerce_cap(0) == 0
    assert module.coerce_cap("7") == 7
    assert module.coerce_cap(" 7 ") == 7
    for bad in (-1, True, False, None, "x", "-1", 2.5):
        assert module.coerce_cap(bad) == 3
    assert module.resolve_cap(lambda key, default: 5, environ={}) == 5
    assert module.resolve_cap(lambda key, default: 5, environ={"CODEGRAPH_NUDGE_CAP": "2"}) == 2
    assert module.resolve_cap(lambda key, default: 5, environ={"CODEGRAPH_NUDGE_CAP": "nope"}) == 3
    assert module.resolve_cap(lambda key, default: 5,
                              environ={"CODEGRAPH_NUDGE_CAP": "  "}) == 5
    assert module.resolve_cap(None, environ={}) == 3

    def boom(key, default):
        raise RuntimeError("nope")

    assert module.resolve_cap(boom, environ={}) == 3
    assert module.resolve_cap(lambda key, default: default, environ={}) == 3


def test_reset_covers_all_of_session_but_not_other_session(load_plugin):
    policy = _policy(load_plugin)
    repo_a = "/repo-a"
    repo_b = "/repo-b"
    ia = FakeIntent("a", repo_a)
    ib = FakeIntent("b", repo_b)
    policy.classifier = lambda tool, args, **k: ia
    _fire(policy, "s1")
    policy.classifier = lambda tool, args, **k: ib
    _fire(policy, "s1")
    # reset s1
    policy.maybe_annotate("codegraph", {"mode": "query"}, "{}",
                          session_id="s1", tool_call_id="s1-cg")
    # both repos in s1 reset to T1
    policy.classifier = lambda tool, args, **k: ia
    assert _tier_of(_fire(policy, "s1")) == T1
    policy.classifier = lambda tool, args, **k: ib
    assert _tier_of(_fire(policy, "s1")) == T1
    # s2 unaffected by s1 reset
    policy.classifier = lambda tool, args, **k: ia
    assert _tier_of(_fire(policy, "s2")) == T1


# ---------------------------------------------------------------------------
# locked + bounded LRU + tombstone
# ---------------------------------------------------------------------------


class _SlotHash:
    """A hash function returning fixed slots from a dict so collisions are
    deterministic and independent of process hash seeds."""

    def __init__(self, mapping):
        self.mapping = mapping

    def __call__(self, key):
        return self.mapping.get(key, 9999)


def test_state_is_locked_and_lru_is_bounded(load_plugin):
    # tiny capacity; synchronized threads hammer one key
    policy = _policy(load_plugin, capacity=2)
    repo = "/repo"
    policy.classifier = lambda tool, args, **k: FakeIntent("x", repo)
    barrier = threading.Barrier(4)
    results = []

    def worker():
        barrier.wait()
        for _ in range(50):
            r = policy.maybe_annotate(
                "search_files", {"pattern": "x"}, _search_result(),
                session_id="s", tool_call_id="t",
            )
            results.append(r)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    notes = [r for r in results if r is not None]
    # at most three notes for one key (cap), regardless of concurrency
    assert len(notes) <= 3
    tiers = {_tier_of(r) for r in notes}
    assert tiers <= {T1, T2, T3}


def test_lru_eviction_is_deterministic_at_capacity(load_plugin):
    policy = _policy(load_plugin, capacity=2)
    policy.classifier = lambda tool, args, **k: FakeIntent("x", "/r1")
    assert _tier_of(_fire(policy, "s")) == T1  # /r1
    policy.classifier = lambda tool, args, **k: FakeIntent("x", "/r2")
    assert _tier_of(_fire(policy, "s")) == T1  # /r2, /r1 still resident
    policy.classifier = lambda tool, args, **k: FakeIntent("x", "/r3")
    assert _tier_of(_fire(policy, "s")) == T1  # /r3 evicts /r1 (LRU)
    # /r1 was evicted -> tombstoned slot -> stays quiet for this process
    policy.classifier = lambda tool, args, **k: FakeIntent("x", "/r1")
    assert _fire(policy, "s") is None


def test_previously_capped_evicted_key_stays_quiet(load_plugin):
    policy = _policy(load_plugin, capacity=1)
    policy.classifier = lambda tool, args, **k: FakeIntent("x", "/r1")
    _fire(policy, "s")
    _fire(policy, "s")
    _fire(policy, "s")  # cap reached for /r1
    assert _fire(policy, "s") is None  # quiet
    policy.classifier = lambda tool, args, **k: FakeIntent("x", "/r2")
    _fire(policy, "s")  # evicts /r1
    policy.classifier = lambda tool, args, **k: FakeIntent("x", "/r1")
    assert _fire(policy, "s") is None  # capped+evicted -> quiet


def test_tombstone_collision_suppression(load_plugin):
    # Force an evicted capped key and an unseen key to the same slot -> both
    # quiet; a new key on a different slot can still get T1.
    # key_hash receives the full (session_id, repo_key) tuple.
    slot = _SlotHash({
        ("s", "/r1"): 5, ("s", "/collide"): 5, ("s", "/fresh"): 7,
    })
    policy = _policy(load_plugin, capacity=1, key_hash=slot)
    policy.classifier = lambda tool, args, **k: FakeIntent("x", "/r1")
    _fire(policy, "s")  # /r1 total=1
    _fire(policy, "s")  # /r1 total=2
    _fire(policy, "s")  # /r1 total=3 (cap reached)
    assert _fire(policy, "s") is None  # /r1 capped -> quiet
    # /fresh evicts /r1 (capacity=1) and marks /r1's slot (7, different).
    policy.classifier = lambda tool, args, **k: FakeIntent("x", "/fresh")
    assert _tier_of(_fire(policy, "s")) == T1  # /fresh resident, slot 7
    # /r1 was capped+evicted -> tombstoned slot 5 -> quiet
    policy.classifier = lambda tool, args, **k: FakeIntent("x", "/r1")
    assert _fire(policy, "s") is None
    # /collide is unseen but its slot (5) is marked by /r1 -> suppressed
    policy.classifier = lambda tool, args, **k: FakeIntent("x", "/collide")
    assert _fire(policy, "s") is None


# ---------------------------------------------------------------------------
# logging
# ---------------------------------------------------------------------------


def test_logs_one_nudge_event_per_suffix_with_correlation(load_plugin, caplog):
    policy = _policy(load_plugin)
    policy.classifier = lambda tool, args, **k: FakeIntent("load_config", "/repo")
    with caplog.at_level(logging.INFO, logger="cg-test"):
        a1 = _fire(policy, "s1")
        a2 = _fire(policy, "s1")
        a3 = _fire(policy, "s1")
        quiet = _fire(policy, "s1")
    assert a1 and a2 and a3 and quiet is None
    fired = [r for r in caplog.records if getattr(r, "event", None) == "nudge_fired"]
    assert len(fired) == 3
    for index, record in enumerate(fired, start=1):
        assert record.repo == "/repo"
        assert record.tier == index
        assert record.session_id == "s1"
        assert record.tool_call_id == "s1-x"
        # no query/result content in the log
        msg = record.getMessage()
        assert "load_config" not in msg
        assert "matches" not in msg
        # repo, tier and correlation IDs appear in formatted output
        assert "/repo" in msg
        assert str(index) in msg
        assert "s1" in msg


def test_zero_events_on_suppression(load_plugin, caplog):
    policy = _policy(load_plugin, which=lambda name: None)
    with caplog.at_level(logging.INFO, logger="cg-test"):
        r = _fire(policy, "s1")
    assert r is None
    assert not [rec for rec in caplog.records
                if getattr(rec, "event", None) == "nudge_fired"]


# ---------------------------------------------------------------------------
# codegraph reset semantics
# ---------------------------------------------------------------------------


def test_codegraph_call_resets_streak_only_not_total(load_plugin):
    policy = _policy(load_plugin)
    _fire(policy, "s1")  # total=1, streak=1 -> T1
    _fire(policy, "s1")  # total=2, streak=2 -> T2
    out = policy.maybe_annotate("codegraph", {"mode": "query"}, "{}",
                                session_id="s1", tool_call_id="cg")
    assert out is None  # codegraph returns None; reset streak, total unchanged
    # after reset: streak 0, total still 2 -> next is T1 (third lifetime, total=3)
    assert _tier_of(_fire(policy, "s1")) == T1
    # total cap reached (3); a fourth is quiet, even though streak would allow T2
    assert _fire(policy, "s1") is None


def test_codegraph_result_returned_unchanged(load_plugin):
    policy = _policy(load_plugin)
    result = '{"ok":true,"mode":"query","output":"x"}'
    out = policy.maybe_annotate("codegraph", {"mode": "query"}, result,
                                session_id="s1", tool_call_id="cg")
    assert out is None


# ---------------------------------------------------------------------------
# live-probe search shapes reach the symbol tiers through the real classifier
# ---------------------------------------------------------------------------


def test_live_probe_search_shapes_reach_symbol_tiers(load_plugin, tmp_path):
    module = load_plugin("nudge")
    repo = tmp_path / "repo"
    _source_file(repo)
    policy = module.NudgePolicy(which=lambda _: "/bin/codegraph")
    wrap = module.make_tool_execution_middleware(policy)
    terminal_result = '{"output":"src/main.py:1:Widget","exit_code":0}'

    def tier(tool, args, result):
        out = _dispatch(wrap, tool, args, result, session_id="s", cwd=str(repo),
                        environ={"HOME": str(tmp_path)}, getcwd=lambda: str(repo))
        return json.loads(out).get(FIELD)

    alternation = {"pattern": "startOrderPolling|pollOrders\\(", "path": str(repo), "file_glob": "*.py"}
    assert tier("search_files", alternation, _search_result()) == T1
    # A tilde word is skipped and spends no tier; the absolute spelling routes.
    tilde_basic = {"command": "cd ~/repo && grep -rn 'Widget\\|Gadget' src | head -5"}
    assert tier("terminal", tilde_basic, terminal_result) is None
    absolute_basic = {"command": f"cd {repo} && grep -rn 'Widget\\|Gadget' src | head -5"}
    assert tier("terminal", absolute_basic, terminal_result) == T2
    # A regex leg beside a symbol leg skips the call and spends no tier.
    regex_leg_first = {"command": "rg 'W.*get' src; rg -n 'Gadget|Widget' src"}
    assert tier("terminal", regex_leg_first, terminal_result) is None
    extended = {"command": "rg -n 'Gadget|Widget' src | head -20"}
    assert tier("terminal", extended, terminal_result) == T3


# ---------------------------------------------------------------------------
# tilde never borrows a HOME: production middleware, every environment shape
# ---------------------------------------------------------------------------


_NO_ENVIRON = object()


@pytest.mark.parametrize("environ", [_NO_ENVIRON, None, {}, "canonical"])
@pytest.mark.parametrize(("tool", "args"), [
    ("terminal", {"command": "cd ~/repo && grep Widget src/main.py"}),
    ("terminal", {"command": "rg Widget ~/repo/src"}),
    ("terminal", {"command": "cat ~/repo/src/main.py"}),
    ("terminal", {"command": "rg Widget src", "workdir": "~/repo"}),
    ("search_files", {"pattern": "Widget", "path": "~/repo/src"}),
])
def test_tilde_call_is_unchanged_whatever_the_middleware_environment(load_plugin, tmp_path, monkeypatch,
                                                                    environ, tool, args):
    # The process HOME holds an indexed repo, so a process-HOME fallback would annotate, and a
    # literal `~` directory holds another, so reading `~` as a plain name would annotate too.
    home = tmp_path / "home"
    _source_file(home / "repo")
    _source_file(tmp_path / "~" / "repo")
    monkeypatch.setenv("HOME", str(home))
    wrap = _production(load_plugin)
    context = {"session_id": f"s-{tool}-{sorted(args.items())}", "cwd": str(tmp_path), "getcwd": lambda: str(tmp_path)}
    if environ is not _NO_ENVIRON:
        context["environ"] = {"HOME": str(home)} if environ == "canonical" else environ
    result = '{"output":"src/main.py:1:class Widget: pass","exit_code":0}' if tool == "terminal" else _search_result()
    assert _dispatch(wrap, tool, args, result, **context) is result


def test_tilde_skip_does_not_hide_the_absolute_spelling(load_plugin, tmp_path, monkeypatch):
    # Control: the same repository, spelled absolutely, still gets its tier through the same wrapper.
    home = tmp_path / "home"
    _source_file(home / "repo")
    monkeypatch.setenv("HOME", str(home))
    wrap = _production(load_plugin)
    result = '{"output":"src/main.py:1:class Widget: pass","exit_code":0}'
    out = _dispatch(wrap, "terminal", {"command": f"cd {home}/repo && grep Widget src/main.py"}, result,
                    session_id="abs", cwd=str(home / "repo"), getcwd=lambda: str(home / "repo"))
    assert _tier_of(out) == T1


# ---------------------------------------------------------------------------
# gate round 1 remediation through the production middleware
# ---------------------------------------------------------------------------


def _production(load_plugin):
    module = load_plugin("nudge")
    policy = module.NudgePolicy(which=lambda _: "/bin/codegraph")
    return module.make_tool_execution_middleware(policy)


def test_search_files_policy_agrees_with_classifier_on_alternations(load_plugin, tmp_path):
    wrap = _production(load_plugin)
    classify = load_plugin("search_intent").classify_search
    repo = tmp_path / "repo"
    _source_file(repo)
    result = _search_result()

    def fire(pattern, sid, cwd):
        return _dispatch(wrap, "search_files", {"pattern": pattern, "path": str(repo)}, result,
                         session_id=sid, cwd=str(cwd), environ={}, getcwd=lambda: str(cwd))

    def intent(pattern):
        return classify("search_files", {"pattern": pattern, "path": str(repo)},
                        environ={}, getcwd=lambda: str(repo))

    for pattern in ("Widget|API\\.JSON", "API\\.JSON|Widget"):
        assert intent(pattern) is not None
        assert _tier_of(fire(pattern, "in " + pattern, repo)) == T1, pattern
    # A config word vetoes the call: no tier and no first-touch hint either.
    for pattern in ("Widget|Settings", "Settings|Widget", "Widget|API\\.config"):
        assert intent(pattern) is None
        assert fire(pattern, "cross " + pattern, tmp_path) is result, pattern
        assert fire(pattern, "in " + pattern, repo) is result, pattern
    # An ordinary text search is still a repository touch.
    _passive_member(result, fire("W.*get", "text", tmp_path))


def test_terminal_non_symbol_legs_leave_results_unchanged_in_production(load_plugin, tmp_path):
    wrap = _production(load_plugin)
    repo = tmp_path / "repo"
    _source_file(repo)
    other = _source_file(tmp_path / "other")
    elsewhere = other.parent  # another indexed repository
    (repo / "config").mkdir()
    (repo / "config/main.py").touch()
    (repo / "alias.py").symlink_to(repo / "config/main.py")
    (repo / "escape.py").symlink_to(other)
    result = '{"output":"src/main.py:1:Widget","exit_code":0}'

    def fire(command):
        return _dispatch(wrap, "terminal", {"command": command}, result, session_id=command,
                         cwd=str(repo), environ={}, getcwd=lambda: str(repo))

    for leg in ("rg 'a.b' alias.py", "rg 'a.b' escape.py", "rg 'a.b' missing.py", "rg 'a.b' src/main.py",
                "rg -e Widget -e Other src", f"rg 'a.b' {elsewhere}", f"rg -e Widget -e Other {elsewhere}",
                "grep -F -e 'Widget\nconfig' src/main.py", "grep --regexp='Widget\nconfig' src/main.py",
                "grep 'Widget\nconfig' src/main.py", "grep -n '[' src/main.py"):
        for command in (f"{leg}; rg Widget src", f"rg Widget src; {leg}", f"{leg} & rg Widget src",
                        f"rg Widget src & {leg}", f"{leg} & cat src/main.py", f"cat src/main.py; {leg}"):
            assert fire(command) is result, command
    assert _tier_of(fire("rg Widget src; grep Widget src/main.py")) == T1
    # The policy symlink check alone rejects these: every resolved anchor
    # lies in one repository, so the single-repository check would pass.
    for command in ("rg Widget escape.py", f"rg Widget escape.py; rg Widget {elsewhere}", "cat escape.py"):
        assert fire(command) is result, command
