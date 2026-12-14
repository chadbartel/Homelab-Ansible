"""Centralized pytest fixtures for Homelab-Ansible unit tests."""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import boto3
import pytest
from moto import mock_aws

REPO_ROOT = Path(__file__).resolve().parents[1]
PUBLISHER_APP_ROOT = REPO_ROOT / "roles" / "jellyfin_favorites_publisher" / "files"
CACHE_CLEANUP_APP_ROOT = REPO_ROOT / "roles" / "cache_cleanup" / "files"
for _app_root in (PUBLISHER_APP_ROOT, CACHE_CLEANUP_APP_ROOT):
    if str(_app_root) not in sys.path:
        sys.path.insert(0, str(_app_root))

from cache_cleanup_app.models import DockerPruneResult  # noqa: E402

FIXED_CLEANUP_NOW_EPOCH = 1_765_700_000.0

UUID_TRACK_1 = "11111111-1111-4111-8111-111111111111"
UUID_TRACK_2 = "22222222-2222-4222-8222-222222222222"
UUID_TRACK_3 = "33333333-3333-4333-8333-333333333333"
DUMMY_JELLYFIN_API_KEY = "dummy-jellyfin-api-key-never-log"
DUMMY_JELLYFIN_USER_ID = "user-0123456789abcdef"


@pytest.fixture
def aws_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """Populate deterministic dummy AWS credentials for offline moto tests."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SECURITY_TOKEN", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    monkeypatch.setenv("AWS_REGION", "us-west-2")


@dataclass
class MockSnsContext:
    """Container holding a moto SNS topic and an SQS subscriber to capture messages."""

    sns_client: Any
    sqs_client: Any
    topic_arn: str
    queue_url: str


@pytest.fixture
def mocked_sns(aws_credentials: None) -> Iterator[MockSnsContext]:
    """Provide a moto-backed SNS topic subscribed to an SQS capture queue."""
    _ = aws_credentials
    with mock_aws():
        sns_client = boto3.client("sns", region_name="us-west-2")
        topic_arn = str(sns_client.create_topic(Name="shared-event-bus")["TopicArn"])

        sqs_client = boto3.client("sqs", region_name="us-west-2")
        queue_url = str(sqs_client.create_queue(QueueName="sns-capture")["QueueUrl"])
        queue_arn = str(
            sqs_client.get_queue_attributes(
                QueueUrl=queue_url,
                AttributeNames=["QueueArn"],
            )["Attributes"]["QueueArn"]
        )
        sns_client.subscribe(
            TopicArn=topic_arn,
            Protocol="sqs",
            Endpoint=queue_arn,
            Attributes={"RawMessageDelivery": "false"},
        )

        yield MockSnsContext(
            sns_client=sns_client,
            sqs_client=sqs_client,
            topic_arn=topic_arn,
            queue_url=queue_url,
        )


@pytest.fixture
def sample_jellyfin_items_payload() -> dict[str, Any]:
    """Sample Jellyfin Items payload with valid, duplicate, missing, and invalid MBIDs."""
    return {
        "Items": [
            {
                "Name": "Track Two",
                "Id": "jf-1",
                "Type": "Audio",
                "ProviderIds": {"MusicBrainzRecording": UUID_TRACK_2.upper()},
            },
            {
                "Name": "Track One",
                "Id": "jf-2",
                "Type": "Audio",
                "ProviderIds": {"MusicBrainzRecording": UUID_TRACK_1},
            },
            {
                "Name": "Track One Duplicate",
                "Id": "jf-3",
                "Type": "Audio",
                "ProviderIds": {"MusicBrainzRecording": f"  {UUID_TRACK_1.upper()}  "},
            },
            {
                "Name": "Unmapped Track No ProviderIds",
                "Id": "jf-4",
                "Type": "Audio",
            },
            {
                "Name": "Unmapped Track Empty ProviderIds",
                "Id": "jf-5",
                "Type": "Audio",
                "ProviderIds": {"MusicBrainzTrack": UUID_TRACK_3},
            },
            {
                "Name": "Malformed Recording MBID",
                "Id": "jf-6",
                "Type": "Audio",
                "ProviderIds": {"MusicBrainzRecording": "not-a-valid-uuid"},
            },
        ],
        "TotalRecordCount": 6,
    }


@dataclass
class FixedClockStub:
    """Deterministic ClockPort stub for cache cleanup retention tests."""

    now: float = FIXED_CLEANUP_NOW_EPOCH

    def now_epoch(self) -> float:
        return self.now


class RecordingDockerPrunerStub:
    """Mock DockerPrunerPort recording invocations without calling docker."""

    def __init__(self, *, fail_builder: bool = False) -> None:
        self.calls: list[tuple[str, int, bool]] = []
        self._fail_builder = fail_builder

    def prune_images(
        self,
        *,
        until_hours: int,
        dry_run: bool,
    ) -> DockerPruneResult:
        self.calls.append(("images", until_hours, dry_run))
        cmd = (
            "/usr/bin/docker",
            "image",
            "prune",
            "-af",
            "--filter",
            f"until={until_hours}h",
        )
        return DockerPruneResult(
            scope="images",
            command=cmd,
            executed=not dry_run,
            returncode=0,
            stdout="" if dry_run else "Total reclaimed space: 120MB",
            stderr="",
        )

    def prune_builder(
        self,
        *,
        until_hours: int,
        dry_run: bool,
    ) -> DockerPruneResult:
        self.calls.append(("builder", until_hours, dry_run))
        cmd = (
            "/usr/bin/docker",
            "builder",
            "prune",
            "-af",
            "--filter",
            f"until={until_hours}h",
        )
        rc = 1 if (self._fail_builder and not dry_run) else 0
        return DockerPruneResult(
            scope="builder",
            command=cmd,
            executed=not dry_run,
            returncode=rc,
            stdout="" if dry_run or rc != 0 else "Total: 512MB",
            stderr="permission denied" if rc != 0 else "",
        )


@dataclass
class CacheTreeFixture:
    """Realistic temporary Jellyfin and Ollama cache tree for unit tests."""

    root: Path
    transcodes_dir: Path
    temp_dir: Path
    ollama_blobs_dir: Path
    outside_secret: Path
    old_transcode: Path
    nested_old_transcode: Path
    nested_empty_dir: Path
    boundary_transcode: Path
    recent_transcode: Path
    protected_tag: Path
    protected_db: Path
    symlink_in_transcodes: Path
    old_temp_file: Path
    recent_temp_file: Path
    active_ollama_blob: Path
    old_ollama_partial: Path
    old_ollama_partial_chunk: Path
    recent_ollama_partial: Path


def _write_sized_file(path: Path, size: int, mtime: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    os.utime(path, (mtime, mtime))
    return path


@pytest.fixture
def fixed_clock() -> FixedClockStub:
    """Provide a deterministic clock fixed at FIXED_CLEANUP_NOW_EPOCH."""
    return FixedClockStub()


@pytest.fixture
def recording_docker_pruner() -> RecordingDockerPrunerStub:
    """Provide a recording DockerPrunerPort stub."""
    return RecordingDockerPrunerStub()


@pytest.fixture
def sample_cache_tree(tmp_path: Path) -> CacheTreeFixture:
    """Create a realistic Jellyfin + Ollama cache tree with mixed mtimes."""
    now = FIXED_CLEANUP_NOW_EPOCH
    hour = 3600.0

    transcodes_dir = tmp_path / "jellyfin_cache" / "transcodes"
    temp_dir = tmp_path / "jellyfin_cache" / "temp"
    ollama_blobs_dir = tmp_path / "ollama_data" / "models" / "blobs"
    outside_secret = _write_sized_file(
        tmp_path / "outside_important.txt",
        size=128,
        mtime=now - 100 * hour,
    )

    old_transcode = _write_sized_file(
        transcodes_dir / "session_old.ts",
        size=2048,
        mtime=now - 30 * hour,
    )
    nested_empty_dir = transcodes_dir / "nested_session"
    nested_old_transcode = _write_sized_file(
        nested_empty_dir / "segment_001.ts",
        size=1024,
        mtime=now - 48 * hour,
    )
    # Exactly at the 24h boundary -> must be preserved (strictly older only)
    boundary_transcode = _write_sized_file(
        transcodes_dir / "boundary_exact.ts",
        size=512,
        mtime=now - 24 * hour,
    )
    recent_transcode = _write_sized_file(
        transcodes_dir / "active_stream.ts",
        size=4096,
        mtime=now - 2 * hour,
    )
    protected_tag = _write_sized_file(
        transcodes_dir / "CACHEDIR.TAG",
        size=64,
        mtime=now - 200 * hour,
    )
    protected_db = _write_sized_file(
        transcodes_dir / "stray.sqlite3",
        size=256,
        mtime=now - 200 * hour,
    )
    symlink_in_transcodes = transcodes_dir / "escape_link.ts"
    symlink_in_transcodes.symlink_to(outside_secret)

    old_temp_file = _write_sized_file(
        temp_dir / "extract_old.tmp",
        size=1500,
        mtime=now - 96 * hour,
    )
    recent_temp_file = _write_sized_file(
        temp_dir / "extract_recent.tmp",
        size=300,
        mtime=now - 12 * hour,
    )

    active_ollama_blob = _write_sized_file(
        ollama_blobs_dir
        / "sha256-64434f2da081f912729e5c4732def7303eb5244d3fee493b9675bc4e9af52d4c",
        size=8192,
        mtime=now - 500 * hour,
    )
    old_ollama_partial = _write_sized_file(
        ollama_blobs_dir
        / "sha256-deadbeef00000000000000000000000000000000000000000000000000000000-partial",
        size=4096,
        mtime=now - 72 * hour,
    )
    old_ollama_partial_chunk = _write_sized_file(
        ollama_blobs_dir
        / "sha256-cafebabe00000000000000000000000000000000000000000000000000000000-partial-0",
        size=2048,
        mtime=now - 60 * hour,
    )
    recent_ollama_partial = _write_sized_file(
        ollama_blobs_dir
        / "sha256-feedface00000000000000000000000000000000000000000000000000000000-partial",
        size=1024,
        mtime=now - 4 * hour,
    )

    return CacheTreeFixture(
        root=tmp_path,
        transcodes_dir=transcodes_dir,
        temp_dir=temp_dir,
        ollama_blobs_dir=ollama_blobs_dir,
        outside_secret=outside_secret,
        old_transcode=old_transcode,
        nested_old_transcode=nested_old_transcode,
        nested_empty_dir=nested_empty_dir,
        boundary_transcode=boundary_transcode,
        recent_transcode=recent_transcode,
        protected_tag=protected_tag,
        protected_db=protected_db,
        symlink_in_transcodes=symlink_in_transcodes,
        old_temp_file=old_temp_file,
        recent_temp_file=recent_temp_file,
        active_ollama_blob=active_ollama_blob,
        old_ollama_partial=old_ollama_partial,
        old_ollama_partial_chunk=old_ollama_partial_chunk,
        recent_ollama_partial=recent_ollama_partial,
    )
