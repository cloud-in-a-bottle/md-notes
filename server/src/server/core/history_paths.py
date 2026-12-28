import shutil
from pathlib import Path


def history_root(vault_path: Path) -> Path:
    return vault_path.parent / f"{vault_path.name}_history"


def repo_dir(vault_path: Path, vault_name: str) -> Path:
    return history_root(vault_path) / f"{vault_name}.git"


def delete_repo(vault_path: Path, vault_name: str) -> None:
    repo = repo_dir(vault_path, vault_name)
    if repo.exists():
        shutil.rmtree(repo)


def rename_repo(vault_path: Path, old_name: str, new_name: str) -> None:
    # Anything already at the new name is left over from a vault that no longer exists.
    delete_repo(vault_path, new_name)
    src = repo_dir(vault_path, old_name)
    if src.exists():
        src.rename(repo_dir(vault_path, new_name))
