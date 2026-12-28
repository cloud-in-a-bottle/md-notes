import subprocess
from collections.abc import Callable
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

import pytest
from litestar.testing import TestClient

from server.core.config import Config
from server.core.history import HistoryManager
from server.core.history_migration import HistorySplitFailed
from server.core.history_migration import split_shared_repo
from server.core.history_paths import repo_dir
from server.core.vaults import create_vault
from server.core.vaults import delete_vault
from server.core.vaults import rename_vault
from server.web.app import create_app

OWNER = {"x-openhost-is-owner": "true"}

RunAsync = Callable[[Coroutine[Any, Any, Any]], Any]


def git(repo: Path, *args: str) -> str:
    out = subprocess.run(["git", f"--git-dir={repo}", *args], check=True, capture_output=True, text=True)
    return out.stdout.strip()


def write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def shared_commit(vaults: Path, message: str, date: str) -> None:
    """Commit everything the way the single-repo layout did."""
    base = ["git", "-C", str(vaults), "-c", "user.name=md-notes", "-c", "user.email=md-notes@localhost"]
    subprocess.run(["git", "init", "-q", str(vaults)], check=True)
    subprocess.run([*base, "add", "-A"], check=True)
    env = {"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date, "PATH": "/usr/bin:/bin:/usr/local/bin"}
    subprocess.run([*base, "commit", "-q", "-m", message], check=True, env=env)


@pytest.fixture
def vaults(tmp_path: Path) -> Path:
    path = tmp_path / "vault"
    path.mkdir()
    return path


@pytest.fixture
def shared(vaults: Path) -> Path:
    write(vaults / "my notes" / "a.md", "one")
    write(vaults / "work" / "sub" / "w.md", "work one")
    write(vaults / "gone" / "secret.md", "old secret")
    shared_commit(vaults, "first", "2026-01-01T00:00:00+00:00")
    write(vaults / "my notes" / "a.md", "two")
    shared_commit(vaults, "second\n\nwith a body", "2026-01-02T00:00:00-07:00")
    write(vaults / "work" / "sub" / "w.md", "work two")
    (vaults / "gone" / "secret.md").unlink()
    (vaults / "gone").rmdir()
    shared_commit(vaults, "third", "2026-01-03T00:00:00+00:00")
    return vaults / ".git"


# ── Autosave ──────────────────────────────────────────────────────────────


def test_autosave_keeps_vaults_separate(vaults: Path, run_async: RunAsync) -> None:
    write(vaults / "a" / "note.md", "a1")
    write(vaults / "a" / "skip.txt", "no")
    write(vaults / "b" / "note.md", "b1")
    manager = HistoryManager(vaults)
    run_async(manager._autosave())
    write(vaults / "a" / "note.md", "a2")
    run_async(manager._autosave())

    a, b = repo_dir(vaults, "a"), repo_dir(vaults, "b")
    assert git(a, "ls-tree", "-r", "--name-only", "HEAD") == "note.md"
    assert git(a, "show", "HEAD:note.md") == "a2"
    assert git(a, "rev-list", "--count", "HEAD") == "2"
    assert git(b, "rev-list", "--count", "HEAD") == "1"
    assert not (vaults / ".git").exists()
    assert sorted(p.name for p in (vaults / "a").iterdir()) == ["note.md", "skip.txt"]


def test_autosave_survives_one_broken_vault(vaults: Path, run_async: RunAsync) -> None:
    write(vaults / "a" / "note.md", "a")
    write(vaults / "b" / "note.md", "b")
    write(repo_dir(vaults, "a") / "junk", "not a repo")
    run_async(HistoryManager(vaults)._autosave())
    assert git(repo_dir(vaults, "b"), "show", "HEAD:note.md") == "b"


def test_history_follows_rename_and_delete(vaults: Path, run_async: RunAsync) -> None:
    write(vaults / "a" / "note.md", "a1")
    manager = HistoryManager(vaults)
    run_async(manager._autosave())
    write(repo_dir(vaults, "b") / "stale", "x")

    rename_vault(vaults, "a", "b")
    write(vaults / "b" / "note.md", "a2")
    run_async(manager._autosave())
    assert not repo_dir(vaults, "a").exists()
    assert git(repo_dir(vaults, "b"), "rev-list", "--count", "HEAD") == "2"

    delete_vault(vaults, "b")
    assert not repo_dir(vaults, "b").exists()

    create_vault(vaults, "b")
    write(vaults / "b" / "new.md", "new")
    run_async(manager._autosave())
    assert git(repo_dir(vaults, "b"), "rev-list", "--count", "HEAD") == "1"


def test_vault_api_moves_and_removes_history(vaults: Path, tmp_path: Path, run_async: RunAsync) -> None:
    write(vaults / "a" / "note.md", "a1")
    run_async(HistoryManager(vaults)._autosave())
    with TestClient(app=create_app(Config(vault_path=vaults, db_path=tmp_path / "main.db"))) as client:
        assert client.patch("/api/vaults/a", json={"name": "b"}, headers=OWNER).status_code == 200
        assert repo_dir(vaults, "b").exists() and not repo_dir(vaults, "a").exists()
        assert client.delete("/api/vaults/b", headers=OWNER).status_code == 200
        assert not repo_dir(vaults, "b").exists()


# ── Splitting the shared repo ─────────────────────────────────────────────


def test_split_keeps_each_vaults_commits(vaults: Path, shared: Path) -> None:
    split_shared_repo(vaults)

    assert not shared.exists()
    notes, work = repo_dir(vaults, "my notes"), repo_dir(vaults, "work")
    assert git(notes, "log", "--date=raw", "--format=%s|%ad|%an") == (
        "second|1767337200 -0700|md-notes\nfirst|1767225600 +0000|md-notes"
    )
    assert git(notes, "log", "-1", "--format=%b") == "with a body"
    assert git(notes, "show", "HEAD~1:a.md") == "one"
    assert git(work, "log", "--format=%s") == "third\nfirst"
    assert git(work, "show", "HEAD:sub/w.md") == "work two"


def test_split_leaves_no_trace_of_other_vaults(vaults: Path, shared: Path) -> None:
    secret = git(shared, "rev-parse", "HEAD~2:gone/secret.md")
    split_shared_repo(vaults)
    for name in ("my notes", "work"):
        objects = git(repo_dir(vaults, name), "cat-file", "--batch-all-objects", "--batch-check=%(objectname)")
        assert secret not in objects.split()
    assert not repo_dir(vaults, "gone").exists()


def test_autosave_continues_after_split(vaults: Path, shared: Path, run_async: RunAsync) -> None:
    split_shared_repo(vaults)
    manager = HistoryManager(vaults)
    run_async(manager._autosave())
    assert git(repo_dir(vaults, "work"), "rev-list", "--count", "HEAD") == "2"
    write(vaults / "work" / "sub" / "w.md", "work three")
    run_async(manager._autosave())
    assert git(repo_dir(vaults, "work"), "log", "--format=", "--name-status", "-1") == "M\tsub/w.md"


def test_split_handles_vault_deleted_then_recreated(vaults: Path, shared: Path) -> None:
    write(vaults / "gone" / "fresh.md", "fresh")
    shared_commit(vaults, "fourth", "2026-01-04T00:00:00+00:00")
    split_shared_repo(vaults)
    repo = repo_dir(vaults, "gone")
    assert git(repo, "log", "--format=%s") == "fourth\nthird\nfirst"
    assert git(repo, "ls-tree", "-r", "--name-only", "HEAD") == "fresh.md"


def test_failed_split_keeps_shared_repo_and_can_retry(
    vaults: Path, shared: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*args: object) -> None:
        raise HistorySplitFailed("boom")

    with monkeypatch.context() as patch:
        patch.setattr("server.core.history_migration._verify_repo", fail)
        with pytest.raises(HistorySplitFailed):
            split_shared_repo(vaults)
    assert git(shared, "rev-list", "--count", "HEAD") == "3"
    split_shared_repo(vaults)
    assert git(repo_dir(vaults, "work"), "rev-list", "--count", "HEAD") == "2"
    assert not list(repo_dir(vaults, "work").parent.glob("*.partial"))


def test_split_with_no_commits(vaults: Path) -> None:
    write(vaults / "a" / "note.md", "a")
    subprocess.run(["git", "init", "-q", str(vaults)], check=True)
    split_shared_repo(vaults)
    assert not (vaults / ".git").exists()
    assert not repo_dir(vaults, "a").exists()


def test_split_keeps_an_existing_vault_repo(vaults: Path, shared: Path, run_async: RunAsync) -> None:
    run_async(HistoryManager(vaults)._autosave())
    before = git(repo_dir(vaults, "work"), "rev-parse", "HEAD")
    split_shared_repo(vaults)
    assert git(repo_dir(vaults, "work"), "rev-parse", "HEAD") == before
    assert not shared.exists()
