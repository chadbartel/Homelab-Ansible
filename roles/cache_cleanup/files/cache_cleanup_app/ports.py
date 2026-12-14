"""Domain ports (Protocol interfaces) for testable, SOLID cleanup logic."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Protocol, runtime_checkable

from cache_cleanup_app.models import DockerPruneResult, FileEntry


@runtime_checkable
class ClockPort(Protocol):
    """Port providing current wall-clock epoch seconds."""

    def now_epoch(self) -> float:
        """Return current POSIX timestamp in seconds."""
        ...


@runtime_checkable
class FilesystemPort(Protocol):
    """Port abstracting safe, non-symlink-following filesystem operations."""

    def exists(self, path: Path) -> bool:
        """Return True if path exists without following a broken symlink."""
        ...

    def is_dir(self, path: Path) -> bool:
        """Return True if path is a real directory (not a symlink)."""
        ...

    def resolve(self, path: Path) -> Path:
        """Return the canonical resolved Path."""
        ...

    def iter_files(self, root: Path) -> Iterator[FileEntry]:
        """Yield regular non-symlink files recursively under root."""
        ...

    def iter_dirs_bottom_up(self, root: Path) -> Iterator[Path]:
        """Yield non-symlink subdirectories under root in bottom-up order."""
        ...

    def is_dir_empty(self, path: Path) -> bool:
        """Return True if directory contains zero entries."""
        ...

    def unlink_file(self, path: Path) -> None:
        """Delete a single regular file."""
        ...

    def rmdir(self, path: Path) -> None:
        """Delete an empty directory."""
        ...


@runtime_checkable
class DockerPrunerPort(Protocol):
    """Port for scoped, age-filtered Docker image and build cache pruning."""

    def prune_images(
        self,
        *,
        until_hours: int,
        dry_run: bool,
    ) -> DockerPruneResult:
        """Run scoped `docker image prune -af --filter until=<hours>h`."""
        ...

    def prune_builder(
        self,
        *,
        until_hours: int,
        dry_run: bool,
    ) -> DockerPruneResult:
        """Run scoped `docker builder prune -af --filter until=<hours>h`."""
        ...
