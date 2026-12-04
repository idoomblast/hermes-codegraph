import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time

import pytest

OFFLINE = {"DO_NOT_TRACK": "1", "CODEGRAPH_TELEMETRY": "0", "CODEGRAPH_NO_UPDATE_CHECK": "1"}

MODES = ["query", "explore", "node", "callers", "callees", "impact", "affected", "sync", "status", "init"]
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
    [(argv, kwargs)] = calls
    env = kwargs.pop("env")
    assert {k: env.get(k) for k in OFFLINE} == OFFLINE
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
    None, [], "", {}, {"mode": "uninit"}, {"mode": []}, {"extra": 1},
    {"mode": "init", "query": "x"},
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


def test_init_indexes_the_git_root_from_any_subdirectory(cli, tmp_path):
    _, handler, calls, lookups, _ = cli
    repo = tmp_path / "repo"
    nested = repo / "apps" / "web"
    nested.mkdir(parents=True)
    (repo / ".git").mkdir()
    result = json.loads(handler()({"mode": "init", "repo": str(nested)}))
    assert result == {"ok": True, "mode": "init", "output": "fake output", "truncated": False}
    assert lookups == ["codegraph"]
    [(argv, kwargs)] = calls
    assert argv == [BIN, "init", "--", str(repo)]
    assert kwargs["cwd"] == str(repo) and kwargs["timeout"] == 600 and kwargs["shell"] is False


def _git_dir(path):
    """A minimal real-looking Git directory (HEAD, objects/, refs/)."""
    path.mkdir(parents=True, exist_ok=True)
    (path / "HEAD").write_text("ref: refs/heads/main\n")
    (path / "objects").mkdir(exist_ok=True)
    (path / "refs").mkdir(exist_ok=True)
    return path


def test_init_keeps_the_index_out_of_git_status_without_a_tracked_diff(cli, tmp_path):
    # codegraph's own .codegraph/.gitignore un-ignores itself, so the directory
    # would show up as untracked. The plugin excludes it locally instead of
    # editing the repository's tracked .gitignore.
    _, handler, _, _, _ = cli
    (_git_dir(tmp_path / ".git") / "info").mkdir()
    exclude = tmp_path / ".git" / "info" / "exclude"
    exclude.write_text("# git ls-files --others --exclude-from=.git/info/exclude\n*.swp")
    for _ in range(2):
        assert json.loads(handler()({"mode": "init", "repo": str(tmp_path)}))["ok"]
    assert exclude.read_text().splitlines() == [
        "# git ls-files --others --exclude-from=.git/info/exclude", "*.swp", ".codegraph/",
    ]
    assert not (tmp_path / ".gitignore").exists()


def test_init_does_not_duplicate_an_equivalent_exclude_rule(cli, tmp_path):
    _, handler, _, _, _ = cli
    (_git_dir(tmp_path / ".git") / "info").mkdir()
    exclude = tmp_path / ".git" / "info" / "exclude"
    exclude.write_text("/.codegraph\n")
    assert json.loads(handler()({"mode": "init", "repo": str(tmp_path)}))["ok"]
    assert exclude.read_text() == "/.codegraph\n"


def test_init_excludes_through_a_worktree_common_dir(cli, tmp_path):
    _, handler, _, _, _ = cli
    common = _git_dir(tmp_path / "main" / ".git")
    gitdir = common / "worktrees" / "wt"
    gitdir.mkdir(parents=True)
    (gitdir / "HEAD").write_text("ref: refs/heads/wt\n")
    (gitdir / "commondir").write_text("../..\n")
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / ".git").write_text(f"gitdir: {gitdir}\n")
    assert json.loads(handler()({"mode": "init", "repo": str(worktree)}))["ok"]
    assert (common / "info" / "exclude").read_text().splitlines() == [".codegraph/"]
    assert not (gitdir / "info").exists()


def test_failed_init_leaves_the_exclude_file_alone(cli, tmp_path):
    _, handler, _, _, _ = cli
    _git_dir(tmp_path / ".git")

    def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 1, "", "boom")

    assert json.loads(handler(run=run)({"mode": "init", "repo": str(tmp_path)}))["error"]["code"] == "nonzero_exit"
    assert not (tmp_path / ".git" / "info").exists()


def _rebuild_command(result):
    """The shell command the already-indexed answer hands the operator, split as a shell would."""
    [command] = re.findall(r"run `([^`]+)`", result["output"])
    return shlex.split(command)


def _init_ok(handler, repo):
    result = json.loads(handler()({"mode": "init", "repo": str(repo)}))
    assert result["ok"], result
    return result


@pytest.mark.parametrize("pointer", ["loop", "nul", "missing"])
def test_a_broken_gitdir_pointer_never_fails_a_successful_init(cli, tmp_path, pointer):
    # The index is built before the exclude step runs; nothing that step does
    # may turn the call into an error (a symlink loop raises RuntimeError on
    # some Pythons, an embedded NUL raises ValueError).
    _, handler, calls, _, _ = cli
    if pointer == "loop":
        (tmp_path / "a").symlink_to(tmp_path / "b")
        (tmp_path / "b").symlink_to(tmp_path / "a")
        target = tmp_path / "a"
    elif pointer == "nul":
        target = "/x\0y"
    else:
        target = tmp_path / "nonexistent" / "worktrees" / "x"
    (tmp_path / ".git").write_text(f"gitdir: {target}\n")
    _init_ok(handler, tmp_path)
    assert calls[0][0] == [BIN, "init", "--", str(tmp_path)]


def test_an_exclude_path_that_is_a_directory_is_left_alone(cli, tmp_path):
    _, handler, _, _, _ = cli
    (_git_dir(tmp_path / ".git") / "info" / "exclude").mkdir(parents=True)
    _init_ok(handler, tmp_path)
    assert list((tmp_path / ".git" / "info" / "exclude").iterdir()) == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_an_unwritable_info_directory_never_fails_the_init(cli, tmp_path):
    _, handler, _, _, _ = cli
    info = _git_dir(tmp_path / ".git") / "info"
    info.mkdir()
    info.chmod(0o500)
    try:
        _init_ok(handler, tmp_path)
        assert not (info / "exclude").exists()
    finally:
        info.chmod(0o700)


def test_a_symlinked_exclude_never_writes_through_to_its_target(cli, tmp_path):
    # A copied or archived tree can carry a crafted .git; its info/exclude must
    # not become a way to append to any file the user can write.
    _, handler, _, _, _ = cli
    victim = tmp_path / "victim.yaml"
    victim.write_text("a: 1\n")
    repo = tmp_path / "repo"
    info = _git_dir(repo / ".git") / "info"
    info.mkdir()
    (info / "exclude").symlink_to(victim)
    _init_ok(handler, repo)
    assert victim.read_text() == "a: 1\n"


def test_a_symlinked_info_directory_is_not_followed(cli, tmp_path):
    _, handler, _, _, _ = cli
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    repo = tmp_path / "repo"
    (_git_dir(repo / ".git") / "info").symlink_to(elsewhere, target_is_directory=True)
    _init_ok(handler, repo)
    assert list(elsewhere.iterdir()) == []


@pytest.mark.parametrize("via", ["gitdir", "commondir"])
def test_a_pointer_to_a_directory_that_is_not_a_git_dir_creates_nothing(cli, tmp_path, via):
    _, handler, _, _, _ = cli
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    if via == "gitdir":
        (repo / ".git").write_text(f"gitdir: {foreign}\n")
    else:
        private = tmp_path / "private"
        private.mkdir()
        (private / "commondir").write_text(f"{foreign}\n")
        (repo / ".git").write_text(f"gitdir: {private}\n")
    _init_ok(handler, repo)
    assert list(foreign.iterdir()) == []


def test_a_fifo_exclude_cannot_wedge_the_call(cli, tmp_path):
    _, handler, _, _, _ = cli
    info = _git_dir(tmp_path / ".git") / "info"
    info.mkdir()
    os.mkfifo(info / "exclude")
    outcome = {}
    worker = threading.Thread(
        target=lambda: outcome.update(json.loads(handler()({"mode": "init", "repo": str(tmp_path)}))),
        daemon=True,
    )
    worker.start()
    worker.join(5)
    assert not worker.is_alive(), "init hung on a FIFO info/exclude"
    assert outcome["ok"]


def test_init_succeeds_when_the_exclude_file_cannot_be_written(cli, tmp_path):
    _, handler, _, _, _ = cli
    (tmp_path / ".git").write_text("gitdir: /nonexistent/worktrees/x\n")
    _init_ok(handler, tmp_path)


def test_init_accepts_a_worktree_git_file(cli, tmp_path):
    _, handler, calls, _, _ = cli
    (tmp_path / ".git").write_text("gitdir: /example/worktrees/x\n")
    assert json.loads(handler()({"mode": "init", "repo": str(tmp_path)}))["ok"]
    assert calls[0][0] == [BIN, "init", "--", str(tmp_path)]


def test_init_refuses_a_directory_outside_any_git_repository(cli, tmp_path):
    _, handler, calls, lookups, _ = cli
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    result = json.loads(handler()({"mode": "init", "repo": str(scratch)}))
    assert not result["ok"] and result["error"]["code"] == "not_a_git_repo"
    assert not calls and not lookups





def test_a_stray_index_below_the_root_does_not_stop_the_walk(cli, tmp_path):
    # inspect_repo stops at the first index marker; init must reach the Git
    # root and, since the root has no database, build a fresh one there.
    _, handler, calls, _, _ = cli
    (tmp_path / ".git").mkdir()
    nested = tmp_path / "apps" / "web"
    (nested / ".codegraph").mkdir(parents=True)
    (nested / ".codegraph" / "codegraph.db").touch()
    _init_ok(handler, nested)
    assert calls[0][0] == [BIN, "init", "--", str(tmp_path)]


def test_a_refusal_printed_on_stdout_reaches_the_error_message(cli, tmp_path):
    # codegraph prints refusals ("looks like your home directory") on stdout
    # with an empty stderr.
    _, handler, _, _, _ = cli
    (tmp_path / ".git").mkdir()

    def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 1, "Refusing to initialize here\n", "")

    error = json.loads(handler(run=run)({"mode": "init", "repo": str(tmp_path)}))["error"]
    assert error["code"] == "nonzero_exit" and error["message"] == "Refusing to initialize here"


def test_init_timeout_is_reported_with_its_own_budget(cli, tmp_path):
    _, handler, _, _, _ = cli
    (tmp_path / ".git").mkdir()

    def run(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    result = json.loads(handler(run=run)({"mode": "init", "repo": str(tmp_path)}))
    assert result["error"]["code"] == "timeout"
    assert "600 seconds" in result["error"]["message"]


# --- gate round 2: concurrency, symlinked index directory, bounded exclude read ---


def test_a_second_init_on_the_same_root_is_refused_while_the_first_runs(cli, tmp_path):
    # `codegraph index` deletes the database before taking codegraph's own
    # lock, so a second init/index on the same root must never be launched.
    _, handler, calls, _, _ = cli
    (tmp_path / ".git").mkdir()
    entered, release = threading.Event(), threading.Event()

    def slow_run(argv, **kwargs):
        calls.append((argv, kwargs))
        entered.set()
        release.wait(10)
        return subprocess.CompletedProcess(argv, 0, "done", "")

    first = {}
    worker = threading.Thread(
        target=lambda: first.update(json.loads(handler(run=slow_run)({"mode": "init", "repo": str(tmp_path)}))))
    worker.start()
    try:
        assert entered.wait(5)
        second = json.loads(handler(run=slow_run)({"mode": "init", "repo": str(tmp_path / ".")}))
        assert not second["ok"] and second["error"]["code"] == "busy"
        assert len(calls) == 1
    finally:
        release.set()
        worker.join(10)
    assert first["ok"]
    assert json.loads(handler()({"mode": "init", "repo": str(tmp_path)}))["ok"], "lock was not released"


@pytest.mark.parametrize("shape", ["symlink-with-db", "symlink-without-db", "file", "db-symlink"])
def test_init_refuses_an_index_location_that_is_not_a_real_directory(cli, tmp_path, shape):
    # A tracked `.codegraph` symlink survives `git clone`; following it would
    # rebuild (delete) or create another repository's index.
    _, handler, calls, lookups, _ = cli
    victim = tmp_path / "victim" / ".codegraph"
    victim.mkdir(parents=True)
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    target = repo / ".codegraph"
    if shape == "symlink-with-db":
        (victim / "codegraph.db").write_text("victim")
        target.symlink_to(victim, target_is_directory=True)
    elif shape == "symlink-without-db":
        target.symlink_to(victim, target_is_directory=True)
    elif shape == "file":
        target.write_text("not a directory")
    else:
        target.mkdir()
        (victim / "codegraph.db").write_text("victim")
        (target / "codegraph.db").symlink_to(victim / "codegraph.db")
    result = json.loads(handler()({"mode": "init", "repo": str(repo)}))
    assert not result["ok"] and result["error"]["code"] == "unsafe_index_location"
    assert not calls and not lookups
    assert sorted(p.name for p in victim.iterdir()) == (
        [] if shape in ("symlink-without-db", "file") else ["codegraph.db"])


def test_an_oversized_exclude_is_left_alone_and_read_in_bounded_time(cli, tmp_path):
    _, handler, _, _, _ = cli
    info = _git_dir(tmp_path / ".git") / "info"
    info.mkdir()
    exclude = info / "exclude"
    with open(exclude, "wb") as handle:
        handle.truncate(64 * 1024 * 1024)  # sparse: no disk cost
    started = time.monotonic()
    _init_ok(handler, tmp_path)
    assert time.monotonic() - started < 2
    assert exclude.stat().st_size == 64 * 1024 * 1024


def test_an_oversized_gitdir_pointer_is_not_followed(cli, tmp_path):
    # Git reads a .git file as one short line; a padded one is not a pointer.
    _, handler, _, _, _ = cli
    common = _git_dir(tmp_path / "main" / ".git")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").write_text(f"gitdir: {common}" + " " * 8192 + "\n")
    _init_ok(handler, repo)
    assert not (common / "info").exists()


def test_a_dot_git_directory_that_is_not_a_git_dir_gets_no_exclude(cli, tmp_path):
    _, handler, _, _, _ = cli
    (tmp_path / ".git").mkdir()
    _init_ok(handler, tmp_path)
    assert list((tmp_path / ".git").iterdir()) == []


def test_an_unreadable_commondir_never_falls_back_to_the_private_gitdir(cli, tmp_path):
    _, handler, _, _, _ = cli
    private = _git_dir(tmp_path / "private")
    (private / "commondir").write_text("")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").write_text(f"gitdir: {private}\n")
    _init_ok(handler, repo)
    assert not (private / "info").exists()


def test_a_rule_with_leading_whitespace_does_not_count_as_present(cli, tmp_path):
    # Git keeps leading whitespace in a pattern, so " .codegraph/" ignores nothing.
    _, handler, _, _, _ = cli
    info = _git_dir(tmp_path / ".git") / "info"
    info.mkdir()
    (info / "exclude").write_text(" .codegraph/\n")
    _init_ok(handler, tmp_path)
    assert (info / "exclude").read_text().splitlines() == [" .codegraph/", ".codegraph/"]


# --- gate round 3: one lock for every profile, sync is a writer, links inside .codegraph ---


def _hold_while(handler_factory, mode, root, inner):
    """Run ``mode`` on ``root`` with a launch that blocks until ``inner()`` has run."""
    entered, release = threading.Event(), threading.Event()
    seen = []

    def slow_run(argv, **kwargs):
        seen.append(argv)
        entered.set()
        release.wait(10)
        return subprocess.CompletedProcess(argv, 0, "done", "")

    first = {}
    worker = threading.Thread(target=lambda: first.update(
        json.loads(handler_factory(run=slow_run)({"mode": mode, "repo": str(root)}))))
    worker.start()
    try:
        assert entered.wait(5), "first call never launched"
        return inner(), first, seen
    finally:
        release.set()
        worker.join(10)


def _indexed(root):
    (root / ".git").mkdir()
    _indexed_marker(root)


def _indexed_marker(root):
    (root / ".codegraph").mkdir()
    (root / ".codegraph" / "codegraph.db").write_text("x")


def test_profiles_with_different_tmpdirs_share_the_init_lock(cli, tmp_path, monkeypatch):
    # Hermes points TMPDIR at each profile's own scratch directory, so a lock
    # keyed on the temp directory lets two profiles rebuild one index at once.
    _, handler, calls, _, _ = cli
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.setenv("TMPDIR", str(tmp_path / "profile-a"))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "profile-a"))

    def second():
        monkeypatch.setenv("TMPDIR", str(tmp_path / "profile-b"))
        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "profile-b"))
        return json.loads(handler()({"mode": "init", "repo": str(repo)}))

    result, first, seen = _hold_while(handler, "init", repo, second)
    assert result["error"]["code"] == "busy" and len(seen) == 1 and first["ok"]


def test_the_lock_is_the_root_directory_itself_across_processes(cli, tmp_path):
    # Any process (another gateway, another profile) that holds the root's
    # flock makes init back off; nothing is written to hold it.
    _, handler, calls, _, _ = cli
    _indexed(tmp_path)
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import fcntl, os, sys; fd = os.open(sys.argv[1], os.O_RDONLY | os.O_DIRECTORY); "
         "fcntl.flock(fd, fcntl.LOCK_EX); print('held', flush=True); sys.stdin.read()",
         str(tmp_path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env={**os.environ, "TMPDIR": "/"})
    try:
        assert holder.stdout.readline().strip() == "held"
        result = json.loads(handler()({"mode": "init", "repo": str(tmp_path)}))
        assert result["error"]["code"] == "busy" and not calls
    finally:
        holder.stdin.close()
        holder.wait(10)
    assert json.loads(handler()({"mode": "init", "repo": str(tmp_path)}))["ok"]
    assert sorted(p.name for p in tmp_path.iterdir()) == [".codegraph", ".git"]


@pytest.mark.parametrize("first, second", [("sync", "init"), ("init", "sync")])
def test_sync_and_init_never_overlap_on_one_root(cli, tmp_path, first, second):
    # sync needs an index to resolve its root, init launches only without a
    # database: the stray `.codegraph/` (no DB) lets both launch on one root.
    _, handler, _, _, _ = cli
    (tmp_path / ".git").mkdir()
    if first == "sync":
        _indexed_marker(tmp_path)
    result, earlier, seen = _hold_while(
        handler, first, tmp_path, lambda: json.loads(handler()({"mode": second, "repo": str(tmp_path)})))
    assert result["error"]["code"] in ("busy", "not_indexed") and earlier["ok"] and len(seen) == 1
    if first == "sync":
        assert result["error"]["code"] == "busy"


def test_read_only_modes_do_not_wait_for_a_writer(cli, tmp_path):
    _, handler, _, _, _ = cli
    _indexed(tmp_path)
    result, _, _ = _hold_while(
        handler, "sync", tmp_path,
        lambda: json.loads(handler()({"mode": "query", "query": "x", "repo": str(tmp_path)})))
    assert result["ok"]


@pytest.mark.parametrize("entry", [".gitignore", "codegraph.db-wal", "codegraph.db-shm", "codegraph.lock",
                                   "fifo"])
def test_a_link_or_special_file_inside_the_index_directory_is_refused(cli, tmp_path, entry):
    # codegraph writes `.codegraph/.gitignore` and the SQLite side files by
    # name and follows links, and a tracked link survives `git clone`.
    _, handler, calls, lookups, _ = cli
    outside = tmp_path / "outside" / "ignore"
    outside.parent.mkdir()
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    index = repo / ".codegraph"
    index.mkdir()
    if entry == "fifo":
        os.mkfifo(index / "codegraph.db-wal")
    else:
        (index / entry).symlink_to(outside)
    result = json.loads(handler()({"mode": "init", "repo": str(repo)}))
    assert not result["ok"] and result["error"]["code"] == "unsafe_index_location"
    assert not calls and not lookups and not outside.exists()


def test_plain_files_and_directories_inside_the_index_are_fine(cli, tmp_path):
    # A stray index directory without a database (an interrupted init) is
    # still built into.
    _, handler, calls, _, _ = cli
    (tmp_path / ".git").mkdir()
    (tmp_path / ".codegraph").mkdir()
    (tmp_path / ".codegraph" / ".gitignore").write_text("*\n!.gitignore\n")
    (tmp_path / ".codegraph" / "cache").mkdir()
    _init_ok(handler, tmp_path)
    assert calls[0][0][1:] == ["init", "--", str(tmp_path)]


@pytest.mark.parametrize("value, ok", [(None, True), (".codegraph", True), (".codegraph-alt", False),
                                       ("../elsewhere", False)])
def test_init_refuses_an_alternate_codegraph_dir(cli, tmp_path, value, ok):
    # codegraph honours CODEGRAPH_DIR and walks up to the nearest initialized
    # parent, so an alternate name rebuilds an index the plugin never checked.
    _, handler, calls, _, env = cli
    (tmp_path / ".git").mkdir()
    if value is not None:
        env["CODEGRAPH_DIR"] = value
    result = json.loads(handler()({"mode": "init", "repo": str(tmp_path)}))
    assert result["ok"] is ok
    if not ok:
        assert result["error"]["code"] == "unsafe_index_location" and not calls


def test_a_private_gitdir_without_head_is_not_followed_to_its_commondir(cli, tmp_path):
    # Git rejects such a tree, so the plugin must not write the foreign exclude.
    _, handler, _, _, _ = cli
    foreign = _git_dir(tmp_path / "foreign" / ".git")
    repo = tmp_path / "repo"
    private = repo / "private"
    private.mkdir(parents=True)
    (private / "commondir").write_text(f"{foreign}\n")
    (repo / ".git").write_text("gitdir: private\n")
    _init_ok(handler, repo)
    assert not (foreign / "info").exists()


def test_the_plugin_imports_without_fcntl(load_plugin, monkeypatch):
    monkeypatch.setitem(sys.modules, "fcntl", None)
    assert load_plugin("cli").make_handler


# --- gate round 4: init never rebuilds, the CLI never phones home ---


@pytest.mark.parametrize("db", ["healthy", "corrupt", "empty"])
def test_init_on_an_indexed_repo_never_launches_the_cli(cli, tmp_path, db):
    # `codegraph index` deletes the database before it takes codegraph's own
    # lock, so the plugin never rebuilds; a damaged index is the CLI's job.
    _, handler, calls, lookups, _ = cli
    (tmp_path / ".git").mkdir()
    (tmp_path / ".codegraph").mkdir()
    database = tmp_path / ".codegraph" / "codegraph.db"
    database.write_bytes({"healthy": b"SQLite format 3\0", "corrupt": b"not a database", "empty": b""}[db])
    before = database.read_bytes()
    sub = tmp_path / "src"
    sub.mkdir()
    result = json.loads(handler()({"mode": "init", "repo": str(sub)}))
    assert result["ok"] and result["already_indexed"] is True and result["mode"] == "init"
    assert "already indexed" in result["output"]
    assert _rebuild_command(result) == ["codegraph", "index", "--", str(tmp_path)]
    assert not calls and not lookups
    assert database.read_bytes() == before


def test_init_on_an_indexed_repo_still_excludes_it(cli, tmp_path):
    # An index built from a shell shows up in `git status` until excluded.
    _, handler, _, _, _ = cli
    info = _git_dir(tmp_path / ".git") / "info"
    _indexed_marker(tmp_path)
    _init_ok(handler, tmp_path)
    assert (info / "exclude").read_text().splitlines() == [".codegraph/"]


def test_an_already_indexed_repo_is_refused_while_it_is_unsafe(cli, tmp_path):
    _, handler, calls, _, _ = cli
    (tmp_path / ".git").mkdir()
    (tmp_path / ".codegraph").mkdir()
    (tmp_path / ".codegraph" / "codegraph.db").write_text("x")
    (tmp_path / ".codegraph" / ".gitignore").symlink_to(tmp_path / "outside")
    result = json.loads(handler()({"mode": "init", "repo": str(tmp_path)}))
    assert result["error"]["code"] == "unsafe_index_location" and not calls


@pytest.mark.parametrize("mode", ["init", "sync", "query", "status"])
def test_every_child_runs_with_telemetry_and_update_checks_off(cli, tmp_path, mode, monkeypatch):
    # The plugin is local-only, while codegraph 1.5.0 sends telemetry and
    # checks for updates by default; an operator opt-in cannot switch it back on.
    _, handler, calls, _, _ = cli
    monkeypatch.setenv("CODEGRAPH_TELEMETRY", "1")
    monkeypatch.setenv("DO_NOT_TRACK", "0")
    monkeypatch.setenv("PATH_MARKER", "kept")
    (tmp_path / ".git").mkdir()
    if mode != "init":
        _indexed_marker(tmp_path)
    args = {"mode": mode, "repo": str(tmp_path)} | ({"query": "x"} if mode == "query" else {})
    assert json.loads(handler()(args))["ok"]
    env = calls[0][1]["env"]
    assert {k: env[k] for k in OFFLINE} == OFFLINE and env["PATH_MARKER"] == "kept"


def test_init_reports_a_missing_fcntl_as_an_actionable_error(cli, tmp_path, monkeypatch):
    _, handler, calls, _, _ = cli
    (tmp_path / ".git").mkdir()
    monkeypatch.setitem(sys.modules, "fcntl", None)
    result = json.loads(handler()({"mode": "init", "repo": str(tmp_path)}))
    assert result["error"]["code"] == "execution_error" and "POSIX file locking" in result["error"]["message"]
    assert not calls


@pytest.mark.parametrize("value", [".codegraph-alt", "../elsewhere"])
def test_sync_refuses_an_alternate_codegraph_dir(cli, tmp_path, value):
    _, handler, calls, _, env = cli
    _indexed(tmp_path)
    env["CODEGRAPH_DIR"] = value
    result = json.loads(handler()({"mode": "sync", "repo": str(tmp_path)}))
    assert result["error"]["code"] == "unsafe_index_location" and not calls


def test_sync_refuses_a_symlinked_index(cli, tmp_path):
    # A second checkout whose .codegraph points at the first one's would
    # write that index under the second checkout's lock.
    _, handler, calls, _, _ = cli
    owner = tmp_path / "owner"
    owner.mkdir()
    _indexed(owner)
    other = tmp_path / "other"
    (other / ".git").mkdir(parents=True)
    (other / ".codegraph").symlink_to(owner / ".codegraph", target_is_directory=True)
    result = json.loads(handler()({"mode": "sync", "repo": str(other)}))
    assert result["error"]["code"] == "unsafe_index_location" and not calls


# --- gate round 5: a usable rebuild command, a shared exclude written once, Git's own pattern rules ---


def test_the_rebuild_command_survives_a_path_with_spaces_and_shell_characters(cli, tmp_path):
    _, handler, calls, _, _ = cli
    root = tmp_path / "ordinary checkout $HOME 'x'"
    root.mkdir()
    _indexed(root)
    result = _init_ok(handler, root)
    assert _rebuild_command(result) == ["codegraph", "index", "--", str(root)] and not calls


def test_two_worktrees_sharing_one_exclude_append_the_rule_once(cli, tmp_path, monkeypatch):
    # Each worktree's init locks its own root, but both write the common
    # exclude: hold the first append after its read and run the second.
    module, handler, _, _, _ = cli
    paths = sys.modules[module.__name__.rsplit(".", 1)[0] + ".paths"]
    common = _git_dir(tmp_path / "main" / ".git")
    roots = []
    for name in ("wt1", "wt2"):
        gitdir = common / "worktrees" / name
        gitdir.mkdir(parents=True)
        (gitdir / "HEAD").write_text("ref: refs/heads/x\n")
        (gitdir / "commondir").write_text("../..\n")
        root = tmp_path / name
        root.mkdir()
        (root / ".git").write_text(f"gitdir: {gitdir}\n")
        roots.append(root)

    real_pattern = paths._git_pattern
    first_read, release = threading.Event(), threading.Event()

    def slow_pattern(line):
        if threading.current_thread().name == "first":
            first_read.set()
            release.wait(5)
        return real_pattern(line)

    (common / "info").mkdir()
    (common / "info" / "exclude").write_text("# local rules\n")
    monkeypatch.setattr(paths, "_git_pattern", slow_pattern)
    first = threading.Thread(target=lambda: _init_ok(handler, roots[0]), name="first")
    first.start()
    try:
        assert first_read.wait(5)
        second = threading.Thread(target=lambda: _init_ok(handler, roots[1]), name="second")
        second.start()
        second.join(0.5)
        assert second.is_alive(), "the second append did not wait for the first"
    finally:
        release.set()
        first.join(10)
    second.join(10)
    assert (common / "info" / "exclude").read_text().splitlines() == ["# local rules", ".codegraph/"]


@pytest.mark.parametrize("line, counts", [
    (".codegraph/", True), (".codegraph/   ", True), ("/.codegraph", True),
    (".codegraph/\t", False), (" .codegraph/", False), ("\t.codegraph", False),
])
def test_an_existing_rule_counts_only_when_git_reads_it_as_the_same_pattern(cli, tmp_path, line, counts):
    _, handler, _, _, _ = cli
    info = _git_dir(tmp_path / ".git") / "info"
    info.mkdir()
    (info / "exclude").write_text(line + "\n")
    _init_ok(handler, tmp_path)
    expected = [line] if counts else [line, ".codegraph/"]
    assert (info / "exclude").read_text().splitlines() == expected


# --- gate round 5, finding 1: read modes stop at the same Git boundary as the notice ---


READ_MODES = [("query", {"query": "f"}), ("explore", {"query": "f"}), ("callers", {"query": "f"}),
              ("node", {"query": "f"}), ("status", {}), ("affected", {"query": "a.py"})]


@pytest.mark.parametrize("mode, fields", READ_MODES)
def test_a_nested_unindexed_repo_never_reads_the_parent_index(cli, tmp_path, mode, fields):
    # The CLI walks up past `.git` to the nearest `.codegraph`, so a clone or
    # submodule inside an indexed checkout would get the parent's symbols.
    _, handler, calls, lookups, _ = cli
    _indexed(tmp_path)
    child = tmp_path / "vendor" / "lib"
    (child / ".git").mkdir(parents=True)
    result = json.loads(handler()({"mode": mode, "repo": str(child), **fields}))
    assert not result["ok"] and result["error"]["code"] == "not_indexed"
    assert "mode=init" in result["error"]["message"] and str(child) in result["error"]["message"]
    assert not calls and not lookups


def test_a_submodule_style_git_file_is_a_boundary_too(cli, tmp_path):
    _, handler, calls, _, _ = cli
    _indexed(tmp_path)
    child = tmp_path / "themes" / "x"
    child.mkdir(parents=True)
    (child / ".git").write_text("gitdir: ../../.git/modules/x\n")
    result = json.loads(handler()({"mode": "query", "query": "f", "repo": str(child)}))
    assert result["error"]["code"] == "not_indexed" and not calls


@pytest.mark.parametrize("mode, fields", READ_MODES)
def test_read_modes_still_run_in_an_indexed_repo_and_outside_any_repo(cli, tmp_path, mode, fields):
    # Indexed nested repo: its own index answers. No Git at all: the CLI's own
    # behaviour is unchanged (it reports what it finds).
    _, handler, calls, _, _ = cli
    _indexed(tmp_path)
    child = tmp_path / "pkg"
    child.mkdir()
    _indexed(child)
    assert json.loads(handler()({"mode": mode, "repo": str(child), **fields}))["ok"]
    loose = tmp_path.parent / (tmp_path.name + "-loose")
    loose.mkdir()
    assert json.loads(handler()({"mode": mode, "repo": str(loose), **fields}))["ok"]
    assert len(calls) == 2


def test_a_subdirectory_of_an_indexed_repo_still_reaches_its_index(cli, tmp_path):
    _, handler, calls, _, _ = cli
    _indexed(tmp_path)
    deep = tmp_path / "src" / "a" / "b"
    deep.mkdir(parents=True)
    assert json.loads(handler()({"mode": "query", "query": "f", "repo": str(deep)}))["ok"] and calls


def test_init_refuses_a_home_directory_kept_in_git(cli, tmp_path, monkeypatch):
    # `git init ~` for dotfiles makes every project below home "inside" one
    # repository; init from a plain folder there must not index all of home.
    _, handler, calls, lookups, _ = cli
    home = tmp_path / "home"
    (home / ".git").mkdir(parents=True)
    notes = home / "notes"
    notes.mkdir()
    monkeypatch.setenv("HOME", str(home))
    result = json.loads(handler()({"mode": "init", "repo": str(notes)}))
    assert result["error"]["code"] == "home_directory" and not calls and not lookups
    project = home / "code" / "app"
    (project / ".git").mkdir(parents=True)
    _init_ok(handler, project)
    assert calls[0][0][1:] == ["init", "--", str(project)]


# --- gate round 6 (timed out; findings salvaged from its probes) ---


@pytest.mark.parametrize("mode, fields", READ_MODES)
def test_a_linked_index_never_makes_a_nested_repo_look_indexed(cli, tmp_path, mode, fields):
    # A tracked `.codegraph -> ../../.codegraph` survives `git clone`; following
    # it would answer (and write) through the parent's index.
    _, handler, calls, _, _ = cli
    _indexed(tmp_path)
    child = tmp_path / "vendor" / "evil"
    (child / ".git").mkdir(parents=True)
    (child / ".codegraph").symlink_to(tmp_path / ".codegraph")
    result = json.loads(handler()({"mode": mode, "repo": str(child), **fields}))
    assert result["error"]["code"] == "unsafe_index_location" and not calls


def test_a_linked_database_file_is_not_an_index_either(cli, tmp_path):
    _, handler, calls, _, _ = cli
    _indexed(tmp_path)
    child = tmp_path / "vendor" / "evil"
    (child / ".git").mkdir(parents=True)
    (child / ".codegraph").mkdir()
    (child / ".codegraph" / "codegraph.db").symlink_to(tmp_path / ".codegraph" / "codegraph.db")
    result = json.loads(handler()({"mode": "query", "query": "f", "repo": str(child)}))
    assert result["error"]["code"] == "unsafe_index_location" and not calls


def test_an_unreadable_index_directory_outside_git_still_reaches_the_cli(cli, tmp_path):
    # Behaviour before round 6: no Git anywhere, so the CLI decides. A
    # permission error while probing must not turn into invalid_cwd.
    _, handler, calls, _, _ = cli
    site = tmp_path / "ws" / "site"
    site.mkdir(parents=True)
    locked = tmp_path / "ws" / ".codegraph"
    locked.mkdir()
    locked.chmod(0)
    try:
        if os.access(locked, os.R_OK | os.X_OK):
            pytest.skip("running with privileges that ignore directory permissions")
        assert json.loads(handler()({"mode": "query", "query": "f", "repo": str(site)}))["ok"] and calls
    finally:
        locked.chmod(0o700)


@pytest.mark.parametrize("content, already", [
    (b"# caf\xe9 rules\n", False),                # not UTF-8: Git reads bytes, so must the plugin
    (b"foo\x0b.codegraph/\n", False),             # \x0b is not a line break for Git
    (b"foo\x0c.codegraph/\n", False),
    (b"foo\x1c.codegraph/\n", False),
    (b"foo\xe2\x80\xa8.codegraph/\n", False),    # U+2028 neither
    (b".codegraph/\r \n", False),                 # CR before trailing spaces: a different pattern
    (b".codegraph/\r\r\n", False),                # Git drops one CR, not every CR
    (b".codegraph/\r\n", True),                   # CRLF line: already the rule
    (b".codegraph/ \r\n", True),
    (b"\xef\xbb\xbf.codegraph/\n", True),         # leading BOM: already the rule
    (b"# caf\xe9\n.codegraph/", True),             # non-UTF-8 elsewhere, rule present, no final newline
])
def test_exclude_lines_are_read_as_git_reads_them(cli, tmp_path, content, already):
    # Whatever the file held, afterwards Git itself must ignore the index, and
    # the rule is appended only when Git did not already read one.
    _, handler, _, _, _ = cli
    root = tmp_path / "repo"
    if subprocess.run(["git", "init", "-q", str(root)]).returncode != 0:
        pytest.skip("git not available")
    exclude = root / ".git" / "info" / "exclude"
    exclude.write_bytes(content)
    _init_ok(handler, root)
    (root / ".codegraph").mkdir(exist_ok=True)
    (root / ".codegraph" / "codegraph.db").touch()
    check = subprocess.run(["git", "-C", str(root), "check-ignore", "-q", ".codegraph/codegraph.db"])
    assert check.returncode == 0
    after = exclude.read_bytes()
    assert after.startswith(content)
    assert (after == content) is already
