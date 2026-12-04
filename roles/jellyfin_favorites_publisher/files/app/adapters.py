"""Concrete HTTP (Jellyfin) and AWS SNS adapters implementing domain ports."""

from __future__ import annotations

import json
import logging
import urllib.parse
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import boto3
import httpx
from botocore.config import Config as BotocoreConfig
from botocore.exceptions import BotoCoreError, ClientError

from app.ports import (
    FavoritesSnapshot,
    JellyfinFavoritesError,
    PayloadTooLargeError,
    PublishResult,
    SnapshotPublishError,
)

logger = logging.getLogger(__name__)

EVENT_TYPE = "jellyfin.favorites.snapshot"
EVENT_SOURCE = "homelab.monolith.jellyfin"
EVENT_SCHEMA_VERSION = "1.0"
MAX_SNS_PAYLOAD_BYTES = 245_000
DEFAULT_HTTP_TIMEOUT_SECONDS = 30.0


def normalize_uuid(raw_value: object) -> str | None:
    """Return canonical lowercase UUID string, or None when input is not a valid UUID."""
    if not isinstance(raw_value, str):
        return None
    cleaned = raw_value.strip()
    if not cleaned:
        return None
    try:
        return str(UUID(cleaned)).lower()
    except ValueError:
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

    def _request_items_payload(self) -> Mapping[str, Any]:
        encoded_user_id = urllib.parse.quote(self._user_id, safe="")
        url = f"{self._base_url}/Users/{encoded_user_id}/Items"
        params = {
            "Recursive": "true",
            "Filters": "IsFavorite",
            "IncludeItemTypes": "Audio",
            "Fields": "ProviderIds",
        }
        headers = {
            "X-Emby-Token": self._api_key,
            "Accept": "application/json",
        }

        try:
            if self._external_client is not None:
                response = self._external_client.get(
                    url,
                    params=params,
                    headers=headers,
                    timeout=self._timeout_seconds,
                )
            else:
                with httpx.Client(
                    timeout=self._timeout_seconds,
                    transport=self._transport,
                ) as client:
                    response = client.get(url, params=params, headers=headers)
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

    def fetch_favorites(self) -> FavoritesSnapshot:
        """Fetch favorite audio tracks and return sorted deduplicated lowercase UUID MBIDs."""
        payload = self._request_items_payload()
        raw_items = payload.get("Items")
        if not isinstance(raw_items, list):
            raise JellyfinFavoritesError(
                "Jellyfin Items API response is missing list field 'Items'."
            )

        valid_mbids: set[str] = set()
        total_favorites = 0
        skipped_unmapped = 0

        for item in raw_items:
            if not isinstance(item, Mapping):
                continue
            total_favorites += 1
            provider_ids = item.get("ProviderIds")
            if not isinstance(provider_ids, Mapping):
                skipped_unmapped += 1
                continue
            canonical_mbid = normalize_uuid(provider_ids.get("MusicBrainzRecording"))
            if canonical_mbid is None:
                skipped_unmapped += 1
                continue
            valid_mbids.add(canonical_mbid)

        sorted_mbids = tuple(sorted(valid_mbids))
        logger.info(
            "Fetched %d Jellyfin favorite audio tracks: %d unique recording MBIDs, "
            "%d skipped due to missing or invalid MusicBrainzRecording IDs.",
            total_favorites,
            len(sorted_mbids),
            skipped_unmapped,
        )
        return FavoritesSnapshot(
            recording_mbids=sorted_mbids,
            total_jellyfin_favorites=total_favorites,
            skipped_unmapped_count=skipped_unmapped,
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
        )
