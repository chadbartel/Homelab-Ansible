"""Tests for FastAPI read-only dashboard routes and CLI commands."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.adapters.api_sports import ApiSportsNbaAdapter
from app.adapters.rss_news import RssNewsAggregatorAdapter
from app.adapters.the_odds_api import TheOddsApiAdapter
from app.cli import build_parser, execute_command
from app.config import SportsBettingSettings
from app.persistence.dynamodb_repo import DynamoDBBettingRepository
from tests.conftest import StubSentimentAnalyzer


def test_cli_verify_table_and_seed_teams(
    settings: SportsBettingSettings,
    repo: DynamoDBBettingRepository,
    mock_api_sports_adapter: ApiSportsNbaAdapter,
    mock_odds_adapter: TheOddsApiAdapter,
    mock_rss_adapter: RssNewsAggregatorAdapter,
    stub_sentiment: StubSentimentAnalyzer,
) -> None:
    """CLI verify-table and seed-teams return exit code 0 against moto DynamoDB."""
    parser = build_parser()

    verify_args = parser.parse_args(["verify-table"])
    code, payload = execute_command(
        verify_args,
        settings=settings,
        repository=repo,
        sports_data=mock_api_sports_adapter,
        odds_provider=mock_odds_adapter,
        news_aggregator=mock_rss_adapter,
        sentiment_analyzer=stub_sentiment,
    )
    assert code == 0
    assert payload["status"] == "ok"
    assert "gsi1" in payload["gsi_names"]

    seed_args = parser.parse_args(["seed-teams"])
    code, payload = execute_command(
        seed_args,
        settings=settings,
        repository=repo,
        sports_data=mock_api_sports_adapter,
        odds_provider=mock_odds_adapter,
        news_aggregator=mock_rss_adapter,
        sentiment_analyzer=stub_sentiment,
    )
    assert code == 0
    assert payload["teams_seeded"] == 30


def test_fastapi_dashboard_and_readonly_api_endpoints(
    test_client: TestClient,
    settings: SportsBettingSettings,
    repo: DynamoDBBettingRepository,
    mock_api_sports_adapter: ApiSportsNbaAdapter,
) -> None:
    """Verify /, /health, /api/summary, /api/teams, /api/bets, and /api/evaluations."""
    from app.services.seed import SeedTeamsService

    SeedTeamsService(
        settings=settings,
        sports_data=mock_api_sports_adapter,
        repository=repo,
    ).run()

    health = test_client.get("/health")
    assert health.status_code == 200
    assert health.json()["dynamodb_ok"] is True
    assert health.json()["ollama_ok"] is True

    summary = test_client.get("/api/summary")
    assert summary.status_code == 200
    assert summary.json()["teams_tracked"] == 30
    assert summary.json()["ledger"]["current_bankroll"] == 1000.0

    teams = test_client.get("/api/teams")
    assert teams.status_code == 200
    assert teams.json()["count"] == 30

    bets = test_client.get("/api/bets")
    assert bets.status_code == 200
    assert bets.json()["count"] == 0

    evals = test_client.get("/api/evaluations")
    assert evals.status_code == 200
    assert evals.json()["count"] == 0

    html = test_client.get("/")
    assert html.status_code == 200
    assert 'data-sports-betting-lab-health="ok"' in html.text
    assert "Sports Betting Lab" in html.text
