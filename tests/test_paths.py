import pytest


def test_tool_cwd_precedence_is_repo_terminal_path_process(load_plugin, tmp_path):
    resolve = load_plugin("paths").resolve_tool_cwd
    terminal, repo, source_dir, process = [tmp_path / name for name in "trsp"]
    for directory in (terminal, repo, source_dir, process):
        directory.mkdir()
    source = source_dir / "file.py"
    source.touch()

    def getcwd():
        return str(process)

    # An explicit repo wins even when TERMINAL_CWD points elsewhere.
    assert resolve(str(terminal), str(repo), str(source), getcwd) == repo
    assert resolve(None, str(repo), str(source), getcwd) == repo
    assert resolve(str(terminal), None, str(source), getcwd) == terminal
    assert resolve(None, None, "../s/file.py", getcwd) == source_dir
    assert resolve(None, None, None, getcwd) == process
    assert resolve(str(tmp_path / "absent"), str(repo), str(source), getcwd) == repo
    with pytest.raises(OSError):
        resolve(str(tmp_path / "absent"), None, str(source), getcwd)
    with pytest.raises(OSError):
        resolve(None, None, str(tmp_path / "absent"), getcwd)


def test_path_operand_does_not_become_repo_when_base_is_set(load_plugin, tmp_path):
    resolve = load_plugin("paths").resolve_tool_cwd
    terminal = tmp_path / "terminal"
    terminal.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    source = tmp_path / "file.py"
    source.touch()
    assert resolve(str(terminal), str(repo), str(source), lambda: tmp_path) == repo
    assert resolve(None, str(repo), str(source), lambda: tmp_path) == repo
    assert resolve(str(terminal), None, "missing.py", lambda: tmp_path) == terminal


def test_session_cwd_outranks_ambient_terminal_cwd(load_plugin, tmp_path):
    """A gateway's process-global TERMINAL_CWD must not hijack another session's tree."""
    resolve = load_plugin("paths").resolve_tool_cwd
    launch, session, repo = tmp_path / "launch", tmp_path / "session", tmp_path / "repo"
    for directory in (launch, session, repo):
        directory.mkdir()

    # The session's declared cwd beats the process-global env var.
    assert resolve(str(launch), None, None, lambda: session, str(session)) == session
    # ...but an explicit repo still wins over both.
    assert resolve(str(launch), str(repo), None, lambda: session, str(session)) == repo
    # A missing session cwd falls back to TERMINAL_CWD instead of poisoning the call.
    with pytest.raises(OSError):
        resolve(str(launch), None, None, lambda: session, str(tmp_path / "absent"))
    assert resolve(str(launch), None, None, lambda: session, None) == launch


def test_declared_session_cwd_is_none_when_the_host_has_no_runtime_cwd(load_plugin):
    declared = load_plugin("paths").declared_session_cwd
    # No host module (or no pinned cwd) means "unknown", never the process env.
    assert declared() is None or isinstance(declared(), str)


def test_index_marker_requires_db_file_not_directory(load_plugin, tmp_path):
    has_index = load_plugin("paths").has_index
    marker = tmp_path / ".codegraph" / "codegraph.db"
    marker.parent.mkdir()
    assert not has_index(tmp_path)
    marker.mkdir()
    assert not has_index(tmp_path)
    marker.rmdir()
    marker.touch()
    assert has_index(tmp_path)


@pytest.mark.parametrize("worktree", [False, True])
def test_nearest_repo_does_not_cross_unindexed_nested_git_root(
    load_plugin, tmp_path, worktree,
):
    find = load_plugin("paths").find_indexed_repo
    marker = tmp_path / ".codegraph" / "codegraph.db"
    marker.parent.mkdir()
    marker.touch()
    inner = tmp_path / "inner"
    src = inner / "src"
    src.mkdir(parents=True)
    git = inner / ".git"
    if worktree:
        git.write_text("gitdir: unused\n")
    else:
        git.mkdir()
    file = src / "file.py"
    file.touch()
    assert find(src) is None
    assert find(file) is None
    marker = inner / ".codegraph" / "codegraph.db"
    marker.parent.mkdir()
    marker.touch()
    assert find(file) == inner.resolve()


def test_inspect_repo_distinguishes_scratch_unindexed_and_indexed(load_plugin, tmp_path):
    paths = load_plugin("paths")
    inspect_repo = paths.inspect_repo
    find = paths.find_indexed_repo
    RepoStatus = paths.RepoStatus

    root = tmp_path / "workspace"
    src = root / "src"
    src.mkdir(parents=True)
    source = src / "file.py"
    source.touch()
    targets = (src, source)

    # Scratch with no markers -> None
    for target in targets:
        assert inspect_repo(target) is None
        assert find(target) is None

    # .codegraph alone without Git -> None
    codegraph_dir = root / ".codegraph"
    codegraph_dir.mkdir()
    for target in targets:
        assert inspect_repo(target) is None
        assert find(target) is None

    # DB-named directory without Git -> None
    db_path = codegraph_dir / "codegraph.db"
    db_path.mkdir()
    for target in targets:
        assert inspect_repo(target) is None
        assert find(target) is None

    # .git dir with DB-named directory -> unindexed
    (root / ".git").mkdir()
    for target in targets:
        assert inspect_repo(target) == RepoStatus(root.resolve(), False)
        assert find(target) is None

    # .git dir with .codegraph alone -> unindexed
    db_path.rmdir()
    for target in targets:
        assert inspect_repo(target) == RepoStatus(root.resolve(), False)
        assert find(target) is None

    # Replacing with DB file -> indexed
    db_path.touch()
    for target in targets:
        assert inspect_repo(target) == RepoStatus(root.resolve(), True)
        assert find(target) == root.resolve()


@pytest.mark.parametrize("worktree", [False, True])
def test_inspect_repo_uses_nearest_git_boundary_and_canonical_alias(
    load_plugin, tmp_path, worktree,
):
    paths = load_plugin("paths")
    inspect_repo = paths.inspect_repo
    RepoStatus = paths.RepoStatus

    parent = tmp_path / "parent"
    parent_db = parent / ".codegraph" / "codegraph.db"
    parent_db.parent.mkdir(parents=True)
    parent_db.touch()

    inner = parent / "inner"
    src = inner / "src"
    src.mkdir(parents=True)
    file = src / "file.py"
    file.touch()
    git = inner / ".git"
    if worktree:
        git.write_text("gitdir: unused\n")
    else:
        git.mkdir()

    alias = tmp_path / "alias"
    alias.symlink_to(inner, target_is_directory=True)

    for target in (src, file, alias / "src", alias / "src" / "file.py"):
        assert inspect_repo(target) == RepoStatus(inner.resolve(), False)

    inner_db = inner / ".codegraph" / "codegraph.db"
    inner_db.parent.mkdir()
    inner_db.touch()

    for target in (src, file, alias / "src", alias / "src" / "file.py"):
        assert inspect_repo(target) == RepoStatus(inner.resolve(), True)


def test_inspect_repo_preserves_index_without_git_marker(load_plugin, tmp_path):
    paths = load_plugin("paths")
    inspect_repo = paths.inspect_repo
    find = paths.find_indexed_repo
    RepoStatus = paths.RepoStatus

    root = tmp_path / "db_only"
    db = root / ".codegraph" / "codegraph.db"
    db.parent.mkdir(parents=True)
    db.touch()
    src = root / "src"
    src.mkdir()
    file = src / "module.py"
    file.touch()
    missing = src / "missing.py"

    for target in (src, file, missing):
        assert inspect_repo(target) == RepoStatus(root.resolve(), True)
        assert find(target) == root.resolve()

    scratch = tmp_path / "scratch" / "nested"
    scratch.mkdir(parents=True)
    scratch_file = scratch / "note.txt"
    scratch_file.touch()
    for target in (scratch, scratch_file):
        assert inspect_repo(target) is None
        assert find(target) is None
