"""Application service coordinating Jellyfin favorites retrieval and SNS publishing."""

from __future__ import annotations

from app.ports import JellyfinFavoritesPort, PublishResult, SnapshotPublisherPort


class FavoritesPublisherService:
    """SOLID orchestrator querying local Jellyfin and publishing snapshots outbound to SNS."""

    def __init__(
        self,
        *,
        jellyfin_port: JellyfinFavoritesPort,
        publisher_port: SnapshotPublisherPort,
    ) -> None:
        self._jellyfin_port = jellyfin_port
        self._publisher_port = publisher_port

    def run(self, *, dry_run: bool = False) -> PublishResult:
        """Fetch Jellyfin favorites, validate payload size, and publish unless dry_run=True."""
        snapshot = self._jellyfin_port.fetch_favorites()
        if dry_run:
            envelope, encoded = self._publisher_port.build_envelope(snapshot)
            return PublishResult(
                event_id=str(envelope["event_id"]),
                payload_bytes=len(encoded),
                recording_count=len(snapshot.recording_mbids),
                total_jellyfin_favorites=snapshot.total_jellyfin_favorites,
                skipped_unmapped_count=snapshot.skipped_unmapped_count,
                message_id=None,
                dry_run=True,
            )
        return self._publisher_port.publish(snapshot)
