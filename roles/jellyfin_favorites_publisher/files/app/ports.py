"""Domain ports (Protocol interfaces), value objects, and exceptions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable


class JellyfinFavoritesError(RuntimeError):
    """Raised when querying or parsing favorite tracks from local Jellyfin fails."""


class PayloadTooLargeError(ValueError):
    """Raised when the serialized SNS event envelope exceeds the safe byte limit."""


class SnapshotPublishError(RuntimeError):
    """Raised when publishing a snapshot event to AWS SNS fails."""


@dataclass(frozen=True, slots=True)
class FavoritesSnapshot:
    """Validated snapshot of Jellyfin favorite audio recording MBIDs."""

    recording_mbids: tuple[str, ...]
    total_jellyfin_favorites: int
    skipped_unmapped_count: int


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
