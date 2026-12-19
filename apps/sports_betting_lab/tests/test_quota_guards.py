"""Tests for API-Sports and The Odds API rate-limit and quota safety guards."""

from __future__ import annotations

import httpx
import pytest

from app.adapters.api_sports import ApiSportsNbaAdapter
from app.adapters.the_odds_api import TheOddsApiAdapter
from app.schemas import QuotaExceededError


def test_odds_api_halts_when_credits_drop_below_safety_floor() -> None:
    """TheOddsApiAdapter must raise QuotaExceededError when x-requests-remaining < floor."""

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[],
            headers={
                "x-requests-remaining": "20",
                "x-requests-used": "480",
            },
        )

    adapter = TheOddsApiAdapter(
        api_key="test-key",
        min_credits_remaining=25,
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(QuotaExceededError) as exc_info:
        adapter.fetch_upcoming_odds()

    assert exc_info.value.provider == "THE_ODDS_API"
    assert exc_info.value.remaining == 20
    assert exc_info.value.floor == 25
    assert adapter.last_quota is not None
    assert adapter.last_quota.remaining == 20


def test_api_sports_halts_when_daily_remaining_drops_below_floor() -> None:
    """ApiSportsNbaAdapter must halt cleanly when x-ratelimit-requests-remaining < floor."""

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"response": []},
            headers={
                "x-ratelimit-requests-remaining": "9",
                "x-ratelimit-requests-limit": "100",
                "X-RateLimit-Remaining": "8",
            },
        )

    adapter = ApiSportsNbaAdapter(
        api_key="test-key",
        max_rpm=8,
        min_daily_remaining=10,
        transport=httpx.MockTransport(handler),
        sleep_fn=lambda _s: None,
    )

    with pytest.raises(QuotaExceededError) as exc_info:
        adapter.fetch_teams()

    assert exc_info.value.provider == "API_SPORTS"
    assert exc_info.value.remaining == 9
    assert exc_info.value.floor == 10


def test_api_sports_enforces_per_minute_rate_limiter() -> None:
    """ApiSportsNbaAdapter must sleep once max_rpm requests occur within a 60s window."""
    clock = {"t": 100.0}
    sleeps: list[float] = []

    def fake_monotonic() -> float:
        return clock["t"]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock["t"] += seconds

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"response": []},
            headers={
                "x-ratelimit-requests-remaining": "80",
                "x-ratelimit-requests-limit": "100",
            },
        )

    adapter = ApiSportsNbaAdapter(
        api_key="test-key",
        max_rpm=2,
        min_daily_remaining=10,
        transport=httpx.MockTransport(handler),
        sleep_fn=fake_sleep,
        monotonic_fn=fake_monotonic,
    )

    adapter.fetch_teams()
    adapter.fetch_teams()
    assert sleeps == []

    # Third request within same 60s window must sleep.
    adapter.fetch_teams()
    assert len(sleeps) == 1
    assert sleeps[0] > 59.0
