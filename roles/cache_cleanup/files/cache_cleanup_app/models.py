"""Immutable domain models for homelab cache cleanup."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


class CleanupConfigError(ValueError):
    """Raised when cleanup configuration is invalid or unsafe."""


class UnsafeTargetError(ValueError):
    """Raised when a configured cleanup target violates safety guardrails."""


@dataclass(frozen=True, slots=True)
class FileEntry:
    """Metadata for a regular file discovered under a cleanup target."""

    path: Path
    size_bytes: int
    mtime_epoch: float


@dataclass(frozen=True, slots=True)
class DirectoryRule:
    """Age-based cleanup rule for an ephemeral cache directory."""

    name: str
    path: Path
    max_age_hours: float
    prune_empty_dirs: bool = True
    filename_patterns: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class OllamaPartialRule:
    """Safe cleanup rule for orphaned Ollama incomplete download partials."""

    name: str
    blobs_dir: Path
    max_age_hours: float


@dataclass(frozen=True, slots=True)
class DockerPruneConfig:
    """Scoped Docker image and build cache prune settings (never volumes)."""

    enabled: bool = False
    docker_bin: str = "/usr/bin/docker"
    until_hours: int = 168
    prune_images: bool = True
    prune_builder: bool = True


@dataclass(frozen=True, slots=True)
class CleanupConfig:
    """Top-level validated cleanup configuration."""

    directory_rules: tuple[DirectoryRule, ...]
    ollama_partial_rules: tuple[OllamaPartialRule, ...]
    docker_prune: DockerPruneConfig = DockerPruneConfig()
    default_dry_run: bool = False


@dataclass(frozen=True, slots=True)
class DockerPruneResult:
    """Outcome of a single scoped Docker prune command."""

    scope: str
    command: tuple[str, ...]
    executed: bool
    returncode: int
    stdout: str
    stderr: str


@dataclass(frozen=True, slots=True)
class TargetReport:
    """Execution report for a single directory or Ollama cleanup target."""

    name: str
    target_path: Path
    exists: bool
    dry_run: bool
    scanned_files: int
    matched_files: int
    deleted_files: int
    matched_bytes: int
    deleted_bytes: int
    skipped_recent_files: int
    skipped_protected_files: int
    removed_empty_dirs: int
    errors: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CleanupSummary:
    """Aggregated run summary across all targets and optional Docker prune."""

    dry_run: bool
    started_epoch: float
    targets: tuple[TargetReport, ...]
    docker_results: tuple[DockerPruneResult, ...]

    @property
    def total_matched_files(self) -> int:
        return sum(t.matched_files for t in self.targets)

    @property
    def total_deleted_files(self) -> int:
        return sum(t.deleted_files for t in self.targets)

    @property
    def total_matched_bytes(self) -> int:
        return sum(t.matched_bytes for t in self.targets)

    @property
    def total_deleted_bytes(self) -> int:
        return sum(t.deleted_bytes for t in self.targets)

    @property
    def total_errors(self) -> int:
        target_errors = sum(len(t.errors) for t in self.targets)
        docker_errors = sum(1 for r in self.docker_results if r.executed and r.returncode != 0)
        return target_errors + docker_errors
