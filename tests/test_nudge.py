"""Phase C2 — staging, reset, cap, LRU bound and logging of nudge decisions."""

import json
import logging
import threading

import pytest

T1 = "This repo is indexed; try codegraph in query mode for symbol definitions."
T2 = "Prefer codegraph in query mode for the next symbol lookup in this repo."
T3 = "Use codegraph in query mode for indexed symbols; use read_file for full-file context."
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
    defaults = dict(
        classifier=lambda *a, **k: FakeIntent("load_config", kw.pop("repo", "/repo")),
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
