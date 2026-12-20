"""Core cache cleanup business logic with strict safety guardrails."""

from __future__ import annotations

import fnmatch
import logging
from pathlib import Path

from cache_cleanup_app.models import (
    CleanupConfig,
    CleanupSummary,
    DirectoryRule,
    DockerPruneResult,
    OllamaPartialRule,
    TargetReport,
    UnsafeTargetError,
)
from cache_cleanup_app.ports import ClockPort, DockerPrunerPort, FilesystemPort

LOGGER = logging.getLogger("homelab_cache_cleanup")

FORBIDDEN_ROOTS: frozenset[Path] = frozenset(
    {
        Path("/"),
        Path("/bin"),
        Path("/boot"),
        Path("/dev"),
        Path("/etc"),
        Path("/home"),
        Path("/lib"),
        Path("/lib64"),
        Path("/mnt"),
        Path("/mnt/ssd_media"),
        Path("/mnt/ssd_media2"),
        Path("/mnt/ollama_storage"),
        Path("/mnt/ollama_storage/ollama"),
        Path("/mnt/ollama_storage/ollama/data"),
        Path("/mnt/ollama_storage/ollama/data/models"),
        Path("/mnt/ollama_storage/ollama/data/models/manifests"),
        Path("/mnt/ollama_storage/ollama/data/models/manifests-v2"),
        Path("/mnt/ollama_storage/trading_lab"),
        Path("/mnt/ollama_storage/sports_betting_lab"),
        Path("/opt"),
        Path("/proc"),
        Path("/root"),
        Path("/run"),
        Path("/sbin"),
        Path("/srv"),
        Path("/sys"),
        Path("/tmp"),
        Path("/usr"),
        Path("/var"),
        Path("/var/lib"),
        Path("/var/lib/containerd"),
        Path("/var/lib/docker"),
        Path("/var/lib/docker/volumes"),
        Path("/var/lib/docker/volumes/jellyfin-stack_jellyfin_config"),
        Path("/var/lib/docker/volumes/jellyfin-stack_jellyfin_config/_data"),
    }
)

FORBIDDEN_PATH_SEGMENTS: frozenset[str] = frozenset(
    {
        "jellyfin-stack_jellyfin_config",
        "jellyfin_config",
        "manifests",
        "manifests-v2",
        "trading_lab",
        "sports_betting_lab",
    }
)

PROTECTED_FILENAMES: frozenset[str] = frozenset(
    {
        ".jellyfin-cache",
        ".jellyfin-data",
        "CACHEDIR.TAG",
        ".keep",
        ".gitkeep",
    }
)

PROTECTED_SUFFIXES: tuple[str, ...] = (
    ".db",
    ".sqlite",
    ".sqlite3",
    ".db-wal",
    ".db-shm",
    ".xml",
    ".nfo",
)


def is_ollama_partial_filename(filename: str) -> bool:
    """Return True strictly for Ollama incomplete pull partial blob files."""
    if not filename or filename.startswith("."):
        return False
    return filename.endswith("-partial") or "-partial-" in filename


def is_protected_filename(filename: str) -> bool:
    """Return True if a filename must never be deleted by cache cleanup."""
    if filename in PROTECTED_FILENAMES:
        return True
    lowered = filename.lower()
    return any(lowered.endswith(suffix) for suffix in PROTECTED_SUFFIXES)


def format_bytes(num_bytes: int) -> str:
    """Format a byte count into a concise human-readable string."""
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    value = float(max(0, num_bytes))
    for unit in units:
        if value < 1024.0 or unit == units[-1]:
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.2f} {unit}"
        value /= 1024.0
    return f"{num_bytes} B"


class CacheCleanupService:
    """Coordinates safe, observable cache cleanup across configured targets."""

    def __init__(
        self,
        *,
        fs: FilesystemPort,
        clock: ClockPort,
        docker_pruner: DockerPrunerPort | None = None,
    ) -> None:
        self._fs = fs
        self._clock = clock
        self._docker_pruner = docker_pruner

    def run(
        self,
        config: CleanupConfig,
        *,
        dry_run_override: bool | None = None,
    ) -> CleanupSummary:
        """Execute all configured cleanup rules and return a full summary."""
        dry_run = config.default_dry_run if dry_run_override is None else dry_run_override
        now_epoch = self._clock.now_epoch()
        mode = "DRY-RUN" if dry_run else "LIVE"
        LOGGER.info(
            "Starting homelab cache cleanup (mode=%s, dir_rules=%d, "
            "ollama_rules=%d, docker_prune=%s)",
            mode,
            len(config.directory_rules),
            len(config.ollama_partial_rules),
            config.docker_prune.enabled,
        )

        reports: list[TargetReport] = []
        for rule in config.directory_rules:
            reports.append(
                self._clean_directory_rule(
                    rule,
                    now_epoch=now_epoch,
                    dry_run=dry_run,
                )
            )

        for ollama_rule in config.ollama_partial_rules:
            reports.append(
                self._clean_ollama_partial_rule(
                    ollama_rule,
                    now_epoch=now_epoch,
                    dry_run=dry_run,
                )
            )

        docker_results = self._run_docker_prune(config, dry_run=dry_run)
        summary = CleanupSummary(
            dry_run=dry_run,
            started_epoch=now_epoch,
            targets=tuple(reports),
            docker_results=tuple(docker_results),
        )

        LOGGER.info(
            "Completed homelab cache cleanup (mode=%s, matched_files=%d, "
            "matched_size=%s, deleted_files=%d, reclaimed_size=%s, errors=%d)",
            mode,
            summary.total_matched_files,
            format_bytes(summary.total_matched_bytes),
            summary.total_deleted_files,
            format_bytes(summary.total_deleted_bytes),
            summary.total_errors,
        )
        return summary

    def _validate_target_root(self, raw_path: Path, *, rule_name: str) -> Path:
        if not raw_path.is_absolute():
            raise UnsafeTargetError(f"Rule '{rule_name}' path must be absolute: {raw_path}")
        resolved = self._fs.resolve(raw_path)
        if resolved in FORBIDDEN_ROOTS:
            raise UnsafeTargetError(f"Rule '{rule_name}' targets forbidden root path: {resolved}")
        forbidden_hit = FORBIDDEN_PATH_SEGMENTS.intersection(resolved.parts)
        if forbidden_hit:
            segments = ", ".join(sorted(forbidden_hit))
            raise UnsafeTargetError(
                f"Rule '{rule_name}' targets protected segment(s) " f"({segments}): {resolved}"
            )
        return resolved

    def _clean_directory_rule(
        self,
        rule: DirectoryRule,
        *,
        now_epoch: float,
        dry_run: bool,
    ) -> TargetReport:
        resolved = self._validate_target_root(rule.path, rule_name=rule.name)
        if not self._fs.exists(resolved) or not self._fs.is_dir(resolved):
            LOGGER.info(
                "[%s] Skipping missing directory: %s",
                rule.name,
                resolved,
            )
            return TargetReport(
                name=rule.name,
                target_path=resolved,
                exists=False,
                dry_run=dry_run,
                scanned_files=0,
                matched_files=0,
                deleted_files=0,
                matched_bytes=0,
                deleted_bytes=0,
                skipped_recent_files=0,
                skipped_protected_files=0,
                removed_empty_dirs=0,
            )

        cutoff_epoch = now_epoch - (rule.max_age_hours * 3600.0)
        scanned = 0
        matched = 0
        deleted = 0
        matched_bytes = 0
        deleted_bytes = 0
        skipped_recent = 0
        skipped_protected = 0
        errors: list[str] = []

        for entry in self._fs.iter_files(resolved):
            scanned += 1
            entry_resolved = self._fs.resolve(entry.path)
            if not entry_resolved.is_relative_to(resolved):
                skipped_protected += 1
                continue
            if is_protected_filename(entry.path.name):
                skipped_protected += 1
                continue
            if rule.filename_patterns and not any(
                fnmatch.fnmatch(entry.path.name, pattern) for pattern in rule.filename_patterns
            ):
                skipped_protected += 1
                continue
            if entry.mtime_epoch >= cutoff_epoch:
                skipped_recent += 1
                continue

            matched += 1
            matched_bytes += entry.size_bytes
            if dry_run:
                LOGGER.debug(
                    "[%s] DRY-RUN would delete %s (%s)",
                    rule.name,
                    entry.path,
                    format_bytes(entry.size_bytes),
                )
                continue

            try:
                self._fs.unlink_file(entry.path)
                deleted += 1
                deleted_bytes += entry.size_bytes
            except OSError as exc:
                msg = f"Failed to delete {entry.path}: {exc}"
                LOGGER.error("[%s] %s", rule.name, msg)
                errors.append(msg)

        removed_empty_dirs = 0
        if rule.prune_empty_dirs and not dry_run:
            removed_empty_dirs = self._prune_empty_subdirs(
                resolved,
                rule_name=rule.name,
                errors=errors,
            )

        LOGGER.info(
            "[%s] path=%s dry_run=%s scanned=%d matched=%d (%s) "
            "deleted=%d (%s) skipped_recent=%d skipped_protected=%d "
            "removed_empty_dirs=%d errors=%d",
            rule.name,
            resolved,
            dry_run,
            scanned,
            matched,
            format_bytes(matched_bytes),
            deleted,
            format_bytes(deleted_bytes),
            skipped_recent,
            skipped_protected,
            removed_empty_dirs,
            len(errors),
        )
        return TargetReport(
            name=rule.name,
            target_path=resolved,
            exists=True,
            dry_run=dry_run,
            scanned_files=scanned,
            matched_files=matched,
            deleted_files=deleted,
            matched_bytes=matched_bytes,
            deleted_bytes=deleted_bytes,
            skipped_recent_files=skipped_recent,
            skipped_protected_files=skipped_protected,
            removed_empty_dirs=removed_empty_dirs,
            errors=tuple(errors),
        )

    def _clean_ollama_partial_rule(
        self,
        rule: OllamaPartialRule,
        *,
        now_epoch: float,
        dry_run: bool,
    ) -> TargetReport:
        resolved = self._validate_target_root(
            rule.blobs_dir,
            rule_name=rule.name,
        )
        if resolved.name != "blobs":
            raise UnsafeTargetError(
                f"Ollama partial rule '{rule.name}' must target a 'blobs' "
                f"directory, got: {resolved}"
            )
        if not self._fs.exists(resolved) or not self._fs.is_dir(resolved):
            LOGGER.info(
                "[%s] Skipping missing Ollama blobs directory: %s",
                rule.name,
                resolved,
            )
            return TargetReport(
                name=rule.name,
                target_path=resolved,
                exists=False,
                dry_run=dry_run,
                scanned_files=0,
                matched_files=0,
                deleted_files=0,
                matched_bytes=0,
                deleted_bytes=0,
                skipped_recent_files=0,
                skipped_protected_files=0,
                removed_empty_dirs=0,
            )

        cutoff_epoch = now_epoch - (rule.max_age_hours * 3600.0)
        scanned = 0
        matched = 0
        deleted = 0
        matched_bytes = 0
        deleted_bytes = 0
        skipped_recent = 0
        skipped_protected = 0
        errors: list[str] = []

        for entry in self._fs.iter_files(resolved):
            scanned += 1
            entry_resolved = self._fs.resolve(entry.path)
            if not entry_resolved.is_relative_to(resolved):
                skipped_protected += 1
                continue
            if not is_ollama_partial_filename(entry.path.name):
                # Never touch active Ollama model blobs or non-partial files.
                skipped_protected += 1
                continue
            if entry.mtime_epoch >= cutoff_epoch:
                skipped_recent += 1
                continue

            matched += 1
            matched_bytes += entry.size_bytes
            if dry_run:
                LOGGER.info(
                    "[%s] DRY-RUN would delete orphaned partial %s (%s)",
                    rule.name,
                    entry.path,
                    format_bytes(entry.size_bytes),
                )
                continue

            try:
                self._fs.unlink_file(entry.path)
                deleted += 1
                deleted_bytes += entry.size_bytes
            except OSError as exc:
                msg = f"Failed to delete Ollama partial {entry.path}: {exc}"
                LOGGER.error("[%s] %s", rule.name, msg)
                errors.append(msg)

        LOGGER.info(
            "[%s] path=%s dry_run=%s scanned=%d matched_partials=%d (%s) "
            "deleted=%d (%s) skipped_recent=%d preserved_blobs=%d errors=%d",
            rule.name,
            resolved,
            dry_run,
            scanned,
            matched,
            format_bytes(matched_bytes),
            deleted,
            format_bytes(deleted_bytes),
            skipped_recent,
            skipped_protected,
            len(errors),
        )
        return TargetReport(
            name=rule.name,
            target_path=resolved,
            exists=True,
            dry_run=dry_run,
            scanned_files=scanned,
            matched_files=matched,
            deleted_files=deleted,
            matched_bytes=matched_bytes,
            deleted_bytes=deleted_bytes,
            skipped_recent_files=skipped_recent,
            skipped_protected_files=skipped_protected,
            removed_empty_dirs=0,
            errors=tuple(errors),
        )

    def _prune_empty_subdirs(
        self,
        root: Path,
        *,
        rule_name: str,
        errors: list[str],
    ) -> int:
        removed = 0
        for subdir in self._fs.iter_dirs_bottom_up(root):
            if subdir == root:
                continue
            try:
                if self._fs.is_dir_empty(subdir):
                    self._fs.rmdir(subdir)
                    removed += 1
            except OSError as exc:
                msg = f"Failed to remove empty directory {subdir}: {exc}"
                LOGGER.error("[%s] %s", rule_name, msg)
                errors.append(msg)
        return removed

    def _run_docker_prune(
        self,
        config: CleanupConfig,
        *,
        dry_run: bool,
    ) -> list[DockerPruneResult]:
        if not config.docker_prune.enabled:
            return []
        if self._docker_pruner is None:
            raise RuntimeError("Docker prune is enabled but no DockerPrunerPort was provided")

        results: list[DockerPruneResult] = []
        if config.docker_prune.prune_images:
            res = self._docker_pruner.prune_images(
                until_hours=config.docker_prune.until_hours,
                dry_run=dry_run,
            )
            results.append(res)
            self._log_docker_result(res)

        if config.docker_prune.prune_builder:
            res = self._docker_pruner.prune_builder(
                until_hours=config.docker_prune.until_hours,
                dry_run=dry_run,
            )
            results.append(res)
            self._log_docker_result(res)

        return results

    @staticmethod
    def _log_docker_result(result: DockerPruneResult) -> None:
        cmd_str = " ".join(result.command)
        if not result.executed:
            LOGGER.info(
                "[docker:%s] DRY-RUN would execute: %s",
                result.scope,
                cmd_str,
            )
            return
        if result.returncode != 0:
            LOGGER.error(
                "[docker:%s] command failed (rc=%d): %s stderr=%s",
                result.scope,
                result.returncode,
                cmd_str,
                result.stderr,
            )
        else:
            LOGGER.info(
                "[docker:%s] completed (rc=0): %s",
                result.scope,
                result.stdout or "no output",
            )
