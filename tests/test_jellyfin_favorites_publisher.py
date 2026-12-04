"""Unit tests for roles/jellyfin_favorites_publisher Python app and Ansible templates."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import jinja2
import pytest
import yaml
from app.adapters import (
    EVENT_SCHEMA_VERSION,
    EVENT_SOURCE,
    EVENT_TYPE,
    MAX_SNS_PAYLOAD_BYTES,
    HttpJellyfinFavoritesAdapter,
    SnsSnapshotPublisherAdapter,
)
from app.cli import main
from app.ports import (
    FavoritesSnapshot,
    FavoriteTrack,
    JellyfinFavoritesPort,
    PayloadTooLargeError,
    SnapshotPublisherPort,
)
from app.resolver import (
    MusicBrainzMbidResolverAdapter,
    SqliteMbidCacheAdapter,
)
from app.service import FavoritesPublisherService

from tests.conftest import (
    DUMMY_JELLYFIN_API_KEY,
    DUMMY_JELLYFIN_USER_ID,
    REPO_ROOT,
    UUID_TRACK_1,
    UUID_TRACK_2,
    MockSnsContext,
)

ROLE_ROOT = REPO_ROOT / "roles" / "jellyfin_favorites_publisher"


def test_http_jellyfin_adapter_extracts_dedupes_and_counts_unmapped_tracks(
    sample_jellyfin_items_payload: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Adapter queries exact Jellyfin Items endpoint, validates/dedupes UUIDs, and logs skips."""
    captured_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        return httpx.Response(status_code=200, json=sample_jellyfin_items_payload)

    adapter = HttpJellyfinFavoritesAdapter(
        base_url="http://127.0.0.1:8096",
        user_id=DUMMY_JELLYFIN_USER_ID,
        api_key=DUMMY_JELLYFIN_API_KEY,
        transport=httpx.MockTransport(handler),
    )
    assert isinstance(adapter, JellyfinFavoritesPort)

    with caplog.at_level(logging.INFO):
        snapshot = adapter.fetch_favorites()

    assert snapshot.recording_mbids == (UUID_TRACK_1, UUID_TRACK_2)
    assert snapshot.total_jellyfin_favorites == 6
    assert snapshot.skipped_unmapped_count == 3

    assert len(captured_requests) == 1
    req = captured_requests[0]
    assert req.method == "GET"
    assert req.url.path == f"/Users/{DUMMY_JELLYFIN_USER_ID}/Items"
    assert req.url.params["Recursive"] == "true"
    assert req.url.params["Filters"] == "IsFavorite"
    assert req.url.params["IncludeItemTypes"] == "Audio"
    assert req.url.params["Fields"] == "ProviderIds"
    assert req.headers["Authorization"] == f'MediaBrowser Token="{DUMMY_JELLYFIN_API_KEY}"'
    assert "X-Emby-Token" not in req.headers
    assert "3 skipped" in caplog.text
    assert DUMMY_JELLYFIN_API_KEY not in caplog.text


def test_resolver_resolves_via_release_and_search_caches_in_sqlite_and_handles_503(
    tmp_path: Path,
) -> None:
    """Release-first + search fallback resolves tracks, retries 503, and caches across runs."""
    release_mbid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    rec_mbid_1 = "11111111-1111-4111-8111-111111111111"
    rec_mbid_2 = "22222222-2222-4222-8222-222222222222"
    rec_mbid_3 = "33333333-3333-4333-8333-333333333333"

    jf_requests: list[httpx.Request] = []

    def jf_handler(request: httpx.Request) -> httpx.Response:
        jf_requests.append(request)
        if "Ids" in request.url.params:
            return httpx.Response(
                200,
                json={
                    "Items": [
                        {
                            "Id": "alb-1",
                            "ProviderIds": {"MusicBrainzAlbum": release_mbid},
                        },
                        {
                            "Id": "alb-2",
                            "ProviderIds": {},
                        },
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "Items": [
                    {
                        "Id": "jf-track-1",
                        "Name": "Track Alpha",
                        "Artists": ["The Testers"],
                        "Album": "Alpha Album",
                        "AlbumId": "alb-1",
                        "ParentIndexNumber": 1,
                        "IndexNumber": 1,
                        "RunTimeTicks": 2_000_000_000,
                        "ProviderIds": {},
                    },
                    {
                        "Id": "jf-track-2",
                        "Name": "Track Beta (2020 Remaster)",
                        "Artists": ["The Testers"],
                        "Album": "Alpha Album",
                        "AlbumId": "alb-1",
                        "ParentIndexNumber": 1,
                        "IndexNumber": 2,
                        "RunTimeTicks": 2_400_000_000,
                        "ProviderIds": {},
                    },
                    {
                        "Id": "jf-track-3",
                        "Name": "Standalone Hit (Deluxe Edition)",
                        "Artists": ["Solo Artist"],
                        "Album": "Greatest Hits",
                        "AlbumId": "alb-2",
                        "RunTimeTicks": 1_800_000_000,
                        "ProviderIds": {},
                    },
                    {
                        "Id": "jf-track-4",
                        "Name": "Unmatched Demo Recording",
                        "Artists": ["Unknown Band"],
                        "Album": "Bootleg",
                        "AlbumId": "alb-2",
                        "ProviderIds": {},
                    },
                ]
            },
        )

    mb_calls: list[str] = []
    release_attempts = {"count": 0}

    def mb_handler(request: httpx.Request) -> httpx.Response:
        mb_calls.append(f"{request.url.path}?{request.url.query.decode()}")
        assert "HomelabJellyfinFavoritesPublisher" in request.headers["User-Agent"]

        if request.url.path == f"/ws/2/release/{release_mbid}":
            release_attempts["count"] += 1
            if release_attempts["count"] == 1:
                # Simulate transient MusicBrainz rate-limit 503 on first try
                return httpx.Response(503, headers={"Retry-After": "1"})
            return httpx.Response(
                200,
                json={
                    "id": release_mbid,
                    "media": [
                        {
                            "position": 1,
                            "tracks": [
                                {
                                    "position": 1,
                                    "title": "Track Alpha",
                                    "length": 200_000,
                                    "recording": {
                                        "id": rec_mbid_1,
                                        "title": "Track Alpha",
                                        "length": 200_000,
                                    },
                                },
                                {
                                    "position": 2,
                                    "title": "Track Beta",
                                    "length": 240_000,
                                    "recording": {
                                        "id": rec_mbid_2,
                                        "title": "Track Beta",
                                        "length": 240_000,
                                    },
                                },
                            ],
                        }
                    ],
                },
            )

        if request.url.path == "/ws/2/recording":
            query = request.url.params.get("query", "").lower()
            if "standalone hit" in query and "deluxe" not in query:
                return httpx.Response(
                    200,
                    json={
                        "recordings": [
                            {
                                "id": rec_mbid_3,
                                "score": 98,
                                "title": "Standalone Hit",
                                "length": 180_500,
                                "artist-credit": [{"name": "Solo Artist"}],
                                "releases": [{"title": "Greatest Hits"}],
                            }
                        ]
                    },
                )
            return httpx.Response(200, json={"recordings": []})

        return httpx.Response(404)

    cache_path = tmp_path / "mbid_cache.sqlite3"
    cache = SqliteMbidCacheAdapter(cache_path)
    try:
        clock = {"now": 1_700_000_000, "mono": 0.0}

        def fake_sleep(seconds: float) -> None:
            clock["mono"] += seconds

        resolver = MusicBrainzMbidResolverAdapter(
            cache=cache,
            transport=httpx.MockTransport(mb_handler),
            sleep_fn=fake_sleep,
            monotonic_fn=lambda: clock["mono"],
            now_epoch_fn=lambda: clock["now"],
            min_request_interval_seconds=0.0,
            base_backoff_seconds=0.1,
        )
        jf_adapter = HttpJellyfinFavoritesAdapter(
            base_url="http://127.0.0.1:8096",
            user_id=DUMMY_JELLYFIN_USER_ID,
            api_key=DUMMY_JELLYFIN_API_KEY,
            transport=httpx.MockTransport(jf_handler),
            mbid_resolver=resolver,
        )

        # Run 1 (cold cache): release fetched once (with 1 retry on 503) resolving 2 tracks,
        # recording search resolves track 3 (via stripped title fallback), track 4 negative-cached.
        snap1 = jf_adapter.fetch_favorites()
        assert snap1.recording_mbids == (rec_mbid_1, rec_mbid_2, rec_mbid_3)
        assert snap1.total_jellyfin_favorites == 4
        assert snap1.skipped_unmapped_count == 1
        assert snap1.resolved_from_musicbrainz_count == 3
        assert snap1.resolved_from_cache_count == 0
        assert snap1.deferred_lookup_count == 0
        assert snap1.musicbrainz_requests_count == len(mb_calls)
        assert release_attempts["count"] == 2
        assert all(
            r.headers["Authorization"] == f'MediaBrowser Token="{DUMMY_JELLYFIN_API_KEY}"'
            for r in jf_requests
        )

        # Run 2 (warm cache): 0 MusicBrainz HTTP requests; all 3 hits + 1 negative miss cached!
        mb_calls.clear()
        snap2 = jf_adapter.fetch_favorites()
        assert snap2.recording_mbids == (rec_mbid_1, rec_mbid_2, rec_mbid_3)
        assert snap2.total_jellyfin_favorites == 4
        assert snap2.skipped_unmapped_count == 1
        assert snap2.resolved_from_cache_count == 3
        assert snap2.resolved_from_musicbrainz_count == 0
        assert snap2.musicbrainz_requests_count == 0
        assert mb_calls == []
    finally:
        cache.close()


def test_resolver_does_not_negative_cache_transient_errors_or_budget_deferrals(
    tmp_path: Path,
) -> None:
    """Transient 503 errors and max_lookups_per_run deferrals must be retried on next run."""
    rec_mbid = "44444444-4444-4444-8444-444444444444"
    cache = SqliteMbidCacheAdapter(tmp_path / "cache.sqlite3")
    try:
        tracks = (
            FavoriteTrack(item_id="t1", title="Song One", artist="Artist A"),
            FavoriteTrack(item_id="t2", title="Song Two", artist="Artist B"),
        )

        # Run 1: MusicBrainz returns persistent 503 -> both deferred, NOT negative-cached
        resolver_down = MusicBrainzMbidResolverAdapter(
            cache=cache,
            transport=httpx.MockTransport(lambda _req: httpx.Response(503)),
            sleep_fn=lambda _s: None,
            min_request_interval_seconds=0.0,
            max_retries=1,
            base_backoff_seconds=0.1,
            now_epoch_fn=lambda: 1_700_000_000,
        )
        snap_down = resolver_down.resolve(tracks)
        assert snap_down.recording_mbids == ()
        assert snap_down.deferred_lookup_count == 2
        assert snap_down.skipped_unmapped_count == 2

        # Run 2: MusicBrainz recovers, budget=1 -> resolves t1, defers t2 (not negative-cached)
        def ok_handler(request: httpx.Request) -> httpx.Response:
            if "Song One" in request.url.params.get("query", ""):
                return httpx.Response(
                    200,
                    json={
                        "recordings": [
                            {
                                "id": rec_mbid,
                                "score": 100,
                                "title": "Song One",
                                "artist-credit": [{"name": "Artist A"}],
                            }
                        ]
                    },
                )
            return httpx.Response(200, json={"recordings": []})

        resolver_budget = MusicBrainzMbidResolverAdapter(
            cache=cache,
            transport=httpx.MockTransport(ok_handler),
            sleep_fn=lambda _s: None,
            min_request_interval_seconds=0.0,
            max_lookups_per_run=1,
            now_epoch_fn=lambda: 1_700_000_010,
        )
        snap_partial = resolver_budget.resolve(tracks)
        assert snap_partial.recording_mbids == (rec_mbid,)
        assert snap_partial.resolved_from_musicbrainz_count == 1
        assert snap_partial.deferred_lookup_count == 1
        assert snap_partial.musicbrainz_requests_count == 1
    finally:
        cache.close()


def test_sns_publisher_emits_exact_event_contract_and_message_attributes(
    mocked_sns: MockSnsContext,
) -> None:
    """SNS publish must emit EventEnvelope compatible with jellyfin-favorites-sync + attrs."""
    fixed_time = datetime(2026, 12, 4, 3, 15, 0, tzinfo=UTC)
    adapter = SnsSnapshotPublisherAdapter(
        topic_arn=mocked_sns.topic_arn,
        sns_client=mocked_sns.sns_client,
        id_factory=lambda: "evt-fixed-uuid-0001",
        clock=lambda: fixed_time,
    )
    assert isinstance(adapter, SnapshotPublisherPort)

    snapshot = FavoritesSnapshot(
        recording_mbids=(UUID_TRACK_1, UUID_TRACK_2),
        total_jellyfin_favorites=5,
        skipped_unmapped_count=2,
    )
    result = adapter.publish(snapshot)

    assert result.dry_run is False
    assert result.event_id == "evt-fixed-uuid-0001"
    assert result.recording_count == 2
    assert result.total_jellyfin_favorites == 5
    assert result.skipped_unmapped_count == 2
    assert result.message_id is not None
    assert 0 < result.payload_bytes < MAX_SNS_PAYLOAD_BYTES

    messages = mocked_sns.sqs_client.receive_message(
        QueueUrl=mocked_sns.queue_url,
        MaxNumberOfMessages=1,
    )["Messages"]
    assert len(messages) == 1

    sns_wrapper = json.loads(messages[0]["Body"])
    attrs = sns_wrapper["MessageAttributes"]
    assert attrs["event_type"]["Type"] == "String"
    assert attrs["event_type"]["Value"] == EVENT_TYPE
    assert attrs["source"]["Value"] == EVENT_SOURCE
    assert attrs["schema_version"]["Value"] == EVENT_SCHEMA_VERSION

    envelope = json.loads(sns_wrapper["Message"])
    assert envelope == {
        "event_id": "evt-fixed-uuid-0001",
        "timestamp": "2026-12-04T03:15:00Z",
        "source": EVENT_SOURCE,
        "event_type": EVENT_TYPE,
        "schema_version": EVENT_SCHEMA_VERSION,
        "data": {
            "recording_mbids": [UUID_TRACK_1, UUID_TRACK_2],
            "total_jellyfin_favorites": 5,
            "skipped_unmapped_count": 2,
        },
    }


def test_oversized_payload_fails_fast_before_calling_sns(
    mocked_sns: MockSnsContext,
) -> None:
    """Payloads exceeding 245,000 bytes must raise PayloadTooLargeError before SNS publish."""
    adapter = SnsSnapshotPublisherAdapter(
        topic_arn=mocked_sns.topic_arn,
        sns_client=mocked_sns.sns_client,
    )
    # 7,000 UUIDs * ~39 bytes > 270,000 bytes (> 245,000 byte safety limit).
    huge_mbids = tuple(str(UUID(int=i + 1)) for i in range(7000))
    oversized_snapshot = FavoritesSnapshot(
        recording_mbids=huge_mbids,
        total_jellyfin_favorites=len(huge_mbids),
        skipped_unmapped_count=0,
    )

    with pytest.raises(PayloadTooLargeError, match="exceeds safety limit"):
        adapter.publish(oversized_snapshot)

    received = mocked_sns.sqs_client.receive_message(
        QueueUrl=mocked_sns.queue_url,
        MaxNumberOfMessages=1,
    )
    assert received.get("Messages", []) == []


def test_cli_dry_run_skips_sns_publish_and_prints_summary(
    sample_jellyfin_items_payload: dict[str, Any],
    mocked_sns: MockSnsContext,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--dry-run must query Jellyfin, validate payload size, print counts, and skip SNS."""

    def handler(request: httpx.Request) -> httpx.Response:
        _ = request
        return httpx.Response(status_code=200, json=sample_jellyfin_items_payload)

    jellyfin_adapter = HttpJellyfinFavoritesAdapter(
        base_url="http://127.0.0.1:8096",
        user_id=DUMMY_JELLYFIN_USER_ID,
        api_key=DUMMY_JELLYFIN_API_KEY,
        transport=httpx.MockTransport(handler),
    )
    sns_adapter = SnsSnapshotPublisherAdapter(
        topic_arn=mocked_sns.topic_arn,
        sns_client=mocked_sns.sns_client,
    )
    service = FavoritesPublisherService(
        jellyfin_port=jellyfin_adapter,
        publisher_port=sns_adapter,
    )

    exit_code = main(["--dry-run"], service=service)
    captured = capsys.readouterr()

    assert exit_code == 0
    assert captured.err == ""
    summary = json.loads(captured.out)
    assert summary["dry_run"] is True
    assert summary["message_id"] is None
    assert summary["recording_count"] == 2
    assert summary["total_jellyfin_favorites"] == 6
    assert summary["skipped_unmapped_count"] == 3
    assert summary["payload_bytes"] > 0

    received = mocked_sns.sqs_client.receive_message(
        QueueUrl=mocked_sns.queue_url,
        MaxNumberOfMessages=1,
    )
    assert received.get("Messages", []) == []


def test_ansible_role_templates_and_security_guardrails() -> None:
    """Verify single-source env paths, fail-fast vault assert, systemd hardening, and tagging."""
    defaults = yaml.safe_load((ROLE_ROOT / "defaults" / "main.yml").read_text(encoding="utf-8"))
    assert defaults["jellyfin_favorites_install_dir"] == "/opt/jellyfin-favorites-publisher"
    assert defaults["jellyfin_favorites_env_dir"] == "/etc/jellyfin-favorites-publisher"
    assert defaults["jellyfin_favorites_env_file"] == "{{ jellyfin_favorites_env_dir }}/env"
    assert defaults["jellyfin_favorites_state_dir"] == "/var/lib/jellyfin-favorites-publisher"
    assert (
        defaults["jellyfin_favorites_mbid_cache_path"]
        == "{{ jellyfin_favorites_state_dir }}/mbid_cache.sqlite3"
    )
    assert defaults["jellyfin_favorites_mbid_resolver_enabled"] is True
    assert defaults["jellyfin_favorites_mbid_max_lookups_per_run"] == 150
    assert defaults["jellyfin_favorites_base_url"] == "http://127.0.0.1:8096"
    assert defaults["jellyfin_favorites_aws_region"] == "us-west-2"
    assert defaults["jellyfin_favorites_schedule"] == "*-*-* 03:15:00"
    assert defaults["jellyfin_favorites_randomized_delay"] == "5m"

    resolved_defaults = {
        **defaults,
        "jellyfin_favorites_env_file": f"{defaults['jellyfin_favorites_env_dir']}/env",
        "jellyfin_favorites_mbid_cache_path": (
            f"{defaults['jellyfin_favorites_state_dir']}/mbid_cache.sqlite3"
        ),
    }

    def render(template_name: str, ctx: dict[str, Any]) -> str:
        env = jinja2.Environment(
            loader=jinja2.FileSystemLoader(str(ROLE_ROOT / "templates")),
            keep_trailing_newline=True,
        )
        env.filters["bool"] = bool
        return env.get_template(template_name).render(**ctx)

    service_template_raw = (
        ROLE_ROOT / "templates" / "jellyfin-favorites-publisher.service.j2"
    ).read_text(encoding="utf-8")
    assert "EnvironmentFile={{ jellyfin_favorites_env_file }}" in service_template_raw

    service_unit = render("jellyfin-favorites-publisher.service.j2", resolved_defaults)
    assert "Type=oneshot" in service_unit
    assert "User=jellyfin-sync" in service_unit
    assert "EnvironmentFile=/etc/jellyfin-favorites-publisher/env" in service_unit
    assert "StateDirectory=jellyfin-favorites-publisher" in service_unit
    assert "StateDirectoryMode=0750" in service_unit
    assert "TimeoutStartSec=30min" in service_unit
    assert "NoNewPrivileges=yes" in service_unit
    assert "PrivateTmp=yes" in service_unit
    assert "ProtectSystem=strict" in service_unit

    timer_unit = render("jellyfin-favorites-publisher.timer.j2", resolved_defaults)
    assert "OnCalendar=*-*-* 03:15:00" in timer_unit
    assert "RandomizedDelaySec=5m" in timer_unit
    assert "Persistent=true" in timer_unit

    env_ctx = {
        **resolved_defaults,
        "vault_jellyfin_api_key": "dummy-key",
        "vault_jellyfin_user_id": "dummy-user",
        "vault_homelab_sns_topic_arn": "arn:aws:sns:us-west-2:111122223333:shared-event-bus",
        "vault_homelab_sns_aws_access_key_id": "AKIATEST",
        "vault_homelab_sns_aws_secret_access_key": "SECRET",
    }
    rendered_env = render("env.j2", env_ctx)
    assert "JELLYFIN_BASE_URL=http://127.0.0.1:8096" in rendered_env
    assert "SNS_TOPIC_ARN=arn:aws:sns:us-west-2:111122223333:shared-event-bus" in rendered_env
    assert "MBID_CACHE_PATH=/var/lib/jellyfin-favorites-publisher/mbid_cache.sqlite3" in rendered_env
    assert "MBID_RESOLVER_ENABLED=true" in rendered_env
    assert 'MUSICBRAINZ_USER_AGENT="' in rendered_env

    tasks = yaml.safe_load((ROLE_ROOT / "tasks" / "main.yml").read_text(encoding="utf-8"))

    # First two tasks must fail fast on missing vault keys before modifying host state.
    detect_task = tasks[0]
    assert "detect missing Ansible Vault variable names" in detect_task["name"]
    assert detect_task["no_log"] is True

    assert_task = tasks[1]
    assert "ansible.builtin.assert" in assert_task
    assert assert_task["ansible.builtin.assert"]["quiet"] is True
    assert assert_task.get("no_log") is not True
    assert "jellyfin_favorites_missing_vault_vars" in assert_task["ansible.builtin.assert"][
        "fail_msg"
    ]

    # Env directory created with 0750 root:jellyfin-sync before templating env file.
    dir_task = next(
        t for t in tasks if "ansible.builtin.file" in t and "loop" in t
    )
    assert "{{ jellyfin_favorites_env_dir }}" in dir_task["loop"]
    assert dir_task["ansible.builtin.file"]["mode"] == "0750"
    assert dir_task["ansible.builtin.file"]["owner"] == "root"

    state_dir_task = next(
        t
        for t in tasks
        if t.get("ansible.builtin.file", {}).get("path") == "{{ jellyfin_favorites_state_dir }}"
    )
    assert state_dir_task["ansible.builtin.file"]["owner"] == "{{ jellyfin_favorites_system_user }}"
    assert state_dir_task["ansible.builtin.file"]["mode"] == "0750"

    copy_modules_task = next(
        t for t in tasks if "SOLID Python publisher application modules" in t["name"]
    )
    assert "resolver.py" in copy_modules_task["loop"]

    # Env file template uses single-source path, 0640, no_log=True, and NO silent when: skip.
    env_task = next(t for t in tasks if t.get("ansible.builtin.template", {}).get("src") == "env.j2")
    assert env_task["no_log"] is True
    assert env_task["ansible.builtin.template"]["dest"] == "{{ jellyfin_favorites_env_file }}"
    assert env_task["ansible.builtin.template"]["owner"] == "root"
    assert env_task["ansible.builtin.template"]["mode"] == "0640"
    assert "when" not in env_task

    timer_task = next(
        t
        for t in tasks
        if t.get("ansible.builtin.systemd_service", {}).get("name")
        == "jellyfin-favorites-publisher.timer"
    )
    assert "when" not in timer_task

    # Evaluate the exact missing-var Jinja expression across missing, fallback, and complete cases.
    jinja_env = jinja2.Environment()
    missing_expr = detect_task["ansible.builtin.set_fact"]["jellyfin_favorites_missing_vault_vars"]
    effective_key_expr = detect_task["ansible.builtin.set_fact"][
        "jellyfin_favorites_effective_api_key"
    ]

    # Case 1: Only vault_jellyfin_api_token present -> API key resolved, remaining 4 reported.
    rendered_missing = jinja_env.from_string(missing_expr).render(
        vault_jellyfin_api_token="existing-token-secret",
    )
    assert "existing-token-secret" not in rendered_missing
    assert "vault_jellyfin_api_key" not in rendered_missing
    assert "vault_jellyfin_user_id" in rendered_missing
    assert "vault_homelab_sns_topic_arn" in rendered_missing
    assert "vault_homelab_sns_aws_access_key_id" in rendered_missing
    assert "vault_homelab_sns_aws_secret_access_key" in rendered_missing
    assert (
        jinja_env.from_string(effective_key_expr)
        .render(vault_jellyfin_api_token="existing-token-secret")
        .strip()
        == "existing-token-secret"
    )

    # Case 2: All 5 vault keys present -> empty missing list.
    rendered_complete = jinja_env.from_string(missing_expr).render(**env_ctx)
    assert rendered_complete.strip() == "[]"

    assert Path(ROLE_ROOT / "files" / "requirements.txt").is_file()

    # Verify main.yml parses cleanly and statically imports jellyfin_favorites_publisher with tag.
    main_plays = yaml.safe_load((REPO_ROOT / "main.yml").read_text(encoding="utf-8"))
    deploy_play = main_plays[1]
    assert deploy_play["hosts"] == "monolith"
    publisher_task = next(
        t
        for t in deploy_play["tasks"]
        if t.get("ansible.builtin.import_role", {}).get("name") == "jellyfin_favorites_publisher"
    )
    assert "jellyfin-favorites-publisher" in publisher_task["tags"]
