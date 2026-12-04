"""Durable SQLite-cached MusicBrainz recording MBID resolver."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import time
import unicodedata
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx

from app.ports import (
    FavoritesSnapshot,
    FavoriteTrack,
    MbidCachePort,
    ReleaseTrackEntry,
)

logger = logging.getLogger(__name__)

CACHE_SCHEMA_VERSION = "v1"
DEFAULT_MUSICBRAINZ_BASE_URL = "https://musicbrainz.org/ws/2"
DEFAULT_MUSICBRAINZ_USER_AGENT = (
    "HomelabJellyfinFavoritesPublisher/1.0 (https://github.com/chadbartel/Homelab-Ansible)"
)
DEFAULT_MIN_REQUEST_INTERVAL_SECONDS = 1.25
DEFAULT_NEGATIVE_TTL_SECONDS = 30 * 86400
DEFAULT_MAX_LOOKUPS_PER_RUN = 150
DEFAULT_TIMEOUT_SECONDS = 20.0
DEFAULT_MAX_RETRIES = 4
DEFAULT_BASE_BACKOFF_SECONDS = 2.0
DURATION_TOLERANCE_MS = 5_000
MIN_RECORDING_SEARCH_SCORE = 85

_SUFFIX_PAREN_RE = re.compile(
    r"\s*[\(\[]"
    r"(?:feat\.?|ft\.?|featuring|remaster(?:ed)?|deluxe|bonus|explicit|clean|"
    r"radio edit|album version|single version|live|acoustic|mono|stereo|"
    r"anniversary|edition|version|\d{4}\s+remaster)"
    r"[^\)\]]*[\)\]]",
    re.IGNORECASE,
)
_SUFFIX_DASH_RE = re.compile(
    r"\s+-\s+(?:\d{4}\s+)?(?:remaster(?:ed)?|live|acoustic|radio edit|"
    r"single version|album version|bonus track|deluxe|explicit|mono|stereo).*$",
    re.IGNORECASE,
)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_LUCENE_SPECIAL_RE = re.compile(r'([+\-!(){}\[\]^"~*?:\\/]|&&|\|\|)')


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


def normalize_text(value: str | None) -> str:
    """Normalize track/artist/album text for deterministic fuzzy matching."""
    if not value:
        return ""
    decomposed = unicodedata.normalize("NFKD", value)
    ascii_only = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    normalized = ascii_only.replace("\u2019", "'").replace("\u2018", "'").replace("&", " and ")
    return _NON_ALNUM_RE.sub(" ", normalized.lower()).strip()


def strip_title_suffixes(value: str | None) -> str:
    """Strip common remaster/edition/featuring suffixes from a track title."""
    if not value:
        return ""
    stripped = _SUFFIX_PAREN_RE.sub("", value)
    stripped = _SUFFIX_DASH_RE.sub("", stripped)
    return normalize_text(stripped)


def _escape_lucene_phrase(value: str) -> str:
    """Escape characters that break quoted Lucene search phrases on MusicBrainz."""
    cleaned = value.replace('"', " ").replace("\\", " ").strip()
    return _LUCENE_SPECIAL_RE.sub(r"\\\1", cleaned)


def track_fingerprint(track: FavoriteTrack) -> str:
    """Build a deterministic cache key sensitive to track metadata changes."""
    payload = [
        CACHE_SCHEMA_VERSION,
        track.item_id,
        track.title,
        track.artist,
        track.album or "",
        track.album_release_mbid or "",
        track.disc_number,
        track.track_number,
        track.duration_ms,
    ]
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class SqliteMbidCacheAdapter:
    """Persistent SQLite cache for resolved track MBIDs and MusicBrainz release tracklists."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self._db_path), timeout=30.0)
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS track_resolutions (
                fingerprint TEXT PRIMARY KEY,
                recording_mbid TEXT,
                source TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS release_cache (
                release_mbid TEXT PRIMARY KEY,
                tracks_json TEXT,
                updated_at INTEGER NOT NULL
            )
            """
        )
        self._conn.commit()

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        self._conn.close()

    def get_track_resolution(
        self,
        fingerprint: str,
        *,
        now_epoch: int,
        negative_ttl_seconds: int,
    ) -> tuple[bool, str | None]:
        row = self._conn.execute(
            "SELECT recording_mbid, updated_at FROM track_resolutions WHERE fingerprint = ?",
            (fingerprint,),
        ).fetchone()
        if row is None:
            return (False, None)
        recording_mbid, updated_at = row
        if recording_mbid is not None:
            canonical = normalize_uuid(recording_mbid)
            if canonical is not None:
                return (True, canonical)
            return (False, None)
        if now_epoch - int(updated_at) < negative_ttl_seconds:
            return (True, None)
        return (False, None)

    def put_track_resolution(
        self,
        fingerprint: str,
        recording_mbid: str | None,
        source: str,
        *,
        now_epoch: int,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO track_resolutions (fingerprint, recording_mbid, source, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(fingerprint) DO UPDATE SET
                recording_mbid = excluded.recording_mbid,
                source = excluded.source,
                updated_at = excluded.updated_at
            """,
            (fingerprint, recording_mbid, source, now_epoch),
        )
        self._conn.commit()

    def get_release_tracks(
        self,
        release_mbid: str,
        *,
        now_epoch: int,
        negative_ttl_seconds: int,
    ) -> tuple[bool, tuple[ReleaseTrackEntry, ...] | None]:
        row = self._conn.execute(
            "SELECT tracks_json, updated_at FROM release_cache WHERE release_mbid = ?",
            (release_mbid,),
        ).fetchone()
        if row is None:
            return (False, None)
        tracks_json, updated_at = row
        if tracks_json is None:
            if now_epoch - int(updated_at) < negative_ttl_seconds:
                return (True, None)
            return (False, None)
        try:
            decoded = json.loads(tracks_json)
            entries = tuple(
                ReleaseTrackEntry(
                    disc_number=int(entry["d"]),
                    track_number=int(entry["t"]),
                    title=str(entry["title"]),
                    recording_mbid=str(entry["mbid"]),
                    duration_ms=int(entry["ms"]) if entry.get("ms") is not None else None,
                )
                for entry in decoded
            )
            return (True, entries)
        except (ValueError, KeyError, TypeError):
            return (False, None)

    def put_release_tracks(
        self,
        release_mbid: str,
        tracks: tuple[ReleaseTrackEntry, ...] | None,
        *,
        now_epoch: int,
    ) -> None:
        encoded: str | None
        if tracks is None:
            encoded = None
        else:
            encoded = json.dumps(
                [
                    {
                        "d": entry.disc_number,
                        "t": entry.track_number,
                        "title": entry.title,
                        "mbid": entry.recording_mbid,
                        "ms": entry.duration_ms,
                    }
                    for entry in tracks
                ],
                separators=(",", ":"),
            )
        self._conn.execute(
            """
            INSERT INTO release_cache (release_mbid, tracks_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(release_mbid) DO UPDATE SET
                tracks_json = excluded.tracks_json,
                updated_at = excluded.updated_at
            """,
            (release_mbid, encoded, now_epoch),
        )
        self._conn.commit()


def _parse_release_tracks(payload: Mapping[str, Any]) -> tuple[ReleaseTrackEntry, ...]:
    """Extract normalized ReleaseTrackEntry records from a MusicBrainz release response."""
    entries: list[ReleaseTrackEntry] = []
    media = payload.get("media")
    if not isinstance(media, list):
        return ()
    for medium in media:
        if not isinstance(medium, Mapping):
            continue
        disc_pos = medium.get("position")
        disc_number = int(disc_pos) if isinstance(disc_pos, int) and disc_pos > 0 else 1
        tracks = medium.get("tracks")
        if not isinstance(tracks, list):
            continue
        for track in tracks:
            if not isinstance(track, Mapping):
                continue
            recording = track.get("recording")
            if not isinstance(recording, Mapping):
                continue
            recording_mbid = normalize_uuid(recording.get("id"))
            if recording_mbid is None:
                continue
            track_pos = track.get("position")
            track_number = int(track_pos) if isinstance(track_pos, int) and track_pos > 0 else 0
            title = str(track.get("title") or recording.get("title") or "").strip()
            raw_len = track.get("length")
            if not isinstance(raw_len, int):
                raw_len = recording.get("length")
            duration_ms = int(raw_len) if isinstance(raw_len, int) and raw_len > 0 else None
            entries.append(
                ReleaseTrackEntry(
                    disc_number=disc_number,
                    track_number=track_number,
                    title=title,
                    recording_mbid=recording_mbid,
                    duration_ms=duration_ms,
                )
            )
    return tuple(entries)


def match_track_in_release(
    track: FavoriteTrack,
    release_tracks: Sequence[ReleaseTrackEntry],
) -> str | None:
    """Match a Jellyfin favorite track against a MusicBrainz release tracklist."""
    if not release_tracks:
        return None

    target_title = normalize_text(track.title)
    target_stripped = strip_title_suffixes(track.title)
    target_disc = track.disc_number or 1
    target_num = track.track_number

    # 1. Exact disc + track position + exact normalized title
    if target_num is not None and target_title:
        for entry in release_tracks:
            if (
                entry.disc_number == target_disc
                and entry.track_number == target_num
                and normalize_text(entry.title) == target_title
            ):
                return entry.recording_mbid

    # 2. Exact normalized title anywhere on the release (prefer matching track number)
    if target_title:
        exact_matches = [e for e in release_tracks if normalize_text(e.title) == target_title]
        if len(exact_matches) == 1:
            return exact_matches[0].recording_mbid
        if exact_matches and target_num is not None:
            for entry in exact_matches:
                if entry.track_number == target_num:
                    return entry.recording_mbid
            return exact_matches[0].recording_mbid

    # 3. Stripped-suffix title match (handles "(Remastered)", "(feat. ...)", etc.)
    if target_stripped:
        if target_num is not None:
            for entry in release_tracks:
                if (
                    entry.disc_number == target_disc
                    and entry.track_number == target_num
                    and strip_title_suffixes(entry.title) == target_stripped
                ):
                    return entry.recording_mbid
        stripped_matches = [
            e for e in release_tracks if strip_title_suffixes(e.title) == target_stripped
        ]
        if len(stripped_matches) == 1:
            return stripped_matches[0].recording_mbid

    # 4. Exact disc + track position + duration within tolerance (stylized titles)
    if target_num is not None and track.duration_ms is not None and track.duration_ms > 0:
        for entry in release_tracks:
            if (
                entry.disc_number == target_disc
                and entry.track_number == target_num
                and entry.duration_ms is not None
                and abs(entry.duration_ms - track.duration_ms) <= DURATION_TOLERANCE_MS
            ):
                return entry.recording_mbid

    return None


def _candidate_artist_names(recording: Mapping[str, Any]) -> list[str]:
    credits = recording.get("artist-credit")
    if not isinstance(credits, list):
        return []
    names: list[str] = []
    combined_parts: list[str] = []
    for credit in credits:
        if not isinstance(credit, Mapping):
            continue
        name = credit.get("name")
        if isinstance(name, str) and name.strip():
            names.append(name.strip())
            combined_parts.append(name.strip())
        artist = credit.get("artist")
        if isinstance(artist, Mapping):
            artist_name = artist.get("name")
            if isinstance(artist_name, str) and artist_name.strip():
                names.append(artist_name.strip())
        joinphrase = credit.get("joinphrase")
        if isinstance(joinphrase, str):
            combined_parts.append(joinphrase)
    if combined_parts:
        names.append("".join(combined_parts).strip())
    return names


def _artist_matches(target_artist: str, recording: Mapping[str, Any]) -> bool:
    norm_target = normalize_text(target_artist)
    if not norm_target:
        return False
    target_tokens = set(norm_target.split())
    for candidate in _candidate_artist_names(recording):
        norm_candidate = normalize_text(candidate)
        if not norm_candidate:
            continue
        if norm_candidate == norm_target:
            return True
        if norm_target in norm_candidate or norm_candidate in norm_target:
            return True
        cand_tokens = set(norm_candidate.split())
        if target_tokens and cand_tokens and target_tokens <= cand_tokens:
            return True
    return False


def select_best_recording_candidate(
    track: FavoriteTrack,
    recordings: Sequence[Mapping[str, Any]],
) -> str | None:
    """Select the highest-confidence MusicBrainz recording MBID from search results."""
    target_title = normalize_text(track.title)
    target_stripped = strip_title_suffixes(track.title)
    target_album = normalize_text(track.album)

    best_mbid: str | None = None
    best_rank: tuple[int, int, int, int] = (-1, -1, -1, -1)

    for rec in recordings:
        mbid = normalize_uuid(rec.get("id"))
        if mbid is None:
            continue
        try:
            score = int(rec.get("score", 0))
        except (TypeError, ValueError):
            score = 0
        if score < MIN_RECORDING_SEARCH_SCORE:
            continue
        if not _artist_matches(track.artist, rec):
            continue

        rec_title_raw = str(rec.get("title") or "")
        rec_title = normalize_text(rec_title_raw)
        rec_stripped = strip_title_suffixes(rec_title_raw)
        rec_len = rec.get("length")
        duration_close = (
            isinstance(rec_len, int)
            and track.duration_ms is not None
            and track.duration_ms > 0
            and abs(rec_len - track.duration_ms) <= DURATION_TOLERANCE_MS
        )

        if rec_title == target_title and target_title:
            title_rank = 2
        elif rec_stripped == target_stripped and target_stripped:
            title_rank = 1
        elif score >= 95 and duration_close:
            title_rank = 0
        else:
            continue

        album_match = 0
        if target_album:
            releases = rec.get("releases")
            if isinstance(releases, list):
                for rel in releases:
                    if isinstance(rel, Mapping):
                        rel_title = normalize_text(str(rel.get("title") or ""))
                        if rel_title and (
                            rel_title == target_album
                            or target_album in rel_title
                            or rel_title in target_album
                        ):
                            album_match = 1
                            break

        rank = (title_rank, album_match, 1 if duration_close else 0, score)
        if rank > best_rank:
            best_rank = rank
            best_mbid = mbid

    return best_mbid


class MusicBrainzMbidResolverAdapter:
    """Resolves Jellyfin favorite tracks to MusicBrainz recording MBIDs with SQLite caching."""

    def __init__(
        self,
        *,
        cache: MbidCachePort,
        base_url: str = DEFAULT_MUSICBRAINZ_BASE_URL,
        user_agent: str = DEFAULT_MUSICBRAINZ_USER_AGENT,
        min_request_interval_seconds: float = DEFAULT_MIN_REQUEST_INTERVAL_SECONDS,
        max_lookups_per_run: int = DEFAULT_MAX_LOOKUPS_PER_RUN,
        negative_ttl_seconds: int = DEFAULT_NEGATIVE_TTL_SECONDS,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        base_backoff_seconds: float = DEFAULT_BASE_BACKOFF_SECONDS,
        http_client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
        now_epoch_fn: Callable[[], int] = lambda: int(time.time()),
    ) -> None:
        self._cache = cache
        self._base_url = base_url.strip().rstrip("/")
        self._user_agent = user_agent.strip() or DEFAULT_MUSICBRAINZ_USER_AGENT
        self._min_interval = max(0.0, float(min_request_interval_seconds))
        self._max_lookups_per_run = max(0, int(max_lookups_per_run))
        self._negative_ttl_seconds = max(0, int(negative_ttl_seconds))
        self._timeout_seconds = max(1.0, float(timeout_seconds))
        self._max_retries = max(0, int(max_retries))
        self._base_backoff = max(0.1, float(base_backoff_seconds))
        self._external_client = http_client
        self._transport = transport
        self._sleep = sleep_fn
        self._monotonic = monotonic_fn
        self._now_epoch = now_epoch_fn
        self._last_request_monotonic: float | None = None

    def _pace_request(self) -> None:
        if self._last_request_monotonic is not None and self._min_interval > 0:
            elapsed = self._monotonic() - self._last_request_monotonic
            remaining = self._min_interval - elapsed
            if remaining > 0:
                self._sleep(remaining)
        self._last_request_monotonic = self._monotonic()

    def _mb_get_json(
        self,
        client: httpx.Client,
        path: str,
        *,
        params: Mapping[str, str],
        budget_state: dict[str, int],
    ) -> tuple[str, Mapping[str, Any] | None]:
        """Issue a rate-limited, retry-aware GET request against MusicBrainz /ws/2/."""
        url = f"{self._base_url}/{path.lstrip('/')}"
        headers = {
            "User-Agent": self._user_agent,
            "Accept": "application/json",
        }

        for attempt in range(self._max_retries + 1):
            self._pace_request()
            budget_state["requests"] += 1
            try:
                response = client.get(
                    url,
                    params=params,
                    headers=headers,
                    timeout=self._timeout_seconds,
                )
            except httpx.HTTPError as exc:
                self._last_request_monotonic = self._monotonic()
                if attempt < self._max_retries:
                    delay = self._base_backoff * (2**attempt)
                    logger.warning(
                        "MusicBrainz transport error (%s); retrying in %.1fs.",
                        exc.__class__.__name__,
                        delay,
                    )
                    self._sleep(delay)
                    continue
                logger.warning("MusicBrainz transport error after retries; deferring track.")
                return ("transient_error", None)

            self._last_request_monotonic = self._monotonic()

            if response.status_code == 200:
                try:
                    decoded: Any = response.json()
                except ValueError:
                    return ("transient_error", None)
                if isinstance(decoded, Mapping):
                    return ("ok", decoded)
                return ("transient_error", None)

            if response.status_code in (400, 404):
                return ("not_found", None)

            if response.status_code in (429, 500, 502, 503, 504):
                if attempt < self._max_retries:
                    retry_after = response.headers.get("Retry-After", "").strip()
                    backoff = self._base_backoff * (2**attempt)
                    try:
                        delay = max(float(retry_after), backoff)
                    except ValueError:
                        delay = backoff
                    logger.info(
                        "MusicBrainz returned HTTP %d; backing off %.1fs (attempt %d/%d).",
                        response.status_code,
                        delay,
                        attempt + 1,
                        self._max_retries,
                    )
                    self._sleep(delay)
                    continue
                logger.warning(
                    "MusicBrainz returned HTTP %d after %d retries; deferring track.",
                    response.status_code,
                    self._max_retries,
                )
                return ("transient_error", None)

            logger.warning("Unexpected MusicBrainz HTTP %d; deferring track.", response.status_code)
            return ("transient_error", None)

        return ("transient_error", None)

    def _has_budget(self, budget_state: dict[str, int]) -> bool:
        if self._max_lookups_per_run == 0:
            return True
        return budget_state["requests"] < self._max_lookups_per_run

    def _resolve_via_release(
        self,
        client: httpx.Client,
        track: FavoriteTrack,
        *,
        now_epoch: int,
        budget_state: dict[str, int],
    ) -> tuple[str, str | None]:
        """Try resolving via cached or live MusicBrainz release tracklist."""
        release_mbid = normalize_uuid(track.album_release_mbid)
        if release_mbid is None:
            return ("no_release", None)

        cached, release_tracks = self._cache.get_release_tracks(
            release_mbid,
            now_epoch=now_epoch,
            negative_ttl_seconds=self._negative_ttl_seconds,
        )
        if not cached:
            if not self._has_budget(budget_state):
                return ("deferred", None)
            status, payload = self._mb_get_json(
                client,
                f"release/{release_mbid}",
                params={"inc": "recordings", "fmt": "json"},
                budget_state=budget_state,
            )
            if status == "transient_error":
                return ("transient_error", None)
            if status == "not_found" or payload is None:
                self._cache.put_release_tracks(release_mbid, None, now_epoch=now_epoch)
                release_tracks = None
            else:
                release_tracks = _parse_release_tracks(payload)
                self._cache.put_release_tracks(release_mbid, release_tracks, now_epoch=now_epoch)

        if release_tracks:
            matched = match_track_in_release(track, release_tracks)
            if matched is not None:
                return ("ok", matched)
        return ("miss", None)

    def _resolve_via_recording_search(
        self,
        client: httpx.Client,
        track: FavoriteTrack,
        *,
        budget_state: dict[str, int],
    ) -> tuple[str, str | None]:
        """Fallback resolution via MusicBrainz recording Lucene search."""
        raw_title = track.title.strip()
        raw_artist = track.artist.strip()
        if not raw_title or not raw_artist:
            return ("miss", None)

        candidate_titles = [raw_title]
        stripped = strip_title_suffixes(raw_title)
        if stripped and stripped != normalize_text(raw_title):
            candidate_titles.append(stripped)

        for query_title in candidate_titles:
            if not self._has_budget(budget_state):
                return ("deferred", None)
            q_title = _escape_lucene_phrase(query_title)
            q_artist = _escape_lucene_phrase(raw_artist)
            if not q_title or not q_artist:
                continue
            status, payload = self._mb_get_json(
                client,
                "recording",
                params={
                    "query": f'recording:"{q_title}" AND artist:"{q_artist}"',
                    "fmt": "json",
                    "limit": "5",
                },
                budget_state=budget_state,
            )
            if status == "transient_error":
                return ("transient_error", None)
            if status != "ok" or payload is None:
                continue
            recordings = payload.get("recordings")
            if not isinstance(recordings, list):
                continue
            matched = select_best_recording_candidate(
                track,
                [r for r in recordings if isinstance(r, Mapping)],
            )
            if matched is not None:
                return ("ok", matched)

        return ("miss", None)

    def _order_uncached_tracks(
        self,
        entries: Sequence[tuple[FavoriteTrack, str]],
    ) -> list[tuple[FavoriteTrack, str]]:
        """Prioritize tracks sharing popular album release MBIDs for maximum resolution per call."""
        release_counts = Counter(
            t.album_release_mbid for t, _ in entries if t.album_release_mbid is not None
        )
        return sorted(
            entries,
            key=lambda pair: (
                0 if pair[0].album_release_mbid else 1,
                -release_counts.get(pair[0].album_release_mbid, 0),
                pair[0].album_release_mbid or "",
                pair[0].item_id,
            ),
        )

    def resolve(self, tracks: Sequence[FavoriteTrack]) -> FavoritesSnapshot:
        """Resolve favorite audio tracks using direct tags, SQLite cache, and MusicBrainz."""
        now_epoch = self._now_epoch()
        valid_mbids: set[str] = set()
        resolved_from_tag = 0
        resolved_from_cache = 0
        resolved_from_mb = 0
        skipped_unmapped = 0
        deferred_lookups = 0
        uncached_tracks: list[tuple[FavoriteTrack, str]] = []

        # Pass 1: Direct Jellyfin tags + local SQLite cache hits (0 network calls)
        for track in tracks:
            if track.direct_recording_mbid is not None:
                valid_mbids.add(track.direct_recording_mbid)
                resolved_from_tag += 1
                continue

            fp = track_fingerprint(track)
            cached, cached_mbid = self._cache.get_track_resolution(
                fp,
                now_epoch=now_epoch,
                negative_ttl_seconds=self._negative_ttl_seconds,
            )
            if cached:
                if cached_mbid is not None:
                    valid_mbids.add(cached_mbid)
                    resolved_from_cache += 1
                else:
                    skipped_unmapped += 1
                continue

            uncached_tracks.append((track, fp))

        budget_state = {"requests": 0}

        # Pass 2: Resolve uncached tracks via MusicBrainz (release-first, then recording search)
        if uncached_tracks:
            ordered = self._order_uncached_tracks(uncached_tracks)

            def _run_with_client(client: httpx.Client) -> None:
                nonlocal resolved_from_mb, skipped_unmapped, deferred_lookups
                for track, fp in ordered:
                    rel_status, mbid = self._resolve_via_release(
                        client,
                        track,
                        now_epoch=now_epoch,
                        budget_state=budget_state,
                    )
                    if rel_status == "ok" and mbid is not None:
                        self._cache.put_track_resolution(
                            fp, mbid, "musicbrainz_release", now_epoch=now_epoch
                        )
                        valid_mbids.add(mbid)
                        resolved_from_mb += 1
                        continue
                    if rel_status in ("deferred", "transient_error"):
                        deferred_lookups += 1
                        skipped_unmapped += 1
                        continue

                    search_status, mbid = self._resolve_via_recording_search(
                        client,
                        track,
                        budget_state=budget_state,
                    )
                    if search_status == "ok" and mbid is not None:
                        self._cache.put_track_resolution(
                            fp, mbid, "musicbrainz_search", now_epoch=now_epoch
                        )
                        valid_mbids.add(mbid)
                        resolved_from_mb += 1
                        continue
                    if search_status in ("deferred", "transient_error"):
                        deferred_lookups += 1
                        skipped_unmapped += 1
                        continue

                    # Confirmed miss (not transient, not budget-deferred): negative-cache with TTL
                    self._cache.put_track_resolution(
                        fp, None, "unmatched", now_epoch=now_epoch
                    )
                    skipped_unmapped += 1

            if self._external_client is not None:
                _run_with_client(self._external_client)
            else:
                with httpx.Client(
                    timeout=self._timeout_seconds,
                    transport=self._transport,
                ) as client:
                    _run_with_client(client)

        sorted_mbids = tuple(sorted(valid_mbids))
        logger.info(
            "Resolved %d Jellyfin favorites -> %d unique MBIDs "
            "(tag=%d, cache=%d, musicbrainz=%d, skipped=%d, deferred=%d, mb_requests=%d).",
            len(tracks),
            len(sorted_mbids),
            resolved_from_tag,
            resolved_from_cache,
            resolved_from_mb,
            skipped_unmapped,
            deferred_lookups,
            budget_state["requests"],
        )
        return FavoritesSnapshot(
            recording_mbids=sorted_mbids,
            total_jellyfin_favorites=len(tracks),
            skipped_unmapped_count=skipped_unmapped,
            resolved_from_tag_count=resolved_from_tag,
            resolved_from_cache_count=resolved_from_cache,
            resolved_from_musicbrainz_count=resolved_from_mb,
            musicbrainz_requests_count=budget_state["requests"],
            deferred_lookup_count=deferred_lookups,
        )
