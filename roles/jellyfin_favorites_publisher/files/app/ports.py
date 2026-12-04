"""Domain ports (Protocol interfaces), value objects, and exceptions."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable


class JellyfinFavoritesError(RuntimeError):
    """Raised when querying or parsing favorite tracks from local Jellyfin fails."""


class PayloadTooLargeError(ValueError):
    """Raised when the serialized SNS event envelope exceeds the safe byte limit."""


class SnapshotPublishError(RuntimeError):
    """Raised when publishing a snapshot event to AWS SNS fails."""


@dataclass(frozen=True, slots=True)
class FavoriteTrack:
    """Normalized Jellyfin favorite audio item with optional album release context."""

    item_id: str
    title: str
    artist: str
    album: str | None = None
    album_id: str | None = None
    album_release_mbid: str | None = None
    disc_number: int | None = None
    track_number: int | None = None
    duration_ms: int | None = None
    direct_recording_mbid: str | None = None


@dataclass(frozen=True, slots=True)
class ReleaseTrackEntry:
    """Single track entry extracted from a MusicBrainz release tracklist."""

    disc_number: int
    track_number: int
    title: str
    recording_mbid: str
    duration_ms: int | None = None


@dataclass(frozen=True, slots=True)
class FavoritesSnapshot:
    """Validated snapshot of Jellyfin favorite audio recording MBIDs."""

    recording_mbids: tuple[str, ...]
    total_jellyfin_favorites: int
    skipped_unmapped_count: int
    resolved_from_tag_count: int = 0
    resolved_from_cache_count: int = 0
    resolved_from_musicbrainz_count: int = 0
    musicbrainz_requests_count: int = 0
    deferred_lookup_count: int = 0


@dataclass(frozen=True, slots=True)
class PublishResult:
    """Non-sensitive execution summary returned by FavoritesPublisherService."""

    event_id: str
    payload_bytes: int
    recording_count: int
    total_jellyfin_favorites: int
    skipped_unmapped_count: int
    message_id: str | None
    dry_run: bool
    resolved_from_tag_count: int = 0
    resolved_from_cache_count: int = 0
    resolved_from_musicbrainz_count: int = 0
    musicbrainz_requests_count: int = 0
    deferred_lookup_count: int = 0


@runtime_checkable
class MbidCachePort(Protocol):
    """Persistent cache port for MusicBrainz recording and release resolutions."""

    def get_track_resolution(
        self,
        fingerprint: str,
        *,
        now_epoch: int,
        negative_ttl_seconds: int,
    ) -> tuple[bool, str | None]:
        """Return ``(cache_hit, recording_mbid_or_none)`` for a track fingerprint."""
        ...

    def put_track_resolution(
        self,
        fingerprint: str,
        recording_mbid: str | None,
        source: str,
        *,
        now_epoch: int,
    ) -> None:
        """Persist a resolved recording MBID (or negative miss) for a track fingerprint."""
        ...

    def get_release_tracks(
        self,
        release_mbid: str,
        *,
        now_epoch: int,
        negative_ttl_seconds: int,
    ) -> tuple[bool, tuple[ReleaseTrackEntry, ...] | None]:
        """Return ``(cache_hit, release_tracks_or_none)`` for a MusicBrainz release MBID."""
        ...

    def put_release_tracks(
        self,
        release_mbid: str,
        tracks: tuple[ReleaseTrackEntry, ...] | None,
        *,
        now_epoch: int,
    ) -> None:
        """Persist a parsed MusicBrainz release tracklist (or negative miss)."""
        ...


@runtime_checkable
class RecordingMbidResolverPort(Protocol):
    """Port for resolving Jellyfin favorite audio tracks into canonical recording MBIDs."""

    def resolve(self, tracks: Sequence[FavoriteTrack]) -> FavoritesSnapshot:
        """Resolve favorite tracks into a deduplicated FavoritesSnapshot."""
        ...


@runtime_checkable
class JellyfinFavoritesPort(Protocol):
    """Port for fetching favorite audio track recording MBIDs from Jellyfin."""

    def fetch_favorites(self) -> FavoritesSnapshot:
        """Query Jellyfin for favorite audio tracks and return validated MBIDs."""
        ...


@runtime_checkable
class SnapshotPublisherPort(Protocol):
    """Port for building, validating, and publishing snapshot events to AWS SNS."""

    def build_envelope(self, snapshot: FavoritesSnapshot) -> tuple[dict[str, Any], bytes]:
        """Build the shared-event-bus envelope and validate serialized UTF-8 byte size."""
        ...

    def publish(self, snapshot: FavoritesSnapshot) -> PublishResult:
        """Build, validate, and publish the snapshot event to AWS SNS."""
        ...
