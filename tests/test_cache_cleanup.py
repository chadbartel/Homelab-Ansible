"""Unit tests for roles/cache_cleanup Python app and Ansible templates."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import jinja2
import pytest
import yaml
from cache_cleanup_app.adapters import (
    LocalFilesystemAdapter,
    SubprocessDockerPrunerAdapter,
    SystemClockAdapter,
)
from cache_cleanup_app.cli import main
from cache_cleanup_app.config import load_config_file, parse_config_dict
from cache_cleanup_app.models import (
    CleanupConfig,
    CleanupConfigError,
    DirectoryRule,
    DockerPruneConfig,
    OllamaPartialRule,
    UnsafeTargetError,
)
from cache_cleanup_app.ports import ClockPort, DockerPrunerPort, FilesystemPort
from cache_cleanup_app.service import (
    CacheCleanupService,
    format_bytes,
    is_ollama_partial_filename,
    is_protected_filename,
)

from tests.conftest import (
    REPO_ROOT,
    CacheTreeFixture,
    FixedClockStub,
    RecordingDockerPrunerStub,
)

ROLE_ROOT = REPO_ROOT / "roles" / "cache_cleanup"


def _render_role_template(template_name: str, context: dict[str, Any]) -> str:
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(ROLE_ROOT / "templates")),
        keep_trailing_newline=True,
    )
    env.filters["bool"] = bool
    return env.get_template(template_name).render(**context)


def _resolved_role_defaults() -> dict[str, Any]:
    raw_defaults = yaml.safe_load((ROLE_ROOT / "defaults" / "main.yml").read_text(encoding="utf-8"))
    jellyfin_root = raw_defaults["cache_cleanup_jellyfin_cache_root"]
    transcodes_dir = f"{jellyfin_root}/transcodes"
    temp_dir = f"{jellyfin_root}/temp"
    resolved = dict(raw_defaults)
    resolved["cache_cleanup_config_file"] = (
        f"{raw_defaults['cache_cleanup_config_dir']}/config.json"
    )
    resolved["cache_cleanup_jellyfin_transcodes_dir"] = transcodes_dir
    resolved["cache_cleanup_jellyfin_temp_dir"] = temp_dir
    resolved["cache_cleanup_directory_rules"] = [
        {
            "name": "jellyfin_transcodes",
            "path": transcodes_dir,
            "max_age_hours": raw_defaults["cache_cleanup_jellyfin_transcodes_max_age_hours"],
            "prune_empty_dirs": True,
            "filename_patterns": [],
        },
        {
            "name": "jellyfin_temp",
            "path": temp_dir,
            "max_age_hours": raw_defaults["cache_cleanup_jellyfin_temp_max_age_hours"],
            "prune_empty_dirs": True,
            "filename_patterns": [],
        },
    ]
    resolved["cache_cleanup_ollama_partial_rules"] = [
        {
            "name": "ollama_incomplete_pulls",
            "blobs_dir": raw_defaults["cache_cleanup_ollama_blobs_dir"],
            "max_age_hours": raw_defaults["cache_cleanup_ollama_partial_max_age_hours"],
        }
    ]
    return resolved


def test_adapters_satisfy_solid_protocols() -> None:
    assert isinstance(SystemClockAdapter(), ClockPort)
    assert isinstance(LocalFilesystemAdapter(), FilesystemPort)
    assert isinstance(SubprocessDockerPrunerAdapter(), DockerPrunerPort)


def test_dry_run_performs_zero_deletions_and_reports_exact_bytes(
    sample_cache_tree: CacheTreeFixture,
    fixed_clock: FixedClockStub,
    recording_docker_pruner: RecordingDockerPrunerStub,
) -> None:
    config = CleanupConfig(
        directory_rules=(
            DirectoryRule(
                name="jellyfin_transcodes",
                path=sample_cache_tree.transcodes_dir,
                max_age_hours=24,
            ),
            DirectoryRule(
                name="jellyfin_temp",
                path=sample_cache_tree.temp_dir,
                max_age_hours=72,
            ),
        ),
        ollama_partial_rules=(
            OllamaPartialRule(
                name="ollama_incomplete_pulls",
                blobs_dir=sample_cache_tree.ollama_blobs_dir,
                max_age_hours=48,
            ),
        ),
        docker_prune=DockerPruneConfig(enabled=True, until_hours=168),
    )

    service = CacheCleanupService(
        fs=LocalFilesystemAdapter(),
        clock=fixed_clock,
        docker_pruner=recording_docker_pruner,
    )
    summary = service.run(config, dry_run_override=True)

    assert summary.dry_run is True
    assert summary.total_errors == 0
    assert summary.total_deleted_files == 0
    assert summary.total_deleted_bytes == 0
    # 2 old transcodes (2048 + 1024) + 1 old temp (1500) + 2 old partials (4096 + 2048)
    assert summary.total_matched_files == 5
    assert summary.total_matched_bytes == 2048 + 1024 + 1500 + 4096 + 2048

    # Every single file and directory must still exist after dry-run
    for path in (
        sample_cache_tree.old_transcode,
        sample_cache_tree.nested_old_transcode,
        sample_cache_tree.nested_empty_dir,
        sample_cache_tree.boundary_transcode,
        sample_cache_tree.recent_transcode,
        sample_cache_tree.protected_tag,
        sample_cache_tree.protected_db,
        sample_cache_tree.outside_secret,
        sample_cache_tree.old_temp_file,
        sample_cache_tree.recent_temp_file,
        sample_cache_tree.active_ollama_blob,
        sample_cache_tree.old_ollama_partial,
        sample_cache_tree.old_ollama_partial_chunk,
        sample_cache_tree.recent_ollama_partial,
    ):
        assert path.exists(), f"Dry-run must never delete {path}"

    # Docker prune recorded dry_run=True and did not execute
    assert recording_docker_pruner.calls == [
        ("images", 168, True),
        ("builder", 168, True),
    ]
    assert all(not r.executed for r in summary.docker_results)


def test_live_cleanup_deletes_only_expired_ephemeral_files_and_preserves_safe_data(
    sample_cache_tree: CacheTreeFixture,
    fixed_clock: FixedClockStub,
    recording_docker_pruner: RecordingDockerPrunerStub,
) -> None:
    config = CleanupConfig(
        directory_rules=(
            DirectoryRule(
                name="jellyfin_transcodes",
                path=sample_cache_tree.transcodes_dir,
                max_age_hours=24,
            ),
            DirectoryRule(
                name="jellyfin_temp",
                path=sample_cache_tree.temp_dir,
                max_age_hours=72,
            ),
        ),
        ollama_partial_rules=(
            OllamaPartialRule(
                name="ollama_incomplete_pulls",
                blobs_dir=sample_cache_tree.ollama_blobs_dir,
                max_age_hours=48,
            ),
        ),
        docker_prune=DockerPruneConfig(enabled=True, until_hours=168),
    )

    service = CacheCleanupService(
        fs=LocalFilesystemAdapter(),
        clock=fixed_clock,
        docker_pruner=recording_docker_pruner,
    )
    summary = service.run(config, dry_run_override=False)

    assert summary.dry_run is False
    assert summary.total_errors == 0
    assert summary.total_deleted_files == 5
    assert summary.total_deleted_bytes == 2048 + 1024 + 1500 + 4096 + 2048

    # Expired ephemeral files removed + now-empty nested dir removed
    assert not sample_cache_tree.old_transcode.exists()
    assert not sample_cache_tree.nested_old_transcode.exists()
    assert not sample_cache_tree.nested_empty_dir.exists()
    assert not sample_cache_tree.old_temp_file.exists()
    assert not sample_cache_tree.old_ollama_partial.exists()
    assert not sample_cache_tree.old_ollama_partial_chunk.exists()

    # Target root directories themselves are never deleted
    assert sample_cache_tree.transcodes_dir.is_dir()
    assert sample_cache_tree.temp_dir.is_dir()
    assert sample_cache_tree.ollama_blobs_dir.is_dir()

    # Recent, exact-boundary, protected, symlink target, and active Ollama blobs preserved
    assert sample_cache_tree.boundary_transcode.exists()
    assert sample_cache_tree.recent_transcode.exists()
    assert sample_cache_tree.protected_tag.exists()
    assert sample_cache_tree.protected_db.exists()
    assert sample_cache_tree.outside_secret.exists()
    assert sample_cache_tree.symlink_in_transcodes.is_symlink()
    assert sample_cache_tree.recent_temp_file.exists()
    assert sample_cache_tree.active_ollama_blob.exists()
    assert sample_cache_tree.recent_ollama_partial.exists()

    # Per-target counters match expectations
    by_name = {t.name: t for t in summary.targets}
    assert by_name["jellyfin_transcodes"].removed_empty_dirs == 1
    assert by_name["jellyfin_transcodes"].skipped_recent_files == 2
    assert by_name["jellyfin_transcodes"].skipped_protected_files == 2
    assert by_name["ollama_incomplete_pulls"].skipped_protected_files == 1
    assert by_name["ollama_incomplete_pulls"].skipped_recent_files == 1

    # Docker prune ran both scoped commands
    assert recording_docker_pruner.calls == [
        ("images", 168, False),
        ("builder", 168, False),
    ]
    assert all(r.executed and r.returncode == 0 for r in summary.docker_results)


def test_missing_directory_is_skipped_without_error(
    tmp_path: Path,
    fixed_clock: FixedClockStub,
) -> None:
    missing_dir = tmp_path / "jellyfin_cache" / "temp"
    missing_blobs = tmp_path / "ollama" / "models" / "blobs"
    config = CleanupConfig(
        directory_rules=(
            DirectoryRule(
                name="jellyfin_temp",
                path=missing_dir,
                max_age_hours=72,
            ),
        ),
        ollama_partial_rules=(
            OllamaPartialRule(
                name="ollama_partials",
                blobs_dir=missing_blobs,
                max_age_hours=48,
            ),
        ),
    )
    service = CacheCleanupService(
        fs=LocalFilesystemAdapter(),
        clock=fixed_clock,
    )
    summary = service.run(config)
    assert summary.total_errors == 0
    assert all(not t.exists for t in summary.targets)


@pytest.mark.parametrize(
    "unsafe_path",
    [
        Path("/"),
        Path("/var/lib/docker"),
        Path("/mnt/ssd_media"),
        Path("/mnt/ollama_storage"),
        Path("/mnt/ollama_storage/trading_lab/timescaledb"),
        Path("/var/lib/docker/volumes/jellyfin-stack_jellyfin_config/_data"),
        Path("/var/lib/docker/volumes/jellyfin-stack_jellyfin_config/_data/data"),
        Path("/mnt/ollama_storage/ollama/data/models/manifests"),
        Path("relative/cache/path"),
    ],
)
def test_forbidden_or_unsafe_directory_targets_are_rejected(
    unsafe_path: Path,
    fixed_clock: FixedClockStub,
) -> None:
    config = CleanupConfig(
        directory_rules=(DirectoryRule(name="bad_rule", path=unsafe_path, max_age_hours=24),),
        ollama_partial_rules=(),
    )
    service = CacheCleanupService(
        fs=LocalFilesystemAdapter(),
        clock=fixed_clock,
    )
    with pytest.raises(UnsafeTargetError):
        service.run(config, dry_run_override=True)


def test_ollama_rule_rejects_non_blobs_directory(
    tmp_path: Path,
    fixed_clock: FixedClockStub,
) -> None:
    config = CleanupConfig(
        directory_rules=(),
        ollama_partial_rules=(
            OllamaPartialRule(
                name="wrong_dir",
                blobs_dir=tmp_path / "ollama" / "models" / "metadata",
                max_age_hours=48,
            ),
        ),
    )
    service = CacheCleanupService(
        fs=LocalFilesystemAdapter(),
        clock=fixed_clock,
    )
    with pytest.raises(UnsafeTargetError):
        service.run(config, dry_run_override=True)


def test_filename_guards_and_byte_formatting() -> None:
    assert is_ollama_partial_filename("sha256-abc123-partial") is True
    assert is_ollama_partial_filename("sha256-abc123-partial-0") is True
    assert is_ollama_partial_filename("sha256-abc123") is False
    assert is_ollama_partial_filename(".hidden-partial") is False

    assert is_protected_filename("CACHEDIR.TAG") is True
    assert is_protected_filename(".jellyfin-cache") is True
    assert is_protected_filename("jellyfin.db") is True
    assert is_protected_filename("library.db-wal") is True
    assert is_protected_filename("encoding.xml") is True
    assert is_protected_filename("segment_001.ts") is False

    assert format_bytes(512) == "512 B"
    assert format_bytes(2048) == "2.00 KiB"
    assert format_bytes(1024 * 1024 * 3) == "3.00 MiB"


def test_subprocess_docker_pruner_adapter_uses_safe_scoped_commands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = SubprocessDockerPrunerAdapter(docker_bin="/usr/bin/docker")

    # Dry-run never spawns subprocess
    dry_img = adapter.prune_images(until_hours=168, dry_run=True)
    dry_bld = adapter.prune_builder(until_hours=168, dry_run=True)
    assert dry_img.executed is False
    assert dry_img.command == (
        "/usr/bin/docker",
        "image",
        "prune",
        "-af",
        "--filter",
        "until=168h",
    )
    assert dry_bld.executed is False
    assert dry_bld.command == (
        "/usr/bin/docker",
        "builder",
        "prune",
        "-af",
        "--filter",
        "until=168h",
    )
    assert "volume" not in " ".join(dry_img.command)
    assert "volume" not in " ".join(dry_bld.command)

    # Live run passes exact command tuple to subprocess.run
    seen: list[tuple[str, ...]] = []

    def fake_run(cmd: tuple[str, ...], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(cmd)
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout="Total reclaimed space: 0B\n",
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    live_res = adapter.prune_builder(until_hours=72, dry_run=False)
    assert live_res.executed is True
    assert live_res.returncode == 0
    assert seen == [
        (
            "/usr/bin/docker",
            "builder",
            "prune",
            "-af",
            "--filter",
            "until=72h",
        )
    ]


def test_docker_prune_failure_is_counted_in_summary_errors(
    sample_cache_tree: CacheTreeFixture,
    fixed_clock: FixedClockStub,
) -> None:
    failing_pruner = RecordingDockerPrunerStub(fail_builder=True)
    config = CleanupConfig(
        directory_rules=(
            DirectoryRule(
                name="jellyfin_transcodes",
                path=sample_cache_tree.transcodes_dir,
                max_age_hours=24,
            ),
        ),
        ollama_partial_rules=(),
        docker_prune=DockerPruneConfig(enabled=True, until_hours=168),
    )
    service = CacheCleanupService(
        fs=LocalFilesystemAdapter(),
        clock=fixed_clock,
        docker_pruner=failing_pruner,
    )
    summary = service.run(config, dry_run_override=False)
    assert summary.total_errors == 1


def test_config_validation_rejects_malformed_inputs(tmp_path: Path) -> None:
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not-json", encoding="utf-8")
    with pytest.raises(CleanupConfigError):
        load_config_file(bad_json)

    with pytest.raises(CleanupConfigError):
        parse_config_dict(
            {
                "directory_rules": [
                    {
                        "name": "neg",
                        "path": "/tmp/cache",
                        "max_age_hours": -5,
                    }
                ]
            }
        )

    with pytest.raises(CleanupConfigError):
        parse_config_dict({"docker_prune": {"enabled": True, "until_hours": 0}})


def test_cli_dry_run_json_output_and_zero_deletions(
    sample_cache_tree: CacheTreeFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_path = sample_cache_tree.root / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "dry_run": False,
                "directory_rules": [
                    {
                        "name": "jellyfin_transcodes",
                        "path": str(sample_cache_tree.transcodes_dir),
                        "max_age_hours": 24,
                    }
                ],
                "ollama_partial_rules": [
                    {
                        "name": "ollama_partials",
                        "blobs_dir": str(sample_cache_tree.ollama_blobs_dir),
                        "max_age_hours": 48,
                    }
                ],
                "docker_prune": {"enabled": False},
            }
        ),
        encoding="utf-8",
    )

    rc = main(["--config", str(cfg_path), "--dry-run", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert payload["total_deleted_files"] == 0
    assert payload["total_errors"] == 0
    assert sample_cache_tree.old_transcode.exists()
    assert sample_cache_tree.old_ollama_partial.exists()


def test_cli_returns_exit_2_on_unsafe_config(tmp_path: Path) -> None:
    cfg_path = tmp_path / "unsafe.json"
    cfg_path.write_text(
        json.dumps(
            {
                "directory_rules": [
                    {
                        "name": "danger",
                        "path": "/var/lib/docker/volumes/jellyfin-stack_jellyfin_config/_data",
                        "max_age_hours": 24,
                    }
                ],
                "ollama_partial_rules": [],
            }
        ),
        encoding="utf-8",
    )
    assert main(["--config", str(cfg_path), "--dry-run"]) == 2


def test_ansible_role_templates_structure_and_main_playbook_wiring() -> None:
    defaults = _resolved_role_defaults()

    # 1. Rendered config.json is valid JSON and parses via CleanupConfig validator
    rendered_cfg = _render_role_template("config.json.j2", defaults)
    parsed_cfg = parse_config_dict(json.loads(rendered_cfg))
    assert parsed_cfg.default_dry_run is False
    assert parsed_cfg.docker_prune.enabled is False
    assert len(parsed_cfg.directory_rules) == 2
    assert parsed_cfg.directory_rules[0].path == Path(
        "/var/lib/docker/volumes/jellyfin-stack_jellyfin_cache/_data/transcodes"
    )
    assert parsed_cfg.directory_rules[0].max_age_hours == 24.0
    assert parsed_cfg.ollama_partial_rules[0].blobs_dir == Path(
        "/mnt/ollama_storage/ollama/data/models/blobs"
    )
    assert parsed_cfg.ollama_partial_rules[0].max_age_hours == 48.0

    # 2. Systemd service unit sets explicit PATH, mounts guard, journal logging, LF endings
    service_unit = _render_role_template("homelab-cache-cleanup.service.j2", defaults)
    assert "\r\n" not in service_unit
    assert "Type=oneshot" in service_unit
    assert (
        "Environment=PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
        in service_unit
    )
    assert "RequiresMountsFor=/var/lib/docker /mnt/ollama_storage" in service_unit
    assert (
        "ExecStart=/usr/local/sbin/homelab-cache-cleanup "
        "--config /etc/homelab-cache-cleanup/config.json" in service_unit
    )
    assert "StandardOutput=journal" in service_unit
    assert "StandardError=journal" in service_unit
    assert "SyslogIdentifier=homelab-cache-cleanup" in service_unit

    # 3. Systemd timer unit sets schedule and Persistent=true
    timer_unit = _render_role_template("homelab-cache-cleanup.timer.j2", defaults)
    assert "\r\n" not in timer_unit
    assert "OnCalendar=*-*-* 04:15:00" in timer_unit
    assert "RandomizedDelaySec=10m" in timer_unit
    assert "Persistent=true" in timer_unit

    # 4. Rendered launcher compiles cleanly with Python and has LF line endings
    launcher_src = _render_role_template("homelab-cache-cleanup.py.j2", defaults)
    assert "\r\n" not in launcher_src
    assert launcher_src.startswith("#!/usr/bin/python3\n")
    compile(launcher_src, "homelab-cache-cleanup", "exec")

    # 5. Role tasks use FQCNs and no shell/command tasks
    tasks = yaml.safe_load((ROLE_ROOT / "tasks" / "main.yml").read_text(encoding="utf-8"))
    assert isinstance(tasks, list) and len(tasks) >= 8
    for task in tasks:
        assert "ansible.builtin.shell" not in task
        assert "ansible.builtin.command" not in task
        assert "shell" not in task
        assert "command" not in task

    # 6. main.yml wires cache_cleanup role with cache_cleanup tag
    main_plays = yaml.safe_load((REPO_ROOT / "main.yml").read_text(encoding="utf-8"))
    bootstrap_tasks = main_plays[0]["tasks"]
    cleanup_wire = next(
        t
        for t in bootstrap_tasks
        if t.get("ansible.builtin.import_role", {}).get("name") == "cache_cleanup"
    )
    assert "cache_cleanup" in cleanup_wire["tags"]
    assert "disk_hygiene" in cleanup_wire["tags"]
