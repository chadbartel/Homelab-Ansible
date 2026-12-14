"""JSON configuration loader and schema validator."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from cache_cleanup_app.models import (
    CleanupConfig,
    CleanupConfigError,
    DirectoryRule,
    DockerPruneConfig,
    OllamaPartialRule,
)


def _require_non_empty_str(mapping: dict[str, Any], key: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or not value.strip():
        raise CleanupConfigError(f"Expected non-empty string for '{key}'")
    return value.strip()


def _require_non_negative_number(mapping: dict[str, Any], key: str) -> float:
    value = mapping.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CleanupConfigError(f"Expected numeric value for '{key}'")
    if value < 0:
        raise CleanupConfigError(f"Expected non-negative value for '{key}'")
    return float(value)


def _require_bool(mapping: dict[str, Any], key: str, default: bool) -> bool:
    value = mapping.get(key, default)
    if not isinstance(value, bool):
        raise CleanupConfigError(f"Expected boolean value for '{key}'")
    return value


def parse_config_dict(raw: dict[str, Any]) -> CleanupConfig:
    """Validate a raw parsed JSON mapping into a CleanupConfig instance."""
    if not isinstance(raw, dict):
        raise CleanupConfigError("Top-level configuration must be a JSON object")

    default_dry_run = _require_bool(raw, "dry_run", False)

    dir_rules_raw = raw.get("directory_rules", [])
    if not isinstance(dir_rules_raw, list):
        raise CleanupConfigError("'directory_rules' must be a list")

    dir_rules: list[DirectoryRule] = []
    for item in dir_rules_raw:
        if not isinstance(item, dict):
            raise CleanupConfigError("Each directory rule must be an object")
        patterns_raw = item.get("filename_patterns", [])
        if not isinstance(patterns_raw, list) or not all(
            isinstance(p, str) and p.strip() for p in patterns_raw
        ):
            raise CleanupConfigError("'filename_patterns' must be a list of non-empty strings")
        dir_rules.append(
            DirectoryRule(
                name=_require_non_empty_str(item, "name"),
                path=Path(_require_non_empty_str(item, "path")),
                max_age_hours=_require_non_negative_number(item, "max_age_hours"),
                prune_empty_dirs=_require_bool(item, "prune_empty_dirs", True),
                filename_patterns=tuple(p.strip() for p in patterns_raw),
            )
        )

    ollama_rules_raw = raw.get("ollama_partial_rules", [])
    if not isinstance(ollama_rules_raw, list):
        raise CleanupConfigError("'ollama_partial_rules' must be a list")

    ollama_rules: list[OllamaPartialRule] = []
    for item in ollama_rules_raw:
        if not isinstance(item, dict):
            raise CleanupConfigError("Each ollama partial rule must be an object")
        ollama_rules.append(
            OllamaPartialRule(
                name=_require_non_empty_str(item, "name"),
                blobs_dir=Path(_require_non_empty_str(item, "blobs_dir")),
                max_age_hours=_require_non_negative_number(item, "max_age_hours"),
            )
        )

    docker_raw = raw.get("docker_prune", {})
    if not isinstance(docker_raw, dict):
        raise CleanupConfigError("'docker_prune' must be an object")

    until_raw = docker_raw.get("until_hours", 168)
    if isinstance(until_raw, bool) or not isinstance(until_raw, int) or until_raw < 1:
        raise CleanupConfigError("'docker_prune.until_hours' must be an integer >= 1")

    docker_bin = docker_raw.get("docker_bin", "/usr/bin/docker")
    if not isinstance(docker_bin, str) or not docker_bin.strip():
        raise CleanupConfigError("'docker_prune.docker_bin' must be a non-empty string")

    docker_cfg = DockerPruneConfig(
        enabled=_require_bool(docker_raw, "enabled", False),
        docker_bin=docker_bin.strip(),
        until_hours=until_raw,
        prune_images=_require_bool(docker_raw, "prune_images", True),
        prune_builder=_require_bool(docker_raw, "prune_builder", True),
    )

    return CleanupConfig(
        directory_rules=tuple(dir_rules),
        ollama_partial_rules=tuple(ollama_rules),
        docker_prune=docker_cfg,
        default_dry_run=default_dry_run,
    )


def load_config_file(path: Path) -> CleanupConfig:
    """Load and validate a JSON configuration file from disk."""
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CleanupConfigError(f"Unable to read config file '{path}': {exc}") from exc

    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise CleanupConfigError(f"Invalid JSON in config file '{path}': {exc}") from exc

    return parse_config_dict(parsed)
