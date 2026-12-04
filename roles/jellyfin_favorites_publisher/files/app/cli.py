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
    SnapshotPublishError,
)
from app.service import FavoritesPublisherService

DEFAULT_JELLYFIN_BASE_URL = "http://127.0.0.1:8096"
DEFAULT_AWS_REGION = "us-west-2"
DRY_RUN_PLACEHOLDER_TOPIC_ARN = "arn:aws:sns:us-west-2:000000000000:dry-run"


def _require_env(environ: Mapping[str, str], key: str) -> str:
    value = environ.get(key, "").strip()
    if not value:
        raise ValueError(f"Required environment variable '{key}' is not set.")
    return value


def build_arg_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for ``python -m app.cli``."""
    parser = argparse.ArgumentParser(
        prog="python -m app.cli",
        description=(
            "Query local Jellyfin for favorite audio tracks and publish their "
            "MusicBrainz recording MBIDs to AWS SNS (shared-event-bus)."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Query Jellyfin and validate payload size without calling AWS SNS.",
    )
    return parser


def build_service_from_env(
    environ: Mapping[str, str],
    *,
    dry_run: bool,
) -> FavoritesPublisherService:
    """Construct FavoritesPublisherService from environment variables."""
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

    jellyfin_adapter = HttpJellyfinFavoritesAdapter(
        base_url=base_url,
        user_id=user_id,
        api_key=api_key,
    )
    sns_adapter = SnsSnapshotPublisherAdapter(
        topic_arn=topic_arn,
        region_name=region,
    )
    return FavoritesPublisherService(
        jellyfin_port=jellyfin_adapter,
        publisher_port=sns_adapter,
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

    try:
        active_service = (
            service
            if service is not None
            else build_service_from_env(active_env, dry_run=bool(args.dry_run))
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


if __name__ == "__main__":
    sys.exit(main())
