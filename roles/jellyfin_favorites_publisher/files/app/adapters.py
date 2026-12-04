"""Concrete HTTP (Jellyfin) and AWS SNS adapters implementing domain ports."""

from __future__ import annotations

import json
import logging
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import boto3
import httpx
from botocore.config import Config as BotocoreConfig
from botocore.exceptions import BotoCoreError, ClientError

from app.ports import (
    FavoritesSnapshot,
    FavoriteTrack,
    JellyfinFavoritesError,
    PayloadTooLargeError,
    PublishResult,
    RecordingMbidResolverPort,
    SnapshotPublishError,
)
from app.resolver import normalize_uuid

logger = logging.getLogger(__name__)

EVENT_TYPE = "jellyfin.favorites.snapshot"
EVENT_SOURCE = "homelab.monolith.jellyfin"
EVENT_SCHEMA_VERSION = "1.0"
MAX_SNS_PAYLOAD_BYTES = 245_000
DEFAULT_HTTP_TIMEOUT_SECONDS = 30.0
ALBUM_BATCH_SIZE = 100
TICKS_PER_MILLISECOND = 10_000


def _extract_primary_artist(item: Mapping[str, Any]) -> str:
    artists = item.get("Artists")
    if isinstance(artists, list):
        for entry in artists:
            if isinstance(entry, str) and entry.strip():
                return entry.strip()
    album_artist = item.get("AlbumArtist")
    if isinstance(album_artist, str) and album_artist.strip():
        return album_artist.strip()
    return ""


def _positive_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


class HttpJellyfinFavoritesAdapter:
    """Queries local Jellyfin HTTP API for favorite audio tracks with MusicBrainz IDs."""

    def __init__(
        self,
        *,
        base_url: str,
        user_id: str,
        api_key: str,
        timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
        http_client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
        mbid_resolver: RecordingMbidResolverPort | None = None,
    ) -> None:
        cleaned_base = base_url.strip().rstrip("/")
        cleaned_user = user_id.strip()
        cleaned_key = api_key.strip()
        if not cleaned_base:
            raise ValueError("base_url must be a non-empty Jellyfin URL.")
        if not cleaned_user:
            raise ValueError("user_id must be a non-empty Jellyfin user ID.")
        if not cleaned_key:
            raise ValueError("api_key must be a non-empty Jellyfin API key.")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive.")

        self._base_url = cleaned_base
        self._user_id = cleaned_user
        self._api_key = cleaned_key
        self._timeout_seconds = timeout_seconds
        self._external_client = http_client
        self._transport = transport
        self._mbid_resolver = mbid_resolver

    def _auth_headers(self) -> dict[str, str]:
        return {
            "Authorization": f'MediaBrowser Token="{self._api_key}"',
            "Accept": "application/json",
        }

    def _items_url(self) -> str:
        encoded_user_id = urllib.parse.quote(self._user_id, safe="")
        return f"{self._base_url}/Users/{encoded_user_id}/Items"

    def _get_json(
        self,
        client: httpx.Client,
        *,
        params: Mapping[str, str],
    ) -> Mapping[str, Any]:
        url = self._items_url()
        headers = self._auth_headers()
        try:
            response = client.get(
                url,
                params=params,
                headers=headers,
                timeout=self._timeout_seconds,
            )
        except httpx.HTTPError as exc:
            raise JellyfinFavoritesError(
                f"Failed to connect to local Jellyfin API at {self._base_url}."
            ) from exc

        if response.status_code != 200:
            raise JellyfinFavoritesError(
                f"Jellyfin Items API returned HTTP {response.status_code}."
            )

        try:
            decoded: Any = response.json()
        except ValueError as exc:
            raise JellyfinFavoritesError(
                "Malformed JSON returned by Jellyfin Items API."
            ) from exc

        if not isinstance(decoded, Mapping):
            raise JellyfinFavoritesError(
                "Unexpected non-object JSON payload from Jellyfin Items API."
            )
        return decoded

    def _fetch_album_release_mbids(
        self,
        client: httpx.Client,
        album_ids: Sequence[str],
    ) -> dict[str, str]:
        """Batch-fetch Jellyfin MusicAlbum ProviderIds to get MusicBrainzAlbum release MBIDs."""
        release_mbids: dict[str, str] = {}
        unique_ids = sorted(set(album_ids))
        for start in range(0, len(unique_ids), ALBUM_BATCH_SIZE):
            batch = unique_ids[start : start + ALBUM_BATCH_SIZE]
            try:
                payload = self._get_json(
                    client,
                    params={
                        "Ids": ",".join(batch),
                        "Fields": "ProviderIds",
                    },
                )
            except JellyfinFavoritesError as exc:
                logger.warning(
                    "Unable to fetch album ProviderIds batch (%d albums): %s",
                    len(batch),
                    exc,
                )
                continue
            raw_albums = payload.get("Items")
            if not isinstance(raw_albums, list):
                continue
            for album in raw_albums:
                if not isinstance(album, Mapping):
                    continue
                album_id = str(album.get("Id") or "").strip()
                provider_ids = album.get("ProviderIds")
                if not album_id or not isinstance(provider_ids, Mapping):
                    continue
                mb_album = normalize_uuid(provider_ids.get("MusicBrainzAlbum"))
                if mb_album is not None:
                    release_mbids[album_id] = mb_album
        return release_mbids

    def _parse_tracks(
        self,
        raw_items: Sequence[Any],
        album_release_mbids: Mapping[str, str],
    ) -> tuple[FavoriteTrack, ...]:
        tracks: list[FavoriteTrack] = []
        for item in raw_items:
            if not isinstance(item, Mapping):
                continue
            provider_ids = item.get("ProviderIds")
            direct_mbid = (
                normalize_uuid(provider_ids.get("MusicBrainzRecording"))
                if isinstance(provider_ids, Mapping)
                else None
            )
            album_id = str(item.get("AlbumId") or "").strip() or None
            raw_ticks = item.get("RunTimeTicks")
            duration_ms = (
                int(raw_ticks // TICKS_PER_MILLISECOND)
                if isinstance(raw_ticks, int)
                and not isinstance(raw_ticks, bool)
                and raw_ticks > 0
                else None
            )
            tracks.append(
                FavoriteTrack(
                    item_id=str(item.get("Id") or "").strip(),
                    title=str(item.get("Name") or "").strip(),
                    artist=_extract_primary_artist(item),
                    album=str(item.get("Album") or "").strip() or None,
                    album_id=album_id,
                    album_release_mbid=album_release_mbids.get(album_id) if album_id else None,
                    disc_number=_positive_int(item.get("ParentIndexNumber")),
                    track_number=_positive_int(item.get("IndexNumber")),
                    duration_ms=duration_ms,
                    direct_recording_mbid=direct_mbid,
                )
            )
        return tuple(tracks)

    def fetch_favorite_tracks(self) -> tuple[FavoriteTrack, ...]:
        """Fetch favorite audio tracks and enrich unmapped tracks with album release MBIDs."""
        params = {
            "Recursive": "true",
            "Filters": "IsFavorite",
            "IncludeItemTypes": "Audio",
            "Fields": "ProviderIds",
        }

        def _query_with_client(client: httpx.Client) -> tuple[FavoriteTrack, ...]:
            payload = self._get_json(client, params=params)
            raw_items = payload.get("Items")
            if not isinstance(raw_items, list):
                raise JellyfinFavoritesError(
                    "Jellyfin Items API response is missing list field 'Items'."
                )

            album_release_mbids: dict[str, str] = {}
            if self._mbid_resolver is not None:
                unmapped_album_ids: list[str] = []
                for item in raw_items:
                    if not isinstance(item, Mapping):
                        continue
                    provider_ids = item.get("ProviderIds")
                    direct_mbid = (
                        normalize_uuid(provider_ids.get("MusicBrainzRecording"))
                        if isinstance(provider_ids, Mapping)
                        else None
                    )
                    album_id = str(item.get("AlbumId") or "").strip()
                    if direct_mbid is None and album_id:
                        unmapped_album_ids.append(album_id)
                if unmapped_album_ids:
                    album_release_mbids = self._fetch_album_release_mbids(
                        client,
                        unmapped_album_ids,
                    )

            return self._parse_tracks(raw_items, album_release_mbids)

        if self._external_client is not None:
            return _query_with_client(self._external_client)
        with httpx.Client(
            timeout=self._timeout_seconds,
            transport=self._transport,
        ) as client:
            return _query_with_client(client)

    def fetch_favorites(self) -> FavoritesSnapshot:
        """Fetch favorite audio tracks and return sorted deduplicated lowercase UUID MBIDs."""
        tracks = self.fetch_favorite_tracks()
        if self._mbid_resolver is not None:
            return self._mbid_resolver.resolve(tracks)

        valid_mbids: set[str] = set()
        resolved_from_tag = 0
        skipped_unmapped = 0
        for track in tracks:
            if track.direct_recording_mbid is not None:
                valid_mbids.add(track.direct_recording_mbid)
                resolved_from_tag += 1
            else:
                skipped_unmapped += 1

        sorted_mbids = tuple(sorted(valid_mbids))
        logger.info(
            "Fetched %d Jellyfin favorite audio tracks: %d unique recording MBIDs, "
            "%d skipped due to missing or invalid MusicBrainzRecording IDs.",
            len(tracks),
            len(sorted_mbids),
            skipped_unmapped,
        )
        return FavoritesSnapshot(
            recording_mbids=sorted_mbids,
            total_jellyfin_favorites=len(tracks),
            skipped_unmapped_count=skipped_unmapped,
            resolved_from_tag_count=resolved_from_tag,
        )


class SnsSnapshotPublisherAdapter:
    """Publishes validated shared-event-bus snapshots to AWS SNS with MessageAttributes."""

    def __init__(
        self,
        *,
        topic_arn: str,
        region_name: str = "us-west-2",
        source: str = EVENT_SOURCE,
        event_type: str = EVENT_TYPE,
        schema_version: str = EVENT_SCHEMA_VERSION,
        max_payload_bytes: int = MAX_SNS_PAYLOAD_BYTES,
        sns_client: Any | None = None,
        id_factory: Callable[[], str] = lambda: str(uuid4()),
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        cleaned_arn = topic_arn.strip()
        if not cleaned_arn:
            raise ValueError("topic_arn must be a non-empty SNS topic ARN.")
        if max_payload_bytes < 1:
            raise ValueError("max_payload_bytes must be positive.")

        self._topic_arn = cleaned_arn
        self._region_name = region_name.strip() or "us-west-2"
        self._source = source.strip() or EVENT_SOURCE
        self._event_type = event_type.strip() or EVENT_TYPE
        self._schema_version = schema_version.strip() or EVENT_SCHEMA_VERSION
        self._max_payload_bytes = max_payload_bytes
        self._sns_client = sns_client
        self._id_factory = id_factory
        self._clock = clock

    def _client(self) -> Any:
        if self._sns_client is None:
            self._sns_client = boto3.client(
                "sns",
                region_name=self._region_name,
                config=BotocoreConfig(
                    retries={"max_attempts": 3, "mode": "standard"},
                    connect_timeout=5,
                    read_timeout=15,
                ),
            )
        return self._sns_client

    def build_envelope(self, snapshot: FavoritesSnapshot) -> tuple[dict[str, Any], bytes]:
        """Build the shared-event-bus EventEnvelope and enforce the 245 KB SNS size ceiling.

        Matches ``jellyfin-favorites-sync`` and ``aws-shared-infra/docs/EVENT_CONTRACT.md``:
        top-level ``event_id``, ``timestamp``, ``source``, ``event_type``, ``schema_version``,
        and ``data``.
        """
        timestamp = self._clock().astimezone(UTC).isoformat().replace("+00:00", "Z")
        envelope: dict[str, Any] = {
            "event_id": self._id_factory(),
            "timestamp": timestamp,
            "source": self._source,
            "event_type": self._event_type,
            "schema_version": self._schema_version,
            "data": {
                "recording_mbids": list(snapshot.recording_mbids),
                "total_jellyfin_favorites": snapshot.total_jellyfin_favorites,
                "skipped_unmapped_count": snapshot.skipped_unmapped_count,
            },
        }
        encoded = json.dumps(envelope, separators=(",", ":")).encode("utf-8")
        if len(encoded) >= self._max_payload_bytes:
            raise PayloadTooLargeError(
                f"Serialized SNS payload size ({len(encoded)} bytes) exceeds safety limit "
                f"of {self._max_payload_bytes} bytes."
            )
        return envelope, encoded

    def publish(self, snapshot: FavoritesSnapshot) -> PublishResult:
        """Build, size-check, and publish the favorites snapshot to shared-event-bus."""
        envelope, encoded = self.build_envelope(snapshot)
        message_attributes: dict[str, dict[str, str]] = {
            "event_type": {"DataType": "String", "StringValue": self._event_type},
            "source": {"DataType": "String", "StringValue": self._source},
            "schema_version": {"DataType": "String", "StringValue": self._schema_version},
        }

        try:
            response: dict[str, Any] = self._client().publish(
                TopicArn=self._topic_arn,
                Message=encoded.decode("utf-8"),
                MessageAttributes=message_attributes,
            )
            message_id = str(response["MessageId"])
        except (ClientError, BotoCoreError, KeyError) as exc:
            raise SnapshotPublishError(
                f"Failed to publish '{self._event_type}' snapshot to SNS."
            ) from exc

        return PublishResult(
            event_id=str(envelope["event_id"]),
            payload_bytes=len(encoded),
            recording_count=len(snapshot.recording_mbids),
            total_jellyfin_favorites=snapshot.total_jellyfin_favorites,
            skipped_unmapped_count=snapshot.skipped_unmapped_count,
            message_id=message_id,
            dry_run=False,
            resolved_from_tag_count=snapshot.resolved_from_tag_count,
            resolved_from_cache_count=snapshot.resolved_from_cache_count,
            resolved_from_musicbrainz_count=snapshot.resolved_from_musicbrainz_count,
            musicbrainz_requests_count=snapshot.musicbrainz_requests_count,
            deferred_lookup_count=snapshot.deferred_lookup_count,
        )
