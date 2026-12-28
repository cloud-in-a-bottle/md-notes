"""One-time split of the old history layout, a single git repo at ``<data>/vault/.git`` covering every vault.

Each existing vault gets its own repo holding only the commits that changed it, with dates and messages kept and paths
relative to the vault. History of vaults that no longer exist is dropped. The shared repo is removed only once every
vault's new repo has been verified, so an interrupted split resumes on the next boot.
"""

import shutil
import subprocess
from pathlib import Path

import attr
from loguru import logger

from server.core.history_paths import history_root
from server.core.history_paths import repo_dir
from server.core.vaults import list_vault_names


class HistorySplitFailed(Exception):
    pass


@attr.s(auto_attribs=True, frozen=True)
class _Commit:
    sha: str
    author: bytes
    committer: bytes
    message: bytes


@attr.s(auto_attribs=True, frozen=True)
class _VaultCommit:
    source: _Commit
    # None when the vault didn't exist as of this commit.
    tree: str | None


def split_shared_repo(vault_path: Path) -> None:
    shared = vault_path / ".git"
    if not shared.exists():
        return
    commits = _read_commits(shared)
    history_root(vault_path).mkdir(parents=True, exist_ok=True)
    for name in list_vault_names(vault_path):
        final = repo_dir(vault_path, name)
        # Repos are only moved into place once verified, so an existing one is complete.
        if final.exists():
            continue
        vault_commits = _commits_for_vault(shared, commits, name)
        if not vault_commits:
            continue
        building = history_root(vault_path) / f"{name}.git.partial"
        if building.exists():
            shutil.rmtree(building)
        _build_repo(shared, building, vault_commits)
        _verify_repo(building, vault_commits)
        building.rename(final)
        logger.info("Split out history for vault {} ({} commits)", name, len(vault_commits))
    shutil.rmtree(shared)
    logger.info("Removed shared history repo at {}", shared)


def _git(repo: Path, *args: str, stdin: bytes = b"") -> bytes:
    proc = subprocess.run(["git", f"--git-dir={repo.absolute()}", *args], input=stdin, capture_output=True)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace")
        raise HistorySplitFailed(f"git {' '.join(args)} failed (rc={proc.returncode}): {err}")
    return proc.stdout


def _read_commits(repo: Path) -> list[_Commit]:
    """All commits on the current branch, oldest first."""
    if not _git(repo, "for-each-ref", "--count=1"):
        return []
    ident = "%an <%ae> %ad%x00%cn <%ce> %cd"
    out = _git(repo, "log", "-z", "--reverse", "--topo-order", "--date=raw", f"--format=%H%x00{ident}%x00%B")
    fields = out.removesuffix(b"\0").split(b"\0")
    return [
        _Commit(sha=sha.decode(), author=author, committer=committer, message=message)
        for sha, author, committer, message in zip(*[iter(fields)] * 4, strict=True)
    ]


def _commits_for_vault(repo: Path, commits: list[_Commit], name: str) -> list[_VaultCommit]:
    """The commits that changed this vault, each with the vault's directory as its root tree."""
    specs = b"".join(f"{c.sha}:{name}".encode() + b"\0" for c in commits)
    trees = _git(repo, "cat-file", "-z", "--batch-check=%(objecttype) %(objectname)", stdin=specs)
    result: list[_VaultCommit] = []
    previous: str | None = None
    for commit, line in zip(commits, trees.decode().splitlines(), strict=True):
        tree = line.removeprefix("tree ") if line.startswith("tree ") else None
        if tree != previous:
            result.append(_VaultCommit(source=commit, tree=tree))
        previous = tree
    return result


def _build_repo(shared: Path, target: Path, commits: list[_VaultCommit]) -> None:
    subprocess.run(["git", "init", "-q", "--bare", str(target)], check=True)
    head = _git(target, "symbolic-ref", "HEAD").strip()

    # Borrow the shared repo's objects while importing, then copy in just the reachable ones and detach.
    alternates = target / "objects" / "info" / "alternates"
    alternates.write_text(f"{(shared / 'objects').absolute()}\n")
    stream = bytearray()
    for commit in commits:
        source = commit.source
        stream += b"commit " + head + b"\n"
        stream += b"author " + source.author + b"\ncommitter " + source.committer + b"\n"
        stream += b"data %d\n" % len(source.message) + source.message + b"\n"
        stream += f'M 040000 {commit.tree} ""\n'.encode() if commit.tree else b"deleteall\n"
    _git(target, "fast-import", "--quiet", "--date-format=raw", stdin=bytes(stream))
    _git(target, "repack", "-a", "-d", "-q")
    alternates.unlink()

    _git(target, "read-tree", "HEAD")


def _verify_repo(repo: Path, commits: list[_VaultCommit]) -> None:
    _git(repo, "fsck", "--full", "--no-dangling")
    trees = _git(repo, "log", "--reverse", "--topo-order", "--format=%T").decode().split()
    empty_tree = _git(repo, "hash-object", "-t", "tree", "--stdin").decode().strip()
    if trees != [c.tree or empty_tree for c in commits]:
        raise HistorySplitFailed(f"{repo} does not match the history it was split from")
