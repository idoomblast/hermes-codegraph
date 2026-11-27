"""Phase C1 — classify search_files and terminal calls as symbol lookups.

The classifier never executes the search command or consults result metadata.
It inspects only the tool name and arguments plus the process environment to
decide whether a call is a conservative single-symbol search inside an indexed
repo, returning an immutable ``SearchIntent`` or ``None``.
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
    ("grep -rn load; echo x", "semicolon"),
    ("grep $(echo load) src", "command substitution"),
    ("grep load *.py", "globbing"),
    ("FOO=1 grep load src", "env prefix"),
    ("cd src && grep load", "cd"),
    ("sudo grep load src", "sudo"),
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
    ('grep -rn "load_config" src # comment', "comment"),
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
    assert calls == []


def test_unknown_tool_name_is_none(load_plugin, tmp_path):
    repo = _make_index(tmp_path)
    intent = _classify(
        load_plugin, "read_file", {"path": str(repo / "x.py")},
        environ={"TERMINAL_CWD": str(repo)}, getcwd=lambda: str(tmp_path),
    )
    assert intent is None
