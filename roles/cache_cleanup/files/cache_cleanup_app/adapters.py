"""Concrete adapters implementing Clock, Filesystem, and DockerPruner ports."""

from __future__ import annotations

import os
import stat
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

from cache_cleanup_app.models import DockerPruneResult, FileEntry


class SystemClockAdapter:
    """Wall-clock adapter backed by `time.time`."""

    def now_epoch(self) -> float:
        return time.time()


class LocalFilesystemAdapter:
    """Safe local filesystem adapter that never follows symlinks."""

    def exists(self, path: Path) -> bool:
        return os.path.lexists(path)

    def is_dir(self, path: Path) -> bool:
        try:
            st = os.lstat(path)
        except OSError:
            return False
        return stat.S_ISDIR(st.st_mode)

    def resolve(self, path: Path) -> Path:
        return path.resolve(strict=False)

    def iter_files(self, root: Path) -> Iterator[FileEntry]:
        resolved_root = root.resolve(strict=False)
        for dirpath, _dirnames, filenames in os.walk(
            resolved_root,
            topdown=True,
            followlinks=False,
        ):
            current_dir = Path(dirpath)
            for filename in sorted(filenames):
                candidate = current_dir / filename
                try:
                    st = os.lstat(candidate)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                yield FileEntry(
                    path=candidate,
                    size_bytes=st.st_size,
                    mtime_epoch=st.st_mtime,
                )

    def iter_dirs_bottom_up(self, root: Path) -> Iterator[Path]:
        resolved_root = root.resolve(strict=False)
        for dirpath, _dirnames, _filenames in os.walk(
            resolved_root,
            topdown=False,
            followlinks=False,
        ):
            current_dir = Path(dirpath)
            if current_dir == resolved_root:
                continue
            try:
                st = os.lstat(current_dir)
            except OSError:
                continue
            if stat.S_ISDIR(st.st_mode):
                yield current_dir

    def is_dir_empty(self, path: Path) -> bool:
        with os.scandir(path) as entries:
            return next(entries, None) is None

    def unlink_file(self, path: Path) -> None:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"Refusing to unlink non-regular file: {path}")
        path.unlink()

    def rmdir(self, path: Path) -> None:
        st = os.lstat(path)
        if not stat.S_ISDIR(st.st_mode):
            raise OSError(f"Refusing to rmdir non-directory: {path}")
        path.rmdir()


class SubprocessDockerPrunerAdapter:
    """Scoped Docker CLI pruner (strictly image/builder with age filter)."""

    def __init__(
        self,
        docker_bin: str = "/usr/bin/docker",
        timeout_seconds: int = 120,
    ) -> None:
        self._docker_bin = docker_bin
        self._timeout_seconds = timeout_seconds

    def prune_images(
        self,
        *,
        until_hours: int,
        dry_run: bool,
    ) -> DockerPruneResult:
        return self._run_scoped_prune(
            scope="images",
            subcommand="image",
            until_hours=until_hours,
            dry_run=dry_run,
        )

    def prune_builder(
        self,
        *,
        until_hours: int,
        dry_run: bool,
    ) -> DockerPruneResult:
        return self._run_scoped_prune(
            scope="builder",
            subcommand="builder",
            until_hours=until_hours,
            dry_run=dry_run,
        )

    def _run_scoped_prune(
        self,
        *,
        scope: str,
        subcommand: str,
        until_hours: int,
        dry_run: bool,
    ) -> DockerPruneResult:
        if until_hours < 1:
            raise ValueError("Docker prune until_hours must be >= 1")
        cmd = (
            self._docker_bin,
            subcommand,
            "prune",
            "-af",
            "--filter",
            f"until={until_hours}h",
        )
        if dry_run:
            return DockerPruneResult(
                scope=scope,
                command=cmd,
                executed=False,
                returncode=0,
                stdout="",
                stderr="",
            )
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=self._timeout_seconds,
            check=False,
        )
        return DockerPruneResult(
            scope=scope,
            command=cmd,
            executed=True,
            returncode=completed.returncode,
            stdout=completed.stdout.strip(),
            stderr=completed.stderr.strip(),
        )
