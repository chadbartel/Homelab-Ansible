"""CLI entrypoint for the nightly Jellyfin favorites SNS publisher."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict

from botocore.exceptions import ClientError

from app.adapters import HttpJellyfinFavoritesAdapter, SnsSnapshotPublisherAdapter
from app.ports import (
    JellyfinFavoritesError,
    PayloadTooLargeError,
    RecordingMbidResolverPort,
    SnapshotPublishError,
)
from app.resolver import (
    DEFAULT_MAX_LOOKUPS_PER_RUN,
    DEFAULT_MUSICBRAINZ_USER_AGENT,
    MusicBrainzMbidResolverAdapter,
    SqliteMbidCacheAdapter,
)
from app.service import FavoritesPublisherService

DEFAULT_JELLYFIN_BASE_URL = "http://127.0.0.1:8096"
DEFAULT_AWS_REGION = "us-west-2"
DEFAULT_MBID_CACHE_PATH = "/var/lib/jellyfin-favorites-publisher/mbid_cache.sqlite3"
DRY_RUN_PLACEHOLDER_TOPIC_ARN = "arn:aws:sns:us-west-2:000000000000:dry-run"


def _require_env(environ: Mapping[str, str], key: str) -> str:
    value = environ.get(key, "").strip()
    if not value:
        raise ValueError(f"Required environment variable '{key}' is not set.")
    return value


def _parse_bool_env(environ: Mapping[str, str], key: str, *, default: bool) -> bool:
    raw = environ.get(key, "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"Environment variable '{key}' must be a boolean ('true' or 'false').")


def _parse_non_negative_int_env(environ: Mapping[str, str], key: str, *, default: int) -> int:
    raw = environ.get(key, "").strip()
    if not raw:
        return default
    try:
        parsed = int(raw)
    except ValueError as exc:
        raise ValueError(f"Environment variable '{key}' must be a non-negative integer.") from exc
    if parsed < 0:
        raise ValueError(f"Environment variable '{key}' must be a non-negative integer.")
    return parsed


def build_arg_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for ``python -m app.cli``."""
    parser = argparse.ArgumentParser(
        prog="python -m app.cli",
        description=(
            "Query local Jellyfin for favorite audio tracks, resolve missing "
            "MusicBrainz recording MBIDs via a persistent local SQLite cache, and "
            "publish the snapshot to AWS SNS (shared-event-bus)."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Query Jellyfin, resolve MBIDs, and validate payload size without calling AWS SNS.",
    )
    parser.add_argument(
        "--max-lookups",
        type=int,
        default=None,
        help="Override maximum MusicBrainz HTTP requests for this run (0 = unlimited).",
    )
    parser.add_argument(
        "--no-resolve",
        action="store_true",
        help="Disable MusicBrainz fallback resolution and use direct Jellyfin ProviderIds only.",
    )
    return parser


def build_service_from_env(
    environ: Mapping[str, str],
    *,
    dry_run: bool,
    max_lookups_override: int | None = None,
    disable_resolver: bool = False,
) -> tuple[FavoritesPublisherService, SqliteMbidCacheAdapter | None]:
    """Construct FavoritesPublisherService (and optional SQLite cache) from env vars."""
    base_url = (
        environ.get("JELLYFIN_BASE_URL", DEFAULT_JELLYFIN_BASE_URL).strip()
        or DEFAULT_JELLYFIN_BASE_URL
    )
    user_id = _require_env(environ, "JELLYFIN_USER_ID")
    api_key = _require_env(environ, "JELLYFIN_API_KEY")
    region = environ.get("AWS_REGION", DEFAULT_AWS_REGION).strip() or DEFAULT_AWS_REGION

    raw_topic_arn = environ.get("SNS_TOPIC_ARN", "").strip()
    if dry_run and not raw_topic_arn:
        topic_arn = DRY_RUN_PLACEHOLDER_TOPIC_ARN
    else:
        topic_arn = _require_env(environ, "SNS_TOPIC_ARN")

    resolver_enabled = (not disable_resolver) and _parse_bool_env(
        environ,
        "MBID_RESOLVER_ENABLED",
        default=True,
    )

    cache: SqliteMbidCacheAdapter | None = None
    resolver: RecordingMbidResolverPort | None = None
    if resolver_enabled:
        cache_path = (
            environ.get("MBID_CACHE_PATH", DEFAULT_MBID_CACHE_PATH).strip()
            or DEFAULT_MBID_CACHE_PATH
        )
        max_lookups = (
            max(0, max_lookups_override)
            if max_lookups_override is not None
            else _parse_non_negative_int_env(
                environ,
                "MBID_MAX_LOOKUPS_PER_RUN",
                default=DEFAULT_MAX_LOOKUPS_PER_RUN,
            )
        )
        user_agent = (
            environ.get("MUSICBRAINZ_USER_AGENT", DEFAULT_MUSICBRAINZ_USER_AGENT).strip()
            or DEFAULT_MUSICBRAINZ_USER_AGENT
        )
        cache = SqliteMbidCacheAdapter(cache_path)
        resolver = MusicBrainzMbidResolverAdapter(
            cache=cache,
            user_agent=user_agent,
            max_lookups_per_run=max_lookups,
        )

    jellyfin_adapter = HttpJellyfinFavoritesAdapter(
        base_url=base_url,
        user_id=user_id,
        api_key=api_key,
        mbid_resolver=resolver,
    )
    sns_adapter = SnsSnapshotPublisherAdapter(
        topic_arn=topic_arn,
        region_name=region,
    )
    return (
        FavoritesPublisherService(
            jellyfin_port=jellyfin_adapter,
            publisher_port=sns_adapter,
        ),
        cache,
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    service: FavoritesPublisherService | None = None,
) -> int:
    """Execute the publisher CLI and emit a non-sensitive JSON summary."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    active_env = os.environ if environ is None else environ
    cache: SqliteMbidCacheAdapter | None = None

    try:
        if service is not None:
            active_service = service
        else:
            active_service, cache = build_service_from_env(
                active_env,
                dry_run=bool(args.dry_run),
                max_lookups_override=args.max_lookups,
                disable_resolver=bool(args.no_resolve),
            )
        result = active_service.run(dry_run=bool(args.dry_run))
        print(json.dumps(asdict(result), sort_keys=True))
        return 0
    except (
        ValueError,
        JellyfinFavoritesError,
        PayloadTooLargeError,
        SnapshotPublishError,
    ) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except ClientError as exc:
        error_info = exc.response.get("Error", {})
        code = error_info.get("Code", "ClientError")
        message = error_info.get("Message", "AWS SNS publish failed.")
        print(f"AWS Error ({code}): {message}", file=sys.stderr)
        return 1
    finally:
        if cache is not None:
            cache.close()


if __name__ == "__main__":
    sys.exit(main())
