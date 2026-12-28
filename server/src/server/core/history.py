"""Git-based autosave of vault contents.

Vault at ``<data>/vault/<name>/`` ↔ git repo at ``<data>/vault_history/<name>.git``. Repos live outside the vaults so
that file access to a vault never reaches git config or hooks. Every ``AUTOSAVE_INTERVAL_SECS`` we stage any changes
and commit them as ``autosave on <iso timestamp>``. Only files whose extension is in ``ALLOWED_EXTENSIONS`` are
included from untracked state — anything else is logged and skipped.

Nothing here is exposed on the API; ``HistoryManager`` is started/stopped from the Litestar lifespan.
"""

import asyncio
import shutil
import subprocess
from datetime import UTC
from datetime import datetime
from pathlib import Path
from typing import ClassVar

from loguru import logger

from server.core.history_migration import split_shared_repo
from server.core.history_paths import repo_dir
from server.core.vaults import list_vault_names

_GIT_USER_NAME = "md-notes"
_GIT_USER_EMAIL = "md-notes@localhost"

ALLOWED_EXTENSIONS: frozenset[str] = frozenset({".md", ".png", ".jpeg"})


class GitNotInstalled(Exception):
    pass


class HistoryManager:
    AUTOSAVE_INTERVAL_SECS: ClassVar[float] = 15 * 60

    def __init__(self, vault_path: Path) -> None:
        self._vault_path = vault_path
        self._task: asyncio.Task[None] | None = None
        # Held while committing. Renaming or deleting a vault must hold it too, so a repo never moves mid-commit.
        self.lock = asyncio.Lock()

    async def start(self) -> None:
        if shutil.which("git") is None:
            raise GitNotInstalled("git CLI not found on PATH")
        await asyncio.to_thread(split_shared_repo, self._vault_path)
        self._task = asyncio.create_task(self._loop())
        logger.info("History autosave started (interval={}s)", int(self.AUTOSAVE_INTERVAL_SECS))

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None
        logger.info("History autosave stopped")

    async def _loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(self.AUTOSAVE_INTERVAL_SECS)
                await self._autosave()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Autosave failed")

    async def _autosave(self) -> None:
        for name in list_vault_names(self._vault_path):
            async with self.lock:
                if not (self._vault_path / name).is_dir():
                    continue
                try:
                    await self._autosave_vault(name)
                except Exception:
                    logger.exception("Autosave failed for vault {}", name)

    async def _autosave_vault(self, name: str) -> None:
        if not repo_dir(self._vault_path, name).exists():
            await self._run_git(name, "init", "-q", "--bare")
            logger.info("Initialised history for vault {}", name)

        await self._run_git(name, "add", "-u")

        untracked = await self._list_untracked(name)
        to_add: list[str] = []
        for path in untracked:
            if Path(path).suffix.lower() in ALLOWED_EXTENSIONS:
                to_add.append(path)
            else:
                logger.warning("Skipping non-whitelisted file from autosave: {}/{}", name, path)
        if to_add:
            await self._run_git(name, "add", "--", *to_add)

        if await self._run_git(name, "diff", "--cached", "--quiet", check=False) == 0:
            return

        timestamp = datetime.now(UTC).isoformat(timespec="seconds")
        await self._run_git(name, "commit", "-q", "-m", f"autosave on {timestamp}")
        logger.info("Autosaved vault {} at {}", name, timestamp)

    async def _list_untracked(self, name: str) -> list[str]:
        out = await self._run_git_capture(name, "ls-files", "--others", "--exclude-standard", "-z")
        return [p for p in out.split("\0") if p]

    def _git_command(self, name: str, *args: str) -> list[str]:
        git_dir = repo_dir(self._vault_path, name)
        if args[0] == "init":
            return ["git", *args, str(git_dir)]
        return [
            "git",
            "-C",
            str(self._vault_path / name),
            f"--git-dir={git_dir.absolute()}",
            "--work-tree=.",
            "-c",
            f"user.name={_GIT_USER_NAME}",
            "-c",
            f"user.email={_GIT_USER_EMAIL}",
            *args,
        ]

    async def _run_git(self, name: str, *args: str, check: bool = True) -> int:
        proc = await asyncio.create_subprocess_exec(
            *self._git_command(name, *args),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        rc = proc.returncode
        assert rc is not None
        if check and rc != 0:
            err = stderr.decode("utf-8", errors="replace") if stderr else ""
            raise RuntimeError(f"git {' '.join(args)} failed (rc={rc}): {err}")
        return rc

    async def _run_git_capture(self, name: str, *args: str) -> str:
        proc = await asyncio.create_subprocess_exec(
            *self._git_command(name, *args),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        if proc.returncode != 0:
            err = stderr.decode("utf-8", errors="replace") if stderr else ""
            raise RuntimeError(f"git {' '.join(args)} failed (rc={proc.returncode}): {err}")
        return stdout.decode("utf-8", errors="replace")
