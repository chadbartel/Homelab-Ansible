"""CLI entrypoint for homelab-cache-cleanup."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from cache_cleanup_app.adapters import (
    LocalFilesystemAdapter,
    SubprocessDockerPrunerAdapter,
    SystemClockAdapter,
)
from cache_cleanup_app.config import load_config_file
from cache_cleanup_app.models import (
    CleanupConfigError,
    CleanupSummary,
    UnsafeTargetError,
)
from cache_cleanup_app.service import CacheCleanupService, format_bytes

DEFAULT_CONFIG_PATH = Path("/etc/homelab-cache-cleanup/config.json")


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="homelab-cache-cleanup",
        description=(
            "Safe, observable cache cleanup for Jellyfin, Ollama partial "
            "downloads, and optional scoped Docker caches."
        ),
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help=f"Path to JSON config file (default: {DEFAULT_CONFIG_PATH})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Log reclaimable files and bytes without deleting anything.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit machine-readable JSON summary to stdout.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable DEBUG logging (logs individual candidate files).",
    )
    return parser


def summary_to_dict(summary: CleanupSummary) -> dict[str, Any]:
    """Serialize CleanupSummary into a JSON-safe dictionary."""
    return {
        "dry_run": summary.dry_run,
        "started_epoch": summary.started_epoch,
        "total_matched_files": summary.total_matched_files,
        "total_matched_bytes": summary.total_matched_bytes,
        "total_matched_human": format_bytes(summary.total_matched_bytes),
        "total_deleted_files": summary.total_deleted_files,
        "total_deleted_bytes": summary.total_deleted_bytes,
        "total_deleted_human": format_bytes(summary.total_deleted_bytes),
        "total_errors": summary.total_errors,
        "targets": [
            {
                "name": t.name,
                "target_path": str(t.target_path),
                "exists": t.exists,
                "dry_run": t.dry_run,
                "scanned_files": t.scanned_files,
                "matched_files": t.matched_files,
                "deleted_files": t.deleted_files,
                "matched_bytes": t.matched_bytes,
                "deleted_bytes": t.deleted_bytes,
                "skipped_recent_files": t.skipped_recent_files,
                "skipped_protected_files": t.skipped_protected_files,
                "removed_empty_dirs": t.removed_empty_dirs,
                "errors": list(t.errors),
            }
            for t in summary.targets
        ],
        "docker_results": [
            {
                "scope": r.scope,
                "command": list(r.command),
                "executed": r.executed,
                "returncode": r.returncode,
                "stdout": r.stdout,
                "stderr": r.stderr,
            }
            for r in summary.docker_results
        ],
    }


def _configure_logging(*, verbose: bool, to_stderr: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    stream = sys.stderr if to_stderr else sys.stdout
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        stream=stream,
        force=True,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint returning POSIX exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    _configure_logging(verbose=args.verbose, to_stderr=args.json_output)

    try:
        config = load_config_file(args.config)
        service = CacheCleanupService(
            fs=LocalFilesystemAdapter(),
            clock=SystemClockAdapter(),
            docker_pruner=SubprocessDockerPrunerAdapter(docker_bin=config.docker_prune.docker_bin),
        )
        dry_run_override = True if args.dry_run else None
        summary = service.run(config, dry_run_override=dry_run_override)
    except (CleanupConfigError, UnsafeTargetError) as exc:
        logging.getLogger("homelab_cache_cleanup").error("%s", exc)
        return 2

    if args.json_output:
        print(json.dumps(summary_to_dict(summary), indent=2, sort_keys=True))

    return 1 if summary.total_errors > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
