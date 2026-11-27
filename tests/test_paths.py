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
