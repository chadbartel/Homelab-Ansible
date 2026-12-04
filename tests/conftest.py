"""Centralized pytest fixtures for Homelab-Ansible unit tests."""

from __future__ import annotations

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
if str(PUBLISHER_APP_ROOT) not in sys.path:
    sys.path.insert(0, str(PUBLISHER_APP_ROOT))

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
