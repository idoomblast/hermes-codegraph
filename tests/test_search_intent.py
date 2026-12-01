"""Phase C1 — classify search_files and terminal calls as symbol lookups.

The classifier never executes the search command or consults result metadata.
It inspects only the tool name and arguments plus the process environment to
decide whether a call is a conservative symbol search (one identifier or an
alternation of identifiers) inside an indexed repo, returning an immutable
``SearchIntent`` or ``None``.
"""

import os
import re

import pytest

SYMBOL = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _make_index(tmp_path, name="repo"):
    repo = tmp_path / name
    repo.mkdir()
    (repo / ".codegraph").mkdir()
    (repo / ".codegraph" / "codegraph.db").touch()
    (repo / ".git").mkdir()
    return repo


def _classify(load_plugin, tool_name, args, *, environ=None, getcwd=None,
              indexed_repo="__default__"):
    module = load_plugin("search_intent")
    if environ is None:
        environ = {}
    if getcwd is None:
        getcwd = lambda: os.getcwd()  # noqa: E731
    if indexed_repo == "__default__":
        indexed_repo = module.find_indexed_repo  # the production default
    return module.classify_search(
        tool_name, args, environ=environ, getcwd=getcwd, indexed_repo=indexed_repo,
    )


# ---------------------------------------------------------------------------
# search_files
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fields", [
    {},
    {"output_mode": "content"},
    {"path": "."},
    {"file_glob": "*.py"},
    {"path": "src"},
])
def test_search_files_accepts_single_content_identifier_with_default_fields(
    load_plugin, tmp_path, fields,
):
    repo = _make_index(tmp_path)
    src = repo / "src"
    src.mkdir()
    args = {"pattern": "load_config", **fields}
    intent = _classify(
        load_plugin, "search_files", args,
        environ={"TERMINAL_CWD": str(repo)}, getcwd=lambda: str(tmp_path),
    )
    assert intent is not None
    assert intent.symbol == "load_config"
    assert str(intent.repo) == str(repo)


@pytest.mark.parametrize(("args", "reason"), [
    ({"pattern": None}, "missing pattern"),
    ({}, "no pattern"),
    ({"pattern": "load.*config"}, "regex"),
    ({"pattern": "load config"}, "multi-word"),
    ({"pattern": " load_config "}, "whitespace multi-word"),
    ({"pattern": "load_config", "target": "files"}, "files target"),
    ({"pattern": "load_config", "output_mode": "files_only"}, "files_only"),
    ({"pattern": "load_config", "output_mode": "count"}, "count mode"),
    ({"pattern": "load_config", "file_glob": "*.json"}, "config glob"),
    ({"pattern": "load_config", "file_glob": "config.yaml"}, "config file glob"),
    ({"pattern": "load_config", "path": ".env"}, "env path"),
    ({"pattern": "load_config", "path": "config/app.py"}, "config component"),
    ({"pattern": "load_config", "path": "docs/intro.md"}, "docs path"),
    ({"pattern": "load_config", "path": "settings.py"}, "settings component"),
    ({"pattern": "load_config", "path": "README.txt"}, "text path"),
    ({"pattern": "load_config", "file_glob": "src/*.py\nx"}, "multiline glob"),
    ({"pattern": "load_config", "file_glob": "$(x)"}, "shell glob"),
    ({"pattern": "load_config", "file_glob": "*.yaml"}, "yaml glob"),
    ({"pattern": "load_config", "file_glob": "*.toml"}, "toml glob"),
    ({"pattern": "123abc"}, "leading digit"),
    ({"pattern": "load-config"}, "hyphen"),
    ({"pattern": 123}, "non-string pattern"),
    ({"pattern": "load_config", "path": 123}, "non-string path"),
    ("not-a-dict", "non-dict args"),
    (None, "none args"),
    ({"pattern": ""}, "empty pattern"),
    ({"pattern": "env"}, "config-only word rejected"),
    ({"pattern": "config"}, "config word rejected"),
    ({"pattern": "settings"}, "settings word rejected"),
])
def test_search_files_rejects_non_symbol_intent(load_plugin, tmp_path, args, reason):
    repo = _make_index(tmp_path)
    intent = _classify(
        load_plugin, "search_files", args,
        environ={"TERMINAL_CWD": str(repo)}, getcwd=lambda: str(tmp_path),
    )
    assert intent is None, f"expected None for {reason}: got {intent!r}"


# Alternations captured from live probes (deepseek-v4.1-flash exploring a JS repo):
# models batch several identifiers into one regex instead of one search per symbol.
@pytest.mark.parametrize(("pattern", "symbol"), [
    ("startOrderPolling|pollOrders|processNewChats|startChatPolling|mainSystem", "startOrderPolling"),
    ("poll\\(|pollOrders|startOrderPolling|startPolling|processNewChats|requestOrderData|"
     "requestChatData|handleClose|checkStatus|getStatus|clearCache|initialize\\(\\)", "poll"),
    ("mainSystem|autoReply|sheetDbKey|nexusAgentKey|processingOrders|failedOrders", "mainSystem"),
    ("\\bclearCache\\b|aiResponse", "clearCache"),
    ("API_ENDPOINTS\\.PRODUCT\\b|checkStatus\\(", "PRODUCT"),
    ("\\.poll\\(", "poll"),
    ("getStats\\(\\)", "getStats"),
])
def test_search_files_accepts_identifier_alternation(load_plugin, tmp_path, pattern, symbol):
    repo = _make_index(tmp_path)
    args = {"pattern": pattern, "path": str(repo), "file_glob": "*.js", "output_mode": "content",
            "limit": 60}
    intent = _classify(load_plugin, "search_files", args, environ={}, getcwd=lambda: str(tmp_path))
    assert intent == (symbol, repo)


@pytest.mark.parametrize("pattern", [
    "product-edit\\.css|MODEL_ID|API_ENDPOINTS\\.PRODUCT\\b",  # live probe: a filename alternative
    "TODO|load.*config", "foo|", "|foo", "foo||bar", "loadConfig|env", "Widget|Settings",
    "process\\.env", "(foo|bar)", "foo | bar", "foo.bar", "foo\\(bar", "foo\\)", "\\bfoo\\b\\b",
    "foo\\|bar", "foo(", "\\b|foo",
])
def test_search_files_rejects_alternation_with_a_non_symbol_alternative(load_plugin, tmp_path, pattern):
    repo = _make_index(tmp_path)
    intent = _classify(load_plugin, "search_files", {"pattern": pattern, "path": str(repo)},
                       environ={}, getcwd=lambda: str(tmp_path))
    assert intent is None, f"expected None for {pattern!r}: got {intent!r}"


def test_search_files_unindexed_repo_is_quiet(load_plugin, tmp_path):
    repo = tmp_path / "norepo"
    repo.mkdir()
    (repo / ".git").mkdir()
    args = {"pattern": "load_config"}
    intent = _classify(
        load_plugin, "search_files", args,
        environ={"TERMINAL_CWD": str(repo)}, getcwd=lambda: str(tmp_path),
    )
    assert intent is None


# ---------------------------------------------------------------------------
# terminal grep / rg
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("command", "expect_symbol"), [
    ('grep -rn "load_config" src', "load_config"),
    ("rg load_config src", "load_config"),
    ("rg -- load_config", "load_config"),
    ("grep -R -n load_config src", "load_config"),
    ("grep -rn Identifier src", "Identifier"),
    ("rg -n Identifier src", "Identifier"),
])
def test_terminal_accepts_plain_grep_and_rg_symbol_searches(
    load_plugin, tmp_path, command, expect_symbol,
):
    repo = _make_index(tmp_path)
    src = repo / "src"
    src.mkdir()
    args = {"command": command, "workdir": str(repo)}
    intent = _classify(
        load_plugin, "terminal", args,
        environ={}, getcwd=lambda: str(tmp_path),
    )
    assert intent is not None
    assert intent.symbol == expect_symbol
    assert str(intent.repo) == str(repo)


@pytest.mark.parametrize(("command", "reason"), [
    ('grep -rn "load" src | grep config', "pipe"),
    ("rg load > out.txt", "redirect"),
    ("rg load 2> err.txt", "stderr redirect"),
    ("grep -rn load\nconfig src", "multiline"),
    ("grep -rn load; ; echo x", "malformed separator"),
    ("grep $(echo load) src", "command substitution"),
    ("grep load *.py", "globbing"),
    ("FOO=1 grep load src", "env prefix"),
    ("cd src && grep load", "cd"),
    ("sudo -s grep load src", "sudo shell mode"),
    ("find src -name x", "find"),
    ('grep -rn "load src', "malformed quotes"),
    ("grep -rn load.*config src", "regex"),
    ("grep -e load -e config src", "pattern source -e"),
    ("grep -f patterns src", "pattern source -f"),
    ("rg --files src", "files flag"),
    ("grep -l load src", "list flag"),
    ("grep -c load src", "count flag"),
    ("grep -rn load config/app.py", "config path"),
    ("grep -rn load docs/intro.md", "docs path"),
    ("grep -rn load settings.py", "settings path"),
    ("grep -rn load &", "background flag"),
    ("grep load", "implicit stdin"),
    ("rg load config.py", "config file operand"),
    ("rg load *.json", "json operand"),
    ("rg load src docs", "multiple roots"),
    ("echo load_config", "not grep/rg"),
    ("grep -rn 'load' `pwd`", "backtick"),
    ("rg load\\ config src", "backslash escape"),
    ("rg --color=auto load src", "unknown flag"),
])
def test_terminal_rejects_shell_syntax_and_non_search_flags(
    load_plugin, tmp_path, command, reason,
):
    repo = _make_index(tmp_path)
    src = repo / "src"
    src.mkdir()
    args = {"command": command, "workdir": str(repo)}
    intent = _classify(
        load_plugin, "terminal", args,
        environ={}, getcwd=lambda: str(tmp_path),
    )
    assert intent is None, f"expected None for {reason}: got {intent!r}"


def test_terminal_uses_workdir_relative_to_terminal_cwd(load_plugin, tmp_path):
    repo = _make_index(tmp_path)
    src = repo / "src"
    src.mkdir()
    # workdir is a relative path resolved against TERMINAL_CWD
    args = {"command": "rg load_config src", "workdir": "repo"}
    intent = _classify(
        load_plugin, "terminal", args,
        environ={"TERMINAL_CWD": str(tmp_path)}, getcwd=lambda: str(tmp_path),
    )
    assert intent is not None
    assert intent.symbol == "load_config"
    assert str(intent.repo) == str(repo)


def test_terminal_default_cwd_when_no_workdir_for_rg(load_plugin, tmp_path):
    repo = _make_index(tmp_path)
    args = {"command": "rg load_config"}
    intent = _classify(
        load_plugin, "terminal", args,
        environ={"TERMINAL_CWD": str(repo)}, getcwd=lambda: str(repo),
    )
    assert intent is not None
    assert intent.symbol == "load_config"
    assert str(intent.repo) == str(repo)


def test_terminal_background_true_is_rejected(load_plugin, tmp_path):
    repo = _make_index(tmp_path)
    src = repo / "src"
    src.mkdir()
    args = {"command": "rg load_config src", "workdir": str(repo), "background": True}
    intent = _classify(
        load_plugin, "terminal", args,
        environ={}, getcwd=lambda: str(tmp_path),
    )
    assert intent is None


def test_terminal_command_too_large_is_rejected(load_plugin, tmp_path):
    repo = _make_index(tmp_path)
    src = repo / "src"
    src.mkdir()
    big = "rg load_config src " + "x" * 9000
    args = {"command": big, "workdir": str(repo)}
    intent = _classify(
        load_plugin, "terminal", args,
        environ={}, getcwd=lambda: str(tmp_path),
    )
    assert intent is None


def test_terminal_non_string_command_is_rejected(load_plugin, tmp_path):
    repo = _make_index(tmp_path)
    args = {"command": None, "workdir": str(repo)}
    intent = _classify(
        load_plugin, "terminal", args,
        environ={}, getcwd=lambda: str(tmp_path),
    )
    assert intent is None


# ---------------------------------------------------------------------------
# scope resolution and OSError silence
# ---------------------------------------------------------------------------


def test_search_scope_uses_terminal_base_and_targets_not_install_dir(
    load_plugin, tmp_path,
):
    repo = _make_index(tmp_path)
    src = repo / "src"
    src.mkdir()
    # install-dir-shaped directory that is NOT the indexed repo
    install = tmp_path / "install"
    install.mkdir()
    (install / ".codegraph").mkdir()
    args = {"pattern": "load_config", "path": str(src)}
    intent = _classify(
        load_plugin, "search_files", args,
        environ={"TERMINAL_CWD": str(repo)}, getcwd=lambda: str(install),
    )
    assert intent is not None
    assert str(intent.repo) == str(repo)


def test_marker_only_directory_is_quiet(load_plugin, tmp_path):
    # A directory that only has .codegraph dir (no db file) is not indexed
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".codegraph").mkdir()
    (repo / ".git").mkdir()
    args = {"pattern": "load_config"}
    intent = _classify(
        load_plugin, "search_files", args,
        environ={"TERMINAL_CWD": str(repo)}, getcwd=lambda: str(tmp_path),
    )
    assert intent is None


def test_unindexed_nested_git_root_is_quiet(load_plugin, tmp_path):
    outer = _make_index(tmp_path, "outer")
    inner = outer / "inner"
    inner.mkdir()
    (inner / ".git").mkdir()
    src = inner / "src"
    src.mkdir()
    args = {"pattern": "load_config", "path": str(src)}
    intent = _classify(
        load_plugin, "search_files", args,
        environ={"TERMINAL_CWD": str(outer)}, getcwd=lambda: str(tmp_path),
    )
    assert intent is None


def test_targets_spanning_multiple_roots_are_quiet(load_plugin, tmp_path):
    repo_a = _make_index(tmp_path, "a")
    repo_b = _make_index(tmp_path, "b")
    # terminal rg with two operands resolving to different indexed roots
    src_a = repo_a / "src"
    src_a.mkdir()
    src_b = repo_b / "src"
    src_b.mkdir()
    args = {"command": f"rg load_config {src_a} {src_b}", "workdir": str(repo_a)}
    intent = _classify(
        load_plugin, "terminal", args,
        environ={}, getcwd=lambda: str(tmp_path),
    )
    assert intent is None


def test_path_probe_exception_is_silent(load_plugin, tmp_path):
    repo = _make_index(tmp_path)

    def boom(anchor):
        raise OSError("boom")

    args = {"pattern": "load_config"}
    intent = _classify(
        load_plugin, "search_files", args,
        environ={"TERMINAL_CWD": str(repo)}, getcwd=lambda: str(tmp_path),
        indexed_repo=boom,
    )
    assert intent is None


# ---------------------------------------------------------------------------
# immutability and no subprocess
# ---------------------------------------------------------------------------


def test_search_intent_is_immutable(load_plugin, tmp_path):
    repo = _make_index(tmp_path)
    args = {"pattern": "load_config"}
    intent = _classify(
        load_plugin, "search_files", args,
        environ={"TERMINAL_CWD": str(repo)}, getcwd=lambda: str(tmp_path),
    )
    assert intent is not None
    with pytest.raises((AttributeError, TypeError)):
        intent.symbol = "other"
    with pytest.raises((AttributeError, TypeError)):
        intent.repo = tmp_path


def test_classifier_makes_no_subprocess_calls(load_plugin, tmp_path, monkeypatch):
    import subprocess

    calls = []

    def boom(*a, **k):
        calls.append(a)
        raise AssertionError("subprocess invoked")

    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)
    repo = _make_index(tmp_path)
    args = {"pattern": "load_config"}
    intent = _classify(
        load_plugin, "search_files", args,
        environ={"TERMINAL_CWD": str(repo)}, getcwd=lambda: str(tmp_path),
    )
    assert intent is not None
    assert _terminal(load_plugin, repo, "rg Widget | head -10") == ("Widget", repo)
    assert calls == []


def test_unknown_tool_name_is_none(load_plugin, tmp_path):
    repo = _make_index(tmp_path)
    intent = _classify(
        load_plugin, "read_file", {"path": str(repo / "x.py")},
        environ={"TERMINAL_CWD": str(repo)}, getcwd=lambda: str(tmp_path),
    )
    assert intent is None



def _terminal(load_plugin, cwd, command, *, environ=None, **kwargs):
    return _classify(load_plugin, "terminal", {"command": command, **kwargs},
                     getcwd=lambda: cwd, environ=environ)


def test_terminal_static_segments_follow_foreground_cwd(load_plugin, tmp_path, monkeypatch):
    repo = _make_index(tmp_path)
    spaced = _make_index(tmp_path, "my repo")
    original = _make_index(tmp_path, "original")
    child = _make_index(original)
    for root in (repo, spaced, original, child):
        (root / "src").mkdir()

    def forbid_chdir(*args):
        pytest.fail("classifier must not change process cwd")

    monkeypatch.setattr(os, "chdir", forbid_chdir)
    cases = [
        ("cd 'my repo' && rg Widget src", {"TERMINAL_CWD": str(tmp_path)}, {}, spaced),
        ("pushd ../repo; rg Widget src", {"TERMINAL_CWD": str(tmp_path)},
         {"workdir": "original"}, repo),
        ("rg Widget src", {"TERMINAL_CWD": str(tmp_path / "missing")},
         {"workdir": str(repo)}, repo),
        ("cd repo\nrg Widget src", {}, {}, child),
        ("rg Widget src || grep -r Widget src", {}, {}, original),
        ("cd repo || rg Widget src", {}, {}, None),
        ("cd repo || rg Widget missing; rg Widget src", {}, {}, child),
        ("cd repo & rg Widget src", {}, {}, original),
        ("cd missing && rg Widget src", {}, {}, None),
        ("cd $DEST; rg Widget src", {}, {}, None),
        ("rg Widget src && cd repo; rg Widget src", {}, {}, None),
    ]
    for command, environ, fields, expected in cases:
        result = _terminal(load_plugin, original, command, environ=environ, **fields)
        assert result == (None if expected is None else ("Widget", expected)), command


def test_terminal_segment_scanner_preserves_literals_and_skips_heredocs(load_plugin, tmp_path):
    repo = _make_index(tmp_path)
    (repo / "src").mkdir()
    for name in ("space here|;&>.py", "|", ";", "&", ">", "x;y.py", "a\nb.py", "x#y.py"):
        (repo / name).touch()
    fake = 'cd other\nrm src\necho hi > out\n'
    for command in (
        "rg Widget 'space here|;&>.py' '|' ';' '&' '>' x\\;y.py 'a\nb.py' x#y.py",
        'rg Wid\\\nget src # > rm',
        f"cat <<'EOF'\n{fake}EOF\nrg Widget src",
        f'cat <<-EOF\n{fake}\tEOF\nrg Widget src',
        f"cat <<FIRST <<-'SECOND'\n{fake}FIRST\n{fake}\tSECOND\nrg Widget src",
        f'cat <<EOF\njoined\\\nEOF\n{fake}E\\\nOF\nrg Widget src',
    ):
        assert _terminal(load_plugin, repo, command) == ("Widget", repo), command
    for command in ("cat <<EOF\nrg Widget src", "cat <<\nrg Widget src",
                    "rg Widget src &&", "rg Widget src | | head", "rg Widget src; 'oops",
                    "rg Widget src; cat < src", "rg Widget src\0"):
        assert _terminal(load_plugin, repo, command) is None, command


def test_terminal_pipe_allows_only_read_only_stdin_filters(load_plugin, tmp_path):
    repo = _make_index(tmp_path)
    (repo / "src").mkdir()
    (repo / "src/main.py").touch()
    for suffix in ("| head -40 | tail -n 20 | wc -l", "|\n head -40"):
        assert _terminal(load_plugin, repo, "rg Widget src " + suffix) == ("Widget", repo)
    for suffix in ("| tee out", "| head -40 src/main.py", "> out | head", "| wc >> out",
                   "| wc 2> out", "| wc &> out", "| tail -f", "| cd src"):
        assert _terminal(load_plugin, repo, "rg Widget src " + suffix) is None
    assert _terminal(load_plugin, repo, "head -40 src/main.py", background=True) is None


def test_terminal_neutral_clause_and_comment(load_plugin, tmp_path):
    repo = _make_index(tmp_path)
    (repo / "src").mkdir()
    assert _terminal(load_plugin, repo, "echo ok; rg Widget src # comment") == ("Widget", repo)


@pytest.fixture
def source_repo(tmp_path):
    repo = _make_index(tmp_path)
    (repo / "src").mkdir()
    (repo / "src/main.py").touch()
    return repo


def _inspect(load_plugin, cwd, command, **kwargs):
    return load_plugin("search_intent").inspect_terminal_call(
        {"command": command, **kwargs}, environ={}, getcwd=lambda: cwd,
    )


@pytest.mark.parametrize("prefix", [
    "env LC_ALL=C", "timeout -- 2s", "sudo -u user", "nice -n 5", "ionice -c 2 -n 3",
    "time -p", "command --", "exec", "nohup", "env LC_ALL=C timeout 2s nice -n5",
])
def test_terminal_unwraps_allowlisted_wrappers_and_consumes_options(load_plugin, source_repo, prefix):
    assert _terminal(load_plugin, source_repo, f"{prefix} rg Widget src") == ("Widget", source_repo)
    assert _inspect(load_plugin, source_repo, f"{prefix} cat src/main.py").anchors == (
        source_repo / "src/main.py",
    )


def test_terminal_wrappers_cwd_and_vetoes(load_plugin, source_repo):
    parent = source_repo.parent
    for prefix in ("env -C repo", "builtin cd repo &&"):
        assert _terminal(load_plugin, parent, f"{prefix} rg Widget src") == ("Widget", source_repo)
    result = _inspect(load_plugin, parent, "env -C repo rg Widget src; rg Another repo/src/main.py")
    assert result == ("search", "Widget", (source_repo / "src", source_repo / "src/main.py"))
    assert _inspect(load_plugin, parent, "env -C repo rg Widget src; rg Widget src") is None
    for prefix in ("sudo -u", "env -C", "timeout --", "nice -n", "ionice -c", "command -v",
                   "env -S", "time -o out", "builtin", "env RIPGREP_CONFIG_PATH=other"):
        assert _terminal(load_plugin, source_repo, f"{prefix} rg Widget src") is None, prefix
    assert _terminal(load_plugin, source_repo, "rg Widget src; env LC_ALL=C rm src") is None


@pytest.mark.parametrize("command", [
    "grep -A 3 -B2 -inC3 -n -r -i -w -F -H --include=*.py -eWidget src",
    "egrep --recursive --regexp Widget", "fgrep -R -- Widget src",
    "rg --glob '*.py' -n -- Widget src", "ag -in Widget", "ack -w Widget",
    "rg Widget", "grep -r Widget", "grep -eWidget src -n",
])
def test_terminal_search_programs_parse_symbols_context_and_filters(load_plugin, source_repo, command):
    assert _terminal(load_plugin, source_repo, command) == ("Widget", source_repo)


@pytest.mark.parametrize("command", [
    "rg -r Widget src", "grep -A -1 Widget src", "grep -A Widget src", "grep -f src/main.py src",
    "rg -eWidget --regexp=Other src", "rg -eWidget -eWidget src", "rg -l Widget src",
    "ag --count Widget src", "ack --unknown Widget src", "rg 'Widget.*' src", "grep Widget",
    "rg --glob '*.Py' config src", "rg --glob *.py Widget src", "rg Widget src/*.py",
])
def test_terminal_search_vetoes_options_and_non_symbols(load_plugin, source_repo, command):
    assert _terminal(load_plugin, source_repo, command) is None


@pytest.mark.parametrize("reader", [
    "sed -n '1,50p'", "cat", "head -40", "tail -n 20", "awk '{print $1}'",
    "awk -F ':' 'NR <= 20 {print $1}'", "less", "more", "bat --line-range 1:50", "nl -ba",
    "cat -n", "cat -b", "less -N", "less -S", "more -d", "more -s", "bat -n",
    "nl -b a -n rz -w 5",
])
def test_terminal_read_programs_return_only_existing_safe_source_targets(load_plugin, source_repo, reader):
    command = f"{reader} src/main.py"
    result = _inspect(load_plugin, source_repo, command)
    assert result == ("read", None, (source_repo / "src/main.py",))
    with pytest.raises(AttributeError):
        result.kind = "search"
    assert _terminal(load_plugin, source_repo, command) is None
    assert source_repo == load_plugin("search_intent").find_indexed_repo(result.anchors[0])


@pytest.mark.parametrize("command", [
    "sed -i 'p' src/main.py", "sed -ni.bak 'p' src/main.py", "sed --in-place=.bak p src/main.py",
    "sed 'w out' src/main.py", "sed 'e rm x' src/main.py", "sed -f script src/main.py",
    "sed 'r other' src/main.py", "tail -f src/main.py", "tail -F src/main.py",
    "tail --follow=name src/main.py", "awk -f script src/main.py",
    "awk '{system(\"ls\")}' src/main.py", "awk '{print | \"cat\"}' src/main.py",
    "awk '{print > \"out\"}' src/main.py", "awk '{getline < \"in\"}' src/main.py",
    "less -o out src/main.py", "less +!sh src/main.py", "less --use-color src/main.py",
    "cat", "cat -", "head src", "nl -w src/main.py", "bat --config-file other src/main.py",
])
def test_terminal_read_vetoes_unsafe_or_implicit_reads(load_plugin, source_repo, command):
    assert _inspect(load_plugin, source_repo, command) is None
    assert _inspect(load_plugin, source_repo, f"rg Widget src; {command}") is None


def test_terminal_rejects_mutation_config_ambiguous_roots_and_limits(load_plugin, source_repo):
    repo = source_repo
    other = _make_index(repo.parent, "other")
    inner = repo / "nested"
    inner.mkdir()
    (inner / ".git").mkdir()
    (inner / "main.py").touch()
    for mutator in ("rm", "git", "python", "pytest", "ruff", "mv", "cp"):
        for command in (mutator, f"{mutator}; rg Widget src", f"rg Widget src; {mutator}",
                        f"rg Widget src; {mutator} &"):
            assert _inspect(load_plugin, repo, command) is None, command
    for name in ("x.ENV", "x.JSON", "x.YAML", "x.YML", "x.TOML", "x.INI", "x.CFG", "x.CONF",
                 "x.MD", "x.TXT", ".EnV.local", "SETTINGS.py", "CoNfIgS.py"):
        (repo / name).touch()
        for command in (f"cat {name}", f"rg Widget src {name}", f"rg -g '*{name}' Widget src"):
            assert _inspect(load_plugin, repo, command) is None, command
    for name in ("CONFIG", "CONFIGS", "Settings", "Docs"):
        (repo / name).mkdir()
        (repo / name / "main.py").touch()
        for command in (f"rg Widget {name}/main.py", f"rg {name} src"):
            assert _inspect(load_plugin, repo, command) is None, command
    (repo / "alias.py").symlink_to("CONFIG/main.py")
    (repo / "host:remote").touch()
    for command in ("rg ENV src", "rg Widget missing", "rg Widget host:remote", "cat alias.py",
                    "rg Widget src alias.py", "rg --glob 'settings.py' Widget src"):
        assert _inspect(load_plugin, repo, command) is None, command
    assert _inspect(load_plugin, repo, "rg Widget nested/main.py").anchors == (inner / "main.py",)
    assert _terminal(load_plugin, repo, "rg Widget nested/main.py") is None
    assert _terminal(load_plugin, repo, f"rg Widget src; rg Other {other}") is None
    assert _terminal(load_plugin, repo, f"cat src/main.py; rg Other {other}") is None
    base = "rg Widget src #"
    limit = base + "é" * ((8192 - len(base)) // 2)
    limit += " " * (8192 - len(limit.encode()))
    assert _terminal(load_plugin, repo, limit) == ("Widget", repo)
    assert _terminal(load_plugin, repo, limit + "é") is None


def test_terminal_distinguishes_literal_paths_from_raw_include_globs(load_plugin, source_repo):
    name = "--include=*.py"
    path = source_repo / name
    path.touch()
    assert _inspect(load_plugin, source_repo, f"rg Widget -- '{name}'").anchors == (path,)
    assert _inspect(load_plugin, source_repo, f"rg Widget -- {name}") is None
    assert _inspect(load_plugin, source_repo, f"echo {name}; rg Widget src") is None


def test_terminal_rejects_original_config_scope_even_when_workdir_is_a_symlink(load_plugin, source_repo):
    config = source_repo / "config"
    config.mkdir()
    (config / "link").symlink_to(source_repo / "src", target_is_directory=True)
    assert _inspect(load_plugin, source_repo, "cat main.py", workdir="config/link") is None
    assert _inspect(load_plugin, source_repo, "cd config/link; cat main.py") is None


def test_terminal_inspection_prefers_first_symbol_and_keeps_anchor_order(load_plugin, source_repo):
    result = _inspect(load_plugin, source_repo,
                      "cat src/main.py; rg First src | sed -n '1,20p' | awk '{print $1}' | cat; rg Second .")
    assert result == ("search", "First", (source_repo / "src/main.py", source_repo / "src", source_repo))


@pytest.mark.parametrize("body", ["$(printf marker)", "`id`", "$HOME", r"\\$HOME", "joined\\\n$HOME"])
@pytest.mark.parametrize(("operator", "indent"), [("<<", ""), ("<<-", "\t")])
def test_terminal_vetoes_unquoted_heredoc_expansion(load_plugin, source_repo, body, operator, indent):
    command = f"cat {operator}EOF\n{indent}{body}\n{indent}EOF\nrg Widget src"
    assert _terminal(load_plugin, source_repo, command) is None


@pytest.mark.parametrize("opener", ["<<'EOF'", "<<-'EOF'", '<<"EOF"', r"<<\EOF"])
def test_terminal_skips_literal_quoted_heredoc(load_plugin, source_repo, opener):
    command = f"cat {opener}\ncd src\nrm x\n> out\n$HOME `id` $(printf marker)\nEOF\nrg Widget src"
    assert _terminal(load_plugin, source_repo, command) == ("Widget", source_repo)


def test_terminal_allows_escaped_heredoc_metacharacters(load_plugin, source_repo):
    command = "cat <<EOF\n" + r"\$HOME \`id\` \\ and \\\$HOME" + "\nE\\\nOF\nrg Widget src"
    assert _terminal(load_plugin, source_repo, command) == ("Widget", source_repo)


@pytest.mark.parametrize("leg", [
    "mkdir scratch-marker", "timeout --unknown 2s rg Widget src", "rg --files src",
    "rg Widget src | sed 'w out'", "awk '{print > \"out\"}' src/main.py", "head <<EOF",
    "printf '%n' x", "printf -- -v var '%s' x",
])
@pytest.mark.parametrize("separator", [";", "&"])
def test_terminal_validates_even_unreachable_legs(load_plugin, source_repo, leg, separator):
    body = "\nordinary body\nEOF\n" if leg.endswith("<<EOF") else " "
    command = f"cd repo || {leg}{separator}{body}rg Widget '{source_repo / 'src'}'"
    assert _terminal(load_plugin, source_repo.parent, command) is None


def test_terminal_does_not_resolve_operands_in_skipped_legs(load_plugin, source_repo):
    command = "cd repo || env -C missing rg Widget missing || cd missing; rg Widget src"
    assert _terminal(load_plugin, source_repo.parent, command) == ("Widget", source_repo)


@pytest.mark.parametrize("prefix", [
    "printf '%n' x", "printf '%1$n' x", "printf -- '%hn' x", "printf -v var '%s' x",
    "printf -- --help", "printf -- -v var '%s' x", "printf '%s %n' x y",
])
def test_terminal_vetoes_unsafe_printf(load_plugin, source_repo, prefix):
    assert _terminal(load_plugin, source_repo, f"{prefix}; rg Widget src") is None


def test_terminal_allows_simple_static_printf(load_plugin, source_repo):
    assert _terminal(load_plugin, source_repo, r"printf -- '%s\n %%n' x; rg Widget src") == ("Widget", source_repo)


@pytest.mark.parametrize("command", [
    "./cat src/main.py; rg Widget src", "bin/rg Widget src", "/tmp/rg Widget src",
    "timeout 2s ./rg Widget src", "env LC_ALL=C ./cat src/main.py; rg Widget src",
    "./env LC_ALL=C rg Widget src", "rg Widget src | ./head",
])
def test_terminal_vetoes_slash_qualified_programs(load_plugin, source_repo, command):
    assert _terminal(load_plugin, source_repo, command) is None


def test_terminal_foreground_exec_stops_routing_but_not_validation(load_plugin, source_repo):
    assert _terminal(load_plugin, source_repo, "exec cat src/main.py; rg Widget .") is None
    assert _terminal(load_plugin, source_repo, "exec rg Widget src") == ("Widget", source_repo)
    assert _inspect(load_plugin, source_repo, "exec cat src/main.py; rm x") is None
    assert _inspect(load_plugin, source_repo, "exec cat src/main.py; cat missing") == (
        "read", None, (source_repo / "src/main.py",),
    )


@pytest.mark.parametrize("prefix", ["exec cat src/main.py | head -5;", "exec cat src/main.py &"])
def test_terminal_subshell_exec_does_not_stop_parent(load_plugin, source_repo, prefix):
    assert _terminal(load_plugin, source_repo, f"{prefix} rg Widget src") == ("Widget", source_repo)


@pytest.mark.parametrize("builtin", ["cd", "pushd"])
def test_terminal_cdpath_requires_explicit_relative_or_absolute_path(load_plugin, source_repo, builtin):
    environ = {"CDPATH": str(source_repo.parent / "elsewhere")}
    assert _terminal(load_plugin, source_repo, f"{builtin} src; rg Widget .", environ=environ) is None
    for operand in (".", "./src", "./src/..", str(source_repo / "src")):
        assert _terminal(load_plugin, source_repo, f"{builtin} {operand}; rg Widget .", environ=environ) == (
            "Widget", source_repo,
        )


@pytest.mark.parametrize("command", [
    "cd cg_plugin/paths.py/..; rg Widget .", "cat cg_plugin/paths.py/.; rg Widget src",
    "cat cg_plugin/paths.py/; rg Widget src", "rg Widget cg_plugin/paths.py/../paths.py",
])
def test_terminal_does_not_traverse_regular_files(load_plugin, source_repo, command):
    (source_repo / "cg_plugin").mkdir()
    (source_repo / "cg_plugin/paths.py").touch()
    assert _inspect(load_plugin, source_repo, command) is None


def test_terminal_tracks_logical_directory_changes_but_resolves_physical_anchors(load_plugin, source_repo):
    physical = source_repo / "sub/dir"
    physical.mkdir(parents=True)
    (physical / "main.py").touch()
    (source_repo / "bin_link").symlink_to(physical, target_is_directory=True)
    assert _inspect(load_plugin, source_repo, "cd bin_link; cd ..; rg Widget src") == (
        "search", "Widget", (source_repo / "src",),
    )
    assert _inspect(load_plugin, source_repo, "pushd bin_link; cat main.py") == (
        "read", None, (physical / "main.py",),
    )
    assert _inspect(load_plugin, source_repo, "cd bin_link; rg Widget ..") is None


@pytest.mark.parametrize("glob", [
    "[", "a].py", "[z-a].py", "*.{py,js}", "@(*.py)", "!(*.py)", "*.jso[n]", "*.y*ml",
    "*.e?v", ".env*", "[.]env*", "[c]onfig*", "[s]ettings.py", "*.p?", "conf*g.py", "*",
])
def test_terminal_vetoes_malformed_or_config_selecting_filters(load_plugin, source_repo, glob):
    assert _terminal(load_plugin, source_repo, f"rg --glob '{glob}' Widget src") is None
    assert _terminal(load_plugin, source_repo, f"grep -r --include='{glob}' Widget src") is None


@pytest.mark.parametrize("filter_", ["head -n 1 -", "wc -l -", "cat -- -", "awk '{print $1}' -"])
def test_terminal_accepts_one_explicit_stdin_operand_only_in_filters(load_plugin, source_repo, filter_):
    assert _terminal(load_plugin, source_repo, f"rg Widget src | {filter_}") == ("Widget", source_repo)
    assert _inspect(load_plugin, source_repo, f"rg Widget src | {filter_} -") is None
    assert _inspect(load_plugin, source_repo, f"rg Widget src; {filter_}") is None


def test_terminal_awk_print_handles_fields_and_long_invalid_whitespace(load_plugin, source_repo):
    command = "rg Widget src | awk 'FNR >= 2 { print $1, NF, NR ; }'"
    assert _terminal(load_plugin, source_repo, command) == ("Widget", source_repo)
    assert _inspect(load_plugin, source_repo, "rg Widget src | awk '{print $1" + " " * 6000 + "x}'") is None
    assert _inspect(load_plugin, source_repo, "rg Widget src | awk '{print\u00a0}'") is None


@pytest.mark.parametrize("option", ["--signal=NotASignal", "-s NotASignal", "-s -1"])
def test_terminal_vetoes_invalid_timeout_signal(load_plugin, source_repo, option):
    assert _terminal(load_plugin, source_repo, f"timeout {option} 2s rg Widget src") is None


@pytest.mark.parametrize("signal", ["TERM", "SIGTERM", "KILL", "SIGKILL", "HUP", "INT", "QUIT", "USR1", "USR2", "0"])
def test_terminal_accepts_timeout_signal_names_and_numbers(load_plugin, source_repo, signal):
    assert _terminal(load_plugin, source_repo, f"timeout --signal={signal} 2s rg Widget src") == (
        "Widget", source_repo,
    )


# ---------------------------------------------------------------------------
# regex alternation, non-symbol legs and tilde (shapes from live probes)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("command", "symbol"), [
    ("rg -n 'pollOrders|startOrderPolling' src", "pollOrders"),
    ("egrep -rn 'pollOrders|startOrderPolling' src", "pollOrders"),
    ("grep -rnE 'pollOrders|startOrderPolling' src", "pollOrders"),
    ("grep -rn 'pollOrders\\|startOrderPolling' src", "pollOrders"),
    ("grep -rn '\\.poll(\\|startPolling' src", "poll"),
    ("grep -rn 'checkStatus()' src", "checkStatus"),
    ("rg 'checkStatus\\(\\)|\\bgetStats\\b' src", "checkStatus"),
    ("ag 'API_ENDPOINTS\\.PRODUCT' src", "PRODUCT"),
])
def test_terminal_accepts_identifier_alternation_in_each_regex_dialect(
    load_plugin, source_repo, command, symbol,
):
    assert _terminal(load_plugin, source_repo, command) == (symbol, source_repo)


@pytest.mark.parametrize("command", [
    "grep -rn 'pollOrders|startOrderPolling' src",   # BRE: a bare '|' is a literal
    "rg 'pollOrders\\|startOrderPolling' src",       # rg: '\|' is an escaped literal
    "grep -F 'pollOrders\\|startOrderPolling' src",  # fixed strings never alternate
    "rg -F 'pollOrders|startOrderPolling' src",
    "fgrep -r 'pollOrders|startOrderPolling' src",
    "grep -rn 'checkStatus\\(' src",                 # BRE: '\(' opens a group
    "rg 'checkStatus(' src",                         # ERE: '(' opens a group
    "rg -F 'checkStatus(' src",
    "rg 'Widget|' src", "rg 'params.type|type,' src",
])
def test_terminal_alternation_respects_dialect_and_rejects_non_symbols(load_plugin, source_repo, command):
    assert _terminal(load_plugin, source_repo, command) is None


def test_terminal_live_probe_regex_leg_skips_the_whole_command(load_plugin, source_repo):
    # Live probe: one regex leg beside symbol legs skips the whole command.
    (source_repo / "services").mkdir()
    (source_repo / "services/api.service.js").touch()
    command = (
        f"cd {source_repo} && echo 'clearCache in api.service:' && grep -n \"clearCache\" "
        "services/api.service.js || echo '(tidak ada)'; echo '--- handleClose refs:' && "
        "grep -rn \"handleClose\" --include=*.js . ; echo '--- type param sendReply:' && "
        "grep -n \"params.type\\|type,\" services/api.service.js | head -20"
    )
    assert _terminal(load_plugin, source_repo.parent, command) is None


_NON_SYMBOL_LEGS = [
    "rg 'Widget.*' src", "grep -rn 'params.type\\|type,' src", "rg -e Widget -e Other src",
    "grep -n 'a.b' src/main.py | head -5",
    # GNU grep reads a newline inside one pattern argument as a pattern list.
    "grep -F -e 'Widget\nconfig' src/main.py", "grep 'Widget\nconfig' src/main.py",
    "grep --regexp='Widget\nconfig' src/main.py", "grep -F 'Widget\nOther' src/main.py",
    "grep 'Widget\nOther' src/main.py", "rg 'Widget\nOther' src",
    # Expressions the engines reject.
    "grep -n '[' src/main.py", "rg '[' src",
]


@pytest.mark.parametrize("leg", _NON_SYMBOL_LEGS)
@pytest.mark.parametrize("shape", [
    "{leg}; {sym}", "{sym}; {leg}", "{leg} && {sym}", "{sym} || {leg}",
    "{leg} & {sym}", "{sym} & {leg}", "cd . || {leg}; {sym}",
])
def test_terminal_any_non_symbol_search_leg_skips_the_whole_call(load_plugin, source_repo, leg, shape):
    command = shape.format(leg=leg, sym="rg Widget src")
    assert _terminal(load_plugin, source_repo, command) is None


@pytest.mark.parametrize("leg", _NON_SYMBOL_LEGS)
def test_terminal_non_symbol_search_beside_a_read_skips_the_call(load_plugin, source_repo, leg):
    assert _inspect(load_plugin, source_repo, leg) is None
    assert _inspect(load_plugin, source_repo, f"cat src/main.py; {leg}") is None


@pytest.mark.parametrize("leg", [
    "rg 'a.b' config/app.py", "rg 'a.b' host:remote", "rg ENV src", "rg 'Widget|config' src",
    "rg '\\benv\\b' src", "grep 'a.b'", "rg --files src", "rg -l 'a.b' src", "rg 'a.b' src > out",
    # Unreachable, so only the static target check can reject it.
    "cd . || rg 'a.b' config/app.py",
])
def test_terminal_non_symbol_search_leg_is_still_validated(load_plugin, source_repo, leg):
    assert _terminal(load_plugin, source_repo, f"{leg}; rg Widget src") is None
    assert _terminal(load_plugin, source_repo, f"rg Widget src; {leg}") is None


@pytest.fixture
def tilde_tree(tmp_path):
    """HOME is ``h``; siblings catch a wrong expansion of ``~user``/``~+``/``~-``, and literal
    ``~`` directories (under the tree and under ``h``) catch a tilde read as a plain name."""
    (tmp_path / "h").mkdir()
    for parent in ("h", "hroot", "h+", "h-", "relative", "~", "h/~"):
        (tmp_path / parent).mkdir(exist_ok=True)
        repo = _make_index(tmp_path / parent)
        (repo / "src").mkdir()
        (repo / "src/main.py").touch()
    return tmp_path


_UNQUOTED_TILDE_COMMANDS = (
    "cd ~/repo && rg Widget src", "cd ~ && cd repo && rg Widget src",
    "rg Widget ~/repo/src", "cd ~/repo; rg Widget src | head -5",
    # Bash joins a line continuation before it reads the tilde prefix.
    "cd ~\\\n/repo && rg Widget src", "rg Widget ~\\\n/repo/src",
    "cd ~\\\n && cd repo && rg Widget src",
)


@pytest.mark.parametrize("command", _UNQUOTED_TILDE_COMMANDS)
def test_terminal_unquoted_tilde_skips_the_call_whatever_home_is(load_plugin, tilde_tree, command, monkeypatch):
    # Bash expands these from the terminal's own HOME, which the middleware is never given,
    # so no HOME the classifier can see (call environment or process) may stand in for it.
    h = tilde_tree / "h"
    monkeypatch.setenv("HOME", str(h))
    for environ in ({}, {"HOME": str(h)}):
        assert _terminal(load_plugin, tilde_tree, command, environ=environ) is None, environ


@pytest.mark.parametrize("command", [
    "cd ~root/repo && rg Widget src", "cd ~+/repo && rg Widget src", "cd ~-/repo && rg Widget src",
    'cd ~"/repo" && rg Widget src', "cd ~\\\nroot/repo && rg Widget src", "cd ~\\\n+/repo && rg Widget src",
])
def test_terminal_user_tilde_prefixes_skip_the_call(load_plugin, tilde_tree, command):
    # Any reading of these, expanded or literal, lands on an existing indexed repo.
    assert _terminal(load_plugin, tilde_tree, command, environ={"HOME": str(tilde_tree / "h")}) is None


@pytest.mark.parametrize("command", [
    "cd '~/repo' && rg Widget src", 'cd "~/repo" && rg Widget src', "cd \\~/repo && rg Widget src",
])
def test_terminal_quoted_tilde_is_a_literal_directory_name(load_plugin, tilde_tree, command):
    # Bash never expands a quoted or escaped `~`: it names the `~` directory under the cwd.
    assert _terminal(load_plugin, tilde_tree, command, environ={"HOME": str(tilde_tree / "h")}) == (
        "Widget", tilde_tree / "~/repo",
    )


def test_terminal_tilde_skip_uses_the_production_inspector(load_plugin, tilde_tree, monkeypatch):
    # The inspector the middleware calls, not just the classifier, must refuse the tilde.
    h = tilde_tree / "h"
    monkeypatch.setenv("HOME", str(h))
    inspect = load_plugin("search_intent").inspect_terminal_call
    for environ in ({}, {"HOME": str(h)}):
        for command in ("cd ~/repo && rg Widget src", "rg Widget ~/repo/src", "cat ~/repo/src/main.py"):
            assert inspect({"command": command}, environ=environ, getcwd=lambda: str(tilde_tree)) is None


def test_terminal_tilde_skip_leaves_ordinary_calls_routed(load_plugin, tilde_tree):
    # Only an unquoted `~` in a word is refused: the same search through an absolute or relative
    # path, and a quoted or escaped `~` or one in a `#` comment, a heredoc delimiter or a heredoc
    # body (Bash never expands those), still route.
    repo = tilde_tree / "h/repo"
    home = {"HOME": str(tilde_tree / "h")}
    for cwd, command in ((tilde_tree, f"cd {repo} && rg Widget src"), (tilde_tree, f"rg Widget {repo}/src"),
                         (repo, "rg Widget src"), (repo, "echo 'see ~/notes' && rg Widget src"),
                         (repo, 'echo "~/x" && rg Widget src'), (repo, "echo \\~/x && rg Widget src"),
                         (repo, "cat <<'EOF'\n~/notes\nEOF\nrg Widget src"),
                         (repo, "cat <<EOF\n~/notes\nEOF\nrg Widget src"), (repo, "rg Widget src # see ~/notes"),
                         (repo, "cat <<~EOF\n~/notes\n~EOF\nrg Widget src")):
        assert _terminal(load_plugin, cwd, command, environ=home) == ("Widget", repo), command


def test_terminal_cwd_tilde_expands_from_the_process_home_like_the_host(load_plugin, tilde_tree, monkeypatch):
    # TERMINAL_CWD is not a tool argument: the host expands its `~` with os.path.expanduser in the
    # gateway process, so the classifier anchors relative paths in the same directory.
    h = tilde_tree / "h"
    monkeypatch.setenv("HOME", str(h))
    environ = {"TERMINAL_CWD": "~/repo"}
    assert _terminal(load_plugin, tilde_tree, "rg Widget src", environ=environ) == ("Widget", h / "repo")
    assert _classify(load_plugin, "search_files", {"pattern": "Widget", "path": "src"}, environ=environ,
                     getcwd=lambda: str(tilde_tree)) == ("Widget", h / "repo")
    module = load_plugin("search_intent")
    inspection = module.inspect_terminal_call({"command": "rg Widget src"}, environ=environ,
                                              getcwd=lambda: str(tilde_tree), check_target=lambda *a: None)
    assert inspection is not None and inspection.anchors == (h / "repo/src",)
    anchor, symbol = module.inspect_search_files_call({"pattern": "Widget", "path": "src"}, environ=environ,
                                                      getcwd=lambda: str(tilde_tree), check_target=lambda *a: None)
    assert (anchor, symbol) == (h / "repo/src", "Widget")


@pytest.mark.parametrize("word", ["a~b", "a=~/x", "x:~/y", "PATH=a:~/bin", "a=~", "--include=~/y"])
def test_terminal_any_unquoted_tilde_skips_the_call(load_plugin, tilde_tree, word):
    # Bash also expands `~` after `=` and `:` in assignment-like words (`a=~/x`, `a=x:~/y`),
    # so the classifier refuses every unquoted `~`, a superset of the positions Bash expands.
    repo = tilde_tree / "h/repo"
    assert _terminal(load_plugin, repo, f"echo {word} && rg Widget src", environ={"HOME": str(tilde_tree / "h")}) is None


def test_terminal_live_probe_tilde_chain_is_skipped(load_plugin, tmp_path):
    # The shape a probe prompt produced (`cd ~/<repo> && grep ...`) is skipped; the same
    # chain with the absolute path the host reports as the result cwd still routes.
    repo = _make_index(tmp_path, "shopee-v4")
    (repo / "services").mkdir()
    (repo / "services/chat.service.js").touch()
    chain = (
        ' && echo "=== mainSystem dipakai di mana? ===" && grep -rn "mainSystem" '
        '--include=*.js . ; echo; echo "=== ChatService.poll dipanggil? ===" && grep -rn '
        '"\\\\.poll(\\\\|startPolling\\\\|pollOrders\\\\|startOrderPolling" --include=*.js . ; echo; '
        'echo "=== aiResponse refs di chat.service ===" && grep -n "aiResponse" services/chat.service.js'
    )
    environ = {"HOME": str(tmp_path)}
    assert _terminal(load_plugin, tmp_path, "cd ~/shopee-v4" + chain, environ=environ) is None
    assert _terminal(load_plugin, tmp_path, f"cd {repo}" + chain, environ=environ) == ("mainSystem", repo)


@pytest.mark.parametrize("workdir", ["~/repo", "~", "~/", "~root/repo", "~+/repo"])
def test_terminal_tilde_workdir_skips_the_call(load_plugin, tilde_tree, workdir, monkeypatch):
    # The host expands a `~` workdir with its own subprocess HOME; the plugin cannot see it.
    h = tilde_tree / "h"
    monkeypatch.setenv("HOME", str(h))
    for command in ("rg Widget src", "cd repo && rg Widget src", f"rg Widget {h}/repo/src"):
        for environ in ({}, {"HOME": str(h)}):
            assert _terminal(load_plugin, h, command, environ=environ, workdir=workdir) is None, command
    assert _terminal(load_plugin, tilde_tree, "rg Widget src", workdir=str(h / "repo")) == ("Widget", h / "repo")


@pytest.mark.parametrize("path", ["~/repo", "~/repo/src", "~", "~/"])
def test_search_files_tilde_path_skips_the_call(load_plugin, tilde_tree, path, monkeypatch):
    h = tilde_tree / "h"
    monkeypatch.setenv("HOME", str(h))
    module = load_plugin("search_intent")
    args = {"pattern": "Widget", "path": path}
    for environ in ({}, {"HOME": str(h)}):
        assert _classify(load_plugin, "search_files", args, environ=environ, getcwd=lambda: str(h)) is None
        assert module.inspect_search_files_call(args, environ=environ, getcwd=lambda: str(h),
                                                check_target=lambda *a: None) is None
    absolute = {"pattern": "Widget", "path": str(h / "repo/src")}
    assert _classify(load_plugin, "search_files", absolute, getcwd=lambda: str(h)) == ("Widget", h / "repo")


# ---------------------------------------------------------------------------
# gate remediation: non-symbol legs, matcher conflicts, tilde edges
# ---------------------------------------------------------------------------


@pytest.fixture
def linked_repo(source_repo):
    """A config alias, a cross-repo symlink and a missing name beside ``src``."""
    other = _make_index(source_repo.parent, "other")
    (other / "src").mkdir()
    (other / "src/main.py").touch()
    (source_repo / "config").mkdir()
    (source_repo / "config/main.py").touch()
    (source_repo / "alias.py").symlink_to(source_repo / "config/main.py")
    (source_repo / "escape.py").symlink_to(other / "src/main.py")
    return source_repo


@pytest.mark.parametrize("target", ["alias.py", "escape.py", "missing.py", "src/main.py"])
@pytest.mark.parametrize("pattern", ["'a.b'", "-e Widget -e Other"])
def test_terminal_non_symbol_leg_skips_the_call_whatever_its_target(load_plugin, linked_repo, target, pattern):
    leg = f"rg {pattern} {target}"
    assert _terminal(load_plugin, linked_repo, f"{leg}; rg Widget src") is None
    assert _terminal(load_plugin, linked_repo, f"rg Widget src; {leg}") is None
    command = f"cd repo || {leg}; rg Widget src"
    assert _terminal(load_plugin, linked_repo.parent, command) is None


@pytest.mark.parametrize("command", [
    "grep -EF Widget src", "grep -FE Widget src", "grep -rnE -F Widget src",
    "grep --extended-regexp --fixed-strings Widget src", "grep --fixed-strings -E Widget src",
    "egrep -F Widget src", "egrep --fixed-strings Widget src",
    "fgrep -E Widget src", "fgrep --extended-regexp Widget src",
    "grep -EF Widget src; rg Other src", "rg Other src; grep -FE Widget src",
])
def test_terminal_rejects_conflicting_grep_matchers(load_plugin, source_repo, command):
    # GNU grep exits 2 ("conflicting matchers specified") for each of these.
    assert _terminal(load_plugin, source_repo, command) is None


@pytest.mark.parametrize("command", [
    "grep -EE Widget src", "grep -FF Widget src", "grep -E --extended-regexp Widget src",
    "egrep -E Widget src", "fgrep -F Widget src", "fgrep --fixed-strings Widget src",
])
def test_terminal_accepts_repeated_matching_grep_matchers(load_plugin, source_repo, command):
    assert _terminal(load_plugin, source_repo, command) == ("Widget", source_repo)


@pytest.mark.parametrize("home", [
    "{h}", "{h}/", "{h}//", "{h}/.", "{t}/hroot/../h", "{t}//h", "/{h}", "/", "", "relative", "/x\0y", None,
])
def test_terminal_tilde_skips_the_call_for_any_home_spelling(load_plugin, tilde_tree, home):
    # No HOME spelling, canonical or not, makes the classifier expand a tilde word.
    h = tilde_tree / "h"
    environ = {} if home is None else {"HOME": home.format(h=h, t=tilde_tree)}
    for command in ("cd ~/repo && rg Widget src", "rg Widget ~/repo/src", "cd ~ && cd repo && rg Widget src",
                    f"cd ~{h}/repo && rg Widget src"):
        assert _terminal(load_plugin, tilde_tree, command, environ=environ) is None, (home, command)


def test_terminal_tilde_skips_the_call_when_home_names_a_file(load_plugin, tilde_tree):
    repo = tilde_tree / "h/repo"
    source = repo / "src/main.py"
    for command in ("grep Widget ~; grep Widget src/main.py", "grep Widget ~/; grep Widget src/main.py"):
        assert _terminal(load_plugin, repo, command, environ={"HOME": str(source)}) is None, command


def test_terminal_leading_double_slash_stays_a_remote_operand(load_plugin, tilde_tree):
    repo = tilde_tree / "h/repo"
    for command in (f"cd /{repo} && rg Widget src", f"rg Widget /{repo}/src"):
        assert _terminal(load_plugin, tilde_tree, command) is None, command


@pytest.mark.parametrize(("pattern", "symbol"), [("Widget|API\\.JSON", "Widget"), ("API\\.JSON|Widget", "JSON")])
def test_search_files_identifier_alternation_is_not_a_filename(load_plugin, tmp_path, pattern, symbol):
    repo = _make_index(tmp_path)
    intent = _classify(load_plugin, "search_files", {"pattern": pattern, "path": str(repo)},
                       environ={}, getcwd=lambda: str(tmp_path))
    assert intent == (symbol, repo)


def test_search_files_escaped_dotted_filename_is_a_member_name_but_plain_one_is_text(load_plugin, tmp_path):
    # An escaped dot is member qualification (C1); the plain spelling is a regex.
    repo = _make_index(tmp_path)
    module = load_plugin("search_intent")

    def both(pattern):
        args = {"pattern": pattern, "path": str(repo)}
        intent = _classify(load_plugin, "search_files", args, environ={}, getcwd=lambda: str(tmp_path))
        inspected = module.inspect_search_files_call(args, environ={}, getcwd=lambda: str(tmp_path),
                                                     check_target=lambda *a: None)
        return intent, inspected

    assert both("package\\.json") == (("json", repo), (repo, "json"))
    assert both("package.json") == (None, None)
    assert both("Widget|config\\.json") == (None, None)


def test_search_files_modes_judge_alternations_by_name_and_text_as_a_whole(load_plugin, tmp_path):
    # One parsed outcome for every output mode: an identifier alternation is
    # judged name by name in either order, a text pattern as a whole.
    repo = _make_index(tmp_path)
    inspect = load_plugin("search_intent").inspect_search_files_call

    def touch(pattern, mode):
        return inspect({"pattern": pattern, "path": str(repo), "output_mode": mode}, environ={},
                       getcwd=lambda: str(tmp_path), check_target=lambda *a: None)

    for mode in ("count", "files_only"):
        for pattern in ("Widget|API\\.JSON", "API\\.JSON|Widget", "package\\.json"):
            assert touch(pattern, mode) == (repo, None), (pattern, mode)
        for pattern in ("Widget|Settings", "Settings|Widget", "package.json", "config", "README.md"):
            assert touch(pattern, mode) is None, (pattern, mode)
    for pattern, symbol in (("Widget|API\\.JSON", "Widget"), ("API\\.JSON|Widget", "JSON")):
        assert touch(pattern, "content") == (repo, symbol)
