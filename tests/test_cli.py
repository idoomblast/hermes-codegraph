import json
import subprocess

import pytest

MODES = ["query", "explore", "node", "callers", "callees", "impact", "affected", "sync", "status"]
BIN = "/fake/bin/codegraph"


@pytest.fixture
def cli(load_plugin, tmp_path):
    module = load_plugin("cli")
    calls = []
    lookups = []
    env = {}

    def which(name):
        lookups.append(name)
        return BIN

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, "fake output", "")

    def handler(**overrides):
        deps = dict(which=which, run=run, environ=env, getcwd=lambda: str(tmp_path))
        return module.make_handler(**(deps | overrides))

    return module, handler, calls, lookups, env


@pytest.mark.parametrize(("mode", "fields", "suffix", "timeout"), [
    ("query", {"query": "foo"}, ["-p", "R", "--", "foo"], 10),
    ("explore", {"query": "foo bar"}, ["-p", "R", "--", "foo bar"], 30),
    ("node", {"path": "src/f.py"}, ["-p", "D", "--file", "F"], 10),
    ("node", {"query": "foo", "path": "src/f.py", "repo": "."},
     ["-p", "R", "--file", "F", "--", "foo"], 10),
    ("callers", {"query": "foo"}, ["-p", "R", "--", "foo"], 10),
    ("callees", {"query": "foo"}, ["-p", "R", "--", "foo"], 10),
    ("impact", {"query": "foo"}, ["-p", "R", "--", "foo"], 10),
    ("affected", {"path": "src/f.py", "query": "./f.py\ng.py\n\ng.py"},
     ["-p", "D", "--", "F", "G"], 10),
    ("sync", {"repo": "src"}, ["--", "R"], 10),
    ("status", {"repo": "src"}, ["--", "D"], 10),
    ("status", {"path": "src/f.py"}, ["--", "D"], 10),
])
def test_handler_dispatches_all_modes(cli, tmp_path, mode, fields, suffix, timeout):
    _, handler, calls, lookups, _ = cli
    src = tmp_path / "src"
    src.mkdir()
    source = src / "f.py"
    source.touch()
    index = tmp_path / ".codegraph"
    index.mkdir()
    (index / "codegraph.db").touch()
    args = dict(fields) if mode == "query" else dict(fields, mode=mode)
    result = handler()(args, task_id="ignored")
    assert json.loads(result) == {"ok": True, "mode": mode, "output": "fake output", "truncated": False}
    symbols = {"R": tmp_path, "D": src, "F": source, "G": src / "g.py"}
    assert lookups == ["codegraph"]
    assert calls == [([BIN, mode, *(str(symbols.get(arg, arg)) for arg in suffix)], {
        "cwd": str(src if suffix[1] == "D" else tmp_path), "timeout": timeout,
        "shell": False, "stdin": subprocess.DEVNULL, "capture_output": True,
        "encoding": "utf-8", "errors": "replace", "check": False,
    })]


def test_payload_is_one_safe_operand_not_shell_or_cli_flags(cli):
    _, handler, calls, _, _ = cli
    payload = "--help; $(echo test)"
    assert json.loads(handler()({"query": payload}))["ok"]
    argv, kwargs = calls[0]
    assert argv[-2:] == ["--", payload]
    assert kwargs["shell"] is False


def test_relative_path_lookup_is_resolved_before_changing_child_cwd(cli, tmp_path, monkeypatch):
    _, handler, calls, _, _ = cli
    child_cwd = tmp_path / "child"
    child_cwd.mkdir()
    monkeypatch.chdir(tmp_path)
    result = json.loads(handler(which=lambda _: "bin/codegraph")({"mode": "status", "repo": "child"}))
    assert result["ok"]
    assert calls[0][0][0] == str(tmp_path / "bin" / "codegraph")
    assert calls[0][1]["cwd"] == str(child_cwd)


@pytest.mark.parametrize("args", [
    None, [], "", {}, {"mode": "init"}, {"mode": []}, {"extra": 1},
    {"query": "  "}, {"query": "f\0g"}, {"query": 3}, {"repo": "", "query": "x"},
    *({"mode": mode} for mode in MODES[:7]),
    {"mode": "affected", "query": " \n  "}, {"mode": "status", "query": "x"},
    {"mode": "sync", "repo": ".", "query": "x"},
])
def test_invalid_mode_and_mode_arguments_never_launch(cli, args):
    _, handler, calls, lookups, _ = cli
    result = json.loads(handler()(args))
    assert not result["ok"] and result["error"]["code"] == "invalid_arguments"
    assert not calls and not lookups


@pytest.mark.parametrize(("fault", "code"), [
    ("timeout", "timeout"), ("nonzero", "nonzero_exit"),
    ("missing", "binary_missing"), ("spawn", "execution_error"),
    ("lookup", "execution_error"),
])
def test_timeout_nonzero_missing_binary_and_spawn_exception_are_structured(cli, fault, code):
    _, handler, calls, _, _ = cli

    def which(name):
        if fault == "lookup":
            raise OSError("lookup failure")
        return None if fault == "missing" else BIN

    def run(argv, **kwargs):
        calls.append(argv)
        if fault == "timeout":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        if fault == "spawn":
            raise OSError("spawn failure")
        return subprocess.CompletedProcess(argv, 2, "", "diagnostic")

    result = json.loads(handler(which=which, run=run)({"query": "foo"}))
    assert not result["ok"] and result["error"]["code"] == code
    assert result["mode"] == "query" and not result["truncated"]
    if fault == "nonzero":
        assert result["error"]["returncode"] == 2
        assert "diagnostic" in result["error"]["message"]
    assert len(calls) == (0 if fault in ("missing", "lookup") else 1)


def test_output_and_error_are_bounded_without_invalid_json(cli):
    _, handler, _, _, _ = cli
    text = "界" * 50000
    marker = "\n[codegraph output truncated]"
    for status in (0, 1):
        def run(argv, **kwargs):
            return subprocess.CompletedProcess(argv, status, text, text)

        result = json.loads(handler(run=run)({"query": "foo"}))
        bounded = result["output"] if status == 0 else result["error"]["message"]
        assert result["truncated"] is True
        assert len(bounded) == (24000 if status == 0 else 1024)
        assert bounded.endswith(marker) and bounded.startswith("界")


def test_sync_and_affected_require_explicit_scope(cli, tmp_path):
    _, handler, calls, lookups, env = cli
    h = handler()
    assert json.loads(h({"mode": "sync"}))["error"]["code"] == "not_indexed"
    index = tmp_path / ".codegraph"
    index.mkdir()
    (index / "codegraph.db").touch()
    assert json.loads(h({"mode": "affected"}))["error"]["code"] == "invalid_arguments"
    inner = tmp_path / "inner"
    inner.mkdir()
    (inner / ".git").touch()
    assert json.loads(h({"mode": "sync", "repo": "inner"}))["error"]["code"] == "not_indexed"
    env["TERMINAL_CWD"] = "missing"
    assert json.loads(h({"mode": "sync"}))["error"]["code"] == "invalid_cwd"
    assert not calls and not lookups
    assert json.loads(h({"mode": "sync", "repo": str(tmp_path)}))["ok"]
    assert calls[0][0] == [BIN, "sync", "--", str(tmp_path)]
    calls.clear()
    env["TERMINAL_CWD"] = str(tmp_path)
    assert json.loads(h({"mode": "sync"}))["ok"]
    assert calls[0][0] == [BIN, "sync", "--", str(tmp_path)]


def test_explicit_repo_wins_over_ambient_terminal_cwd(cli, tmp_path):
    _, handler, calls, _, env = cli
    ambient = tmp_path / "ambient"
    ambient.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    env["TERMINAL_CWD"] = str(ambient)
    result = json.loads(handler()({"mode": "status", "repo": str(repo)}))
    assert result["ok"]
    assert calls[0][0] == [BIN, "status", "--", str(repo)]
    assert calls[0][1]["cwd"] == str(repo)


def test_session_cwd_wins_over_ambient_terminal_cwd(cli, tmp_path):
    """The gateway's process-global TERMINAL_CWD must not decide another session's tree."""
    _, handler, calls, _, env = cli
    launch = tmp_path / "launch"
    session = tmp_path / "session"
    (session / ".codegraph").mkdir(parents=True)
    (session / ".codegraph" / "codegraph.db").touch()
    launch.mkdir()
    env["TERMINAL_CWD"] = str(launch)

    # No repo named: the session cwd decides, not the launch dir.
    result = json.loads(handler(session_cwd=str(session))({"mode": "status"}))
    assert result["ok"]
    assert calls[0][0] == [BIN, "status", "--", str(session)]

    # An explicit repo still overrides the session cwd.
    other = tmp_path / "other"
    other.mkdir()
    calls.clear()
    assert json.loads(handler(session_cwd=str(session))({"mode": "status", "repo": str(other)}))["ok"]
    assert calls[0][0] == [BIN, "status", "--", str(other)]


def test_tool_schema_is_one_function_with_all_modes(cli):
    module, *_ = cli
    assert set(module.SCHEMA) == {"name", "description", "parameters"}
    assert module.SCHEMA["name"] == "codegraph"
    params = module.SCHEMA["parameters"]
    assert params["type"] == "object" and params["additionalProperties"] is False
    assert not params.get("required")
    assert {key: spec["type"] for key, spec in params["properties"].items()} == {
        "mode": "string", "query": "string", "repo": "string", "path": "string",
    }
    assert params["properties"]["mode"]["enum"] == MODES
    assert params["properties"]["mode"]["default"] == "query"
