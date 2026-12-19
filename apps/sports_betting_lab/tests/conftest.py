"""Centralized pytest fixtures for Sports Betting Lab tests (moto DynamoDB, APIs, RSS, Ollama)."""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import boto3
import httpx
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from app.adapters.api_sports import ApiSportsNbaAdapter
from app.adapters.rss_news import RssNewsAggregatorAdapter
from app.adapters.the_odds_api import TheOddsApiAdapter
from app.config import SportsBettingSettings
from app.persistence.dynamodb_repo import DynamoDBBettingRepository
from app.schemas import NewsArticle, SentimentAnalysis, TeamStats, utc_now
from app.teams import NBA_TEAMS
from app.web.app import create_app


@pytest.fixture()
def aws_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """Inject synthetic AWS credentials so moto never attempts real network calls."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SECURITY_TOKEN", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    monkeypatch.setenv("AWS_REGION", "us-west-2")


@pytest.fixture()
def settings(tmp_path: Path) -> SportsBettingSettings:
    """Isolated runtime settings for tests."""
    return SportsBettingSettings(
        AWS_REGION="us-west-2",
        DYNAMODB_TABLE_NAME="sports-betting-lab-test",
        API_SPORTS_KEY="test-api-sports-key",
        THE_ODDS_API_KEY="test-odds-api-key",
        NBA_SEASON=2026,
        API_SPORTS_MAX_RPM=8,
        API_SPORTS_MIN_DAILY_REMAINING=10,
        ODDS_API_MIN_CREDITS_REMAINING=25,
        OLLAMA_BASE_URL="http://mock-ollama:11434",
        OLLAMA_MODEL="huihui_ai/qwen3-abliterated:8b-v2",
        OLLAMA_TIMEOUT_SECONDS=10.0,
        STARTING_BANKROLL=1000.0,
        MIN_EDGE_THRESHOLD=0.03,
        MIN_CONFIDENCE=0.55,
        MAX_STAKE_PCT=0.05,
        KELLY_FRACTION=0.25,
        MAX_SENTIMENT_PROB_ADJUSTMENT=0.05,
        HOME_COURT_ELO_ADVANTAGE=65.0,
        PREGAME_WINDOW_MIN_HOURS=1.0,
        PREGAME_WINDOW_MAX_HOURS=4.0,
        SCHEDULER_ENABLED=False,
        LOG_DIR=str(tmp_path / "logs"),
    )


@pytest.fixture()
def dynamodb_table(
    aws_credentials: None,
    settings: SportsBettingSettings,
) -> Iterator[Any]:
    """Moto-backed DynamoDB table matching the CDK single-table schema and gsi1 index."""
    with mock_aws():
        resource = boto3.resource("dynamodb", region_name=settings.aws_region)
        table = resource.create_table(
            TableName=settings.dynamodb_table_name,
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
                {"AttributeName": "gsi1pk", "AttributeType": "S"},
                {"AttributeName": "gsi1sk", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "gsi1",
                    "KeySchema": [
                        {"AttributeName": "gsi1pk", "KeyType": "HASH"},
                        {"AttributeName": "gsi1sk", "KeyType": "RANGE"},
                    ],
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        table.wait_until_exists()
        yield table


@pytest.fixture()
def repo(
    dynamodb_table: Any,
    settings: SportsBettingSettings,
) -> DynamoDBBettingRepository:
    """DynamoDBBettingRepository backed by the moto test table."""
    return DynamoDBBettingRepository(
        table_name=settings.dynamodb_table_name,
        region_name=settings.aws_region,
        table_resource=dynamodb_table,
    )


@pytest.fixture()
def sample_api_sports_teams_payload() -> dict[str, Any]:
    """Sample API-Sports /teams payload with all 30 NBA franchises plus 2 non-NBA/All-Star teams."""
    response_items: list[dict[str, Any]] = []
    for idx, team in enumerate(NBA_TEAMS, start=1):
        response_items.append(
            {
                "id": idx,
                "name": team.canonical_name,
                "code": team.abbreviation,
                "nbaFranchise": True,
                "allStar": False,
                "leagues": {
                    "standard": {
                        "conference": team.conference,
                        "division": team.division,
                    }
                },
            }
        )
    # Non-NBA / All-Star entries that must be filtered out.
    response_items.append(
        {
            "id": 901,
            "name": "Team East All-Stars",
            "code": "EST",
            "nbaFranchise": True,
            "allStar": True,
            "leagues": {"standard": {"conference": "East", "division": "AllStar"}},
        }
    )
    response_items.append(
        {
            "id": 902,
            "name": "Madrid Exhibition",
            "code": "MAD",
            "nbaFranchise": False,
            "allStar": False,
            "leagues": {},
        }
    )
    return {"response": response_items}


@pytest.fixture()
def sample_api_sports_standings_payload() -> dict[str, Any]:
    """Sample API-Sports /standings payload for all 30 NBA teams."""
    rows: list[dict[str, Any]] = []
    for idx, team in enumerate(NBA_TEAMS, start=1):
        wins = 10 + (idx % 12)
        losses = 22 - wins
        rows.append(
            {
                "team": {"id": idx, "name": team.canonical_name, "code": team.abbreviation},
                "conference": {"name": team.conference},
                "division": {"name": team.division},
                "win": {"total": wins, "home": wins // 2 + 1, "away": wins - (wins // 2 + 1)},
                "loss": {"total": losses, "home": losses // 2, "away": losses - (losses // 2)},
                "streak": 2 if idx % 2 == 0 else 1,
                "winStreak": idx % 2 == 0,
            }
        )
    return {"response": rows}


@pytest.fixture()
def sample_api_sports_stats_payload() -> dict[str, Any]:
    """Sample API-Sports /teams/statistics payload (season totals normalized by games)."""
    return {
        "response": [
            {
                "games": 20,
                "points": 2340,
                "fgp": "48.6",
                "tpp": "38.2",
                "totReb": 900,
                "turnovers": 260,
                "plusMinus": 120,
            }
        ]
    }


@pytest.fixture()
def sample_api_sports_games_payload() -> dict[str, Any]:
    """Sample API-Sports /games payload with finished NBA games for settlement testing."""
    return {
        "response": [
            {
                "id": 5001,
                "date": {"start": "2026-12-18T00:30:00.000Z"},
                "status": {"short": 3, "long": "Finished"},
                "teams": {
                    "home": {"id": 2, "name": "Boston Celtics"},
                    "visitors": {"id": 14, "name": "Los Angeles Lakers"},
                },
                "scores": {
                    "home": {"points": 118},
                    "visitors": {"points": 110},
                },
            },
            {
                "id": 5002,
                "date": {"start": "2026-12-18T03:00:00.000Z"},
                "status": {"short": 3, "long": "Finished"},
                "teams": {
                    "home": {"id": 8, "name": "Denver Nuggets"},
                    "visitors": {"id": 10, "name": "Golden State Warriors"},
                },
                "scores": {
                    "home": {"points": 104},
                    "visitors": {"points": 100},
                },
            },
        ]
    }


@pytest.fixture()
def sample_odds_api_payload() -> list[dict[str, Any]]:
    """Sample The Odds API v4 payload with h2h and spreads across US bookmakers."""
    commence = (datetime(2026, 12, 19, 20, 0, tzinfo=UTC)).isoformat().replace("+00:00", "Z")
    return [
        {
            "id": "odds-game-bos-lal",
            "sport_key": "basketball_nba",
            "commence_time": commence,
            "home_team": "Boston Celtics",
            "away_team": "Los Angeles Lakers",
            "bookmakers": [
                {
                    "key": "draftkings",
                    "title": "DraftKings",
                    "markets": [
                        {
                            "key": "h2h",
                            "outcomes": [
                                {"name": "Boston Celtics", "price": 1.65},
                                {"name": "Los Angeles Lakers", "price": 2.35},
                            ],
                        },
                        {
                            "key": "spreads",
                            "outcomes": [
                                {"name": "Boston Celtics", "price": 1.91, "point": -4.5},
                                {"name": "Los Angeles Lakers", "price": 1.91, "point": 4.5},
                            ],
                        },
                    ],
                },
                {
                    "key": "fanduel",
                    "title": "FanDuel",
                    "markets": [
                        {
                            "key": "h2h",
                            "outcomes": [
                                {"name": "Boston Celtics", "price": 1.72},
                                {"name": "Los Angeles Lakers", "price": 2.20},
                            ],
                        }
                    ],
                },
            ],
        }
    ]


@pytest.fixture()
def sample_rss_feeds_map() -> dict[str, str]:
    """Sample ESPN, RealGM, Yahoo, and CBS Sports RSS XML fixtures (including undated CBS item)."""
    return {
        "https://www.espn.com/espn/rss/nba/news": (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<rss version=\"2.0\"><channel><title>ESPN NBA</title>\n"
            "  <item>\n"
            "    <title>Lakers star Anthony Davis listed questionable with ankle soreness</title>\n"
            "    <link>https://www.espn.com/nba/story/_/id/1001</link>\n"
            "    <description>Los Angeles Lakers forward Anthony Davis missed shootaround "
            "ahead of Boston matchup.</description>\n"
            "    <pubDate>Sat, 19 Dec 2026 14:00:00 GMT</pubDate>\n"
            "  </item>\n"
            "  <item>\n"
            "    <title>NBA Best Bets and Expert Picks for Saturday's Slate</title>\n"
            "    <link>https://www.espn.com/nba/story/_/id/1002</link>\n"
            "    <description>Our betting guide and best bets against the spread for "
            "Celtics vs Lakers.</description>\n"
            "    <pubDate>Sat, 19 Dec 2026 13:00:00 GMT</pubDate>\n"
            "  </item>\n"
            "  <item>\n"
            "    <title>Old Heat trade rumor from last week</title>\n"
            "    <link>https://www.espn.com/nba/story/_/id/1003</link>\n"
            "    <description>Miami Heat front office evaluated roster options.</description>\n"
            "    <pubDate>Thu, 10 Dec 2026 12:00:00 GMT</pubDate>\n"
            "  </item>\n"
            "</channel></rss>"
        ),
        "https://basketball.realgm.com/rss/wiretap/0/0.xml": (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<rss version=\"2.0\"><channel><title>RealGM Wiretap</title>\n"
            "  <item>\n"
            "    <title>Lakers star Anthony Davis listed questionable with ankle soreness</title>\n"
            "    <link>https://basketball.realgm.com/wiretap/2001</link>\n"
            "    <description>Duplicate title across sources should be deduped.</description>\n"
            "    <pubDate>Sat, 19 Dec 2026 14:05:00 GMT</pubDate>\n"
            "  </item>\n"
            "  <item>\n"
            "    <title>Celtics center Kristaps Porzingis cleared to play full minutes</title>\n"
            "    <link>https://basketball.realgm.com/wiretap/2002</link>\n"
            "    <description>BOS receives frontcourt boost before tipoff.</description>\n"
            "    <pubDate>Sat, 19 Dec 2026 15:00:00 GMT</pubDate>\n"
            "  </item>\n"
            "</channel></rss>"
        ),
        "https://sports.yahoo.com/nba/rss/": (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<rss version=\"2.0\"><channel><title>Yahoo NBA</title>\n"
            "  <item>\n"
            "    <title>NBA Power Rankings: Thunder and Celtics lead December tiers</title>\n"
            "    <link>https://sports.yahoo.com/nba/power-rankings-dec</link>\n"
            "    <description>Weekly power rankings update for all 30 clubs.</description>\n"
            "    <pubDate>Sat, 19 Dec 2026 11:00:00 GMT</pubDate>\n"
            "  </item>\n"
            "</channel></rss>"
        ),
        "https://www.cbssports.com/rss/headlines/nba/": (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<rss version=\"2.0\"><channel><title>CBS Sports NBA</title>\n"
            "  <item>\n"
            "    <title>Sixers guard Tyrese Maxey returns to practice in Philadelphia</title>\n"
            "    <link>https://www.cbssports.com/nba/news/sixers-maxey-returns</link>\n"
            "    <description>Undated CBS Sports RSS item testing missing pubDate.</description>\n"
            "  </item>\n"
            "</channel></rss>"
        ),
    }


class StubSentimentAnalyzer:
    """Deterministic in-memory SentimentAnalyzerPort stub for fast unit tests."""

    def __init__(self, analysis: SentimentAnalysis | None = None) -> None:
        self._analysis = analysis or SentimentAnalysis(
            home_sentiment_delta=0.6,
            away_sentiment_delta=-0.4,
            key_injuries_detected=["Anthony Davis (LAL) - Questionable"],
            confidence=0.80,
            rationale="Celtics frontcourt cleared while Lakers monitor Anthony Davis ankle.",
            fallback_used=False,
        )
        self.calls: list[tuple[str, str, int]] = []

    def analyze_matchup(
        self,
        *,
        home_team: str,
        away_team: str,
        articles: Sequence[NewsArticle],
    ) -> SentimentAnalysis:
        self.calls.append((home_team, away_team, len(articles)))
        return self._analysis

    def check_health(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "base_url": "http://mock-ollama:11434",
            "model": "huihui_ai/qwen3-abliterated:8b-v2",
            "model_available": True,
            "installed_models_count": 2,
        }


@pytest.fixture()
def stub_sentiment() -> StubSentimentAnalyzer:
    """Default positive-home stubbed Ollama sentiment adapter."""
    return StubSentimentAnalyzer()


@pytest.fixture()
def mock_api_sports_adapter(
    settings: SportsBettingSettings,
    sample_api_sports_teams_payload: dict[str, Any],
    sample_api_sports_standings_payload: dict[str, Any],
    sample_api_sports_stats_payload: dict[str, Any],
    sample_api_sports_games_payload: dict[str, Any],
) -> ApiSportsNbaAdapter:
    """ApiSportsNbaAdapter backed by deterministic httpx.MockTransport with zero real sleeps."""
    counter = {"remaining": 95}

    def handler(request: httpx.Request) -> httpx.Response:
        counter["remaining"] = max(15, counter["remaining"] - 1)
        headers = {
            "x-ratelimit-requests-remaining": str(counter["remaining"]),
            "x-ratelimit-requests-limit": "100",
            "X-RateLimit-Remaining": "9",
        }
        path = request.url.path
        if path.endswith("/teams"):
            return httpx.Response(200, json=sample_api_sports_teams_payload, headers=headers)
        if path.endswith("/standings"):
            return httpx.Response(200, json=sample_api_sports_standings_payload, headers=headers)
        if path.endswith("/teams/statistics"):
            return httpx.Response(200, json=sample_api_sports_stats_payload, headers=headers)
        if path.endswith("/games"):
            return httpx.Response(200, json=sample_api_sports_games_payload, headers=headers)
        return httpx.Response(404, json={"error": "not found"})

    return ApiSportsNbaAdapter(
        api_key=settings.api_sports_key,
        base_url=settings.api_sports_base_url,
        max_rpm=settings.api_sports_max_rpm,
        min_daily_remaining=settings.api_sports_min_daily_remaining,
        transport=httpx.MockTransport(handler),
        sleep_fn=lambda _sec: None,
    )


@pytest.fixture()
def mock_odds_adapter(
    settings: SportsBettingSettings,
    sample_odds_api_payload: list[dict[str, Any]],
) -> TheOddsApiAdapter:
    """TheOddsApiAdapter backed by deterministic httpx.MockTransport."""

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=sample_odds_api_payload,
            headers={
                "x-requests-remaining": "440",
                "x-requests-used": "60",
            },
        )

    return TheOddsApiAdapter(
        api_key=settings.the_odds_api_key,
        base_url=settings.odds_api_base_url,
        min_credits_remaining=settings.odds_api_min_credits_remaining,
        transport=httpx.MockTransport(handler),
    )


@pytest.fixture()
def mock_rss_adapter(
    sample_rss_feeds_map: dict[str, str],
) -> RssNewsAggregatorAdapter:
    """RssNewsAggregatorAdapter backed by deterministic ESPN/RealGM/Yahoo/CBS XML fixtures."""

    def handler(request: httpx.Request) -> httpx.Response:
        xml = sample_rss_feeds_map.get(str(request.url))
        if xml is None:
            return httpx.Response(404, text="not found")
        return httpx.Response(200, text=xml, headers={"content-type": "application/rss+xml"})

    return RssNewsAggregatorAdapter(
        feed_urls=list(sample_rss_feeds_map.keys()),
        lookback_hours=48,
        transport=httpx.MockTransport(handler),
    )


@pytest.fixture()
def sample_celtics_and_lakers() -> tuple[TeamStats, TeamStats]:
    """Two contrasting NBA teams for deterministic model/EV/settlement tests."""
    now = utc_now()
    celtics = TeamStats(
        team_id="2",
        name="Boston Celtics",
        abbreviation="BOS",
        conference="East",
        division="Atlantic",
        wins=20,
        losses=5,
        home_wins=12,
        home_losses=1,
        away_wins=8,
        away_losses=4,
        streak=4,
        ppg=120.5,
        oppg=109.0,
        point_diff=11.5,
        fg_pct=49.2,
        three_pt_pct=39.1,
        rebounds_pg=46.0,
        turnovers_pg=11.5,
        elo_rating=1660.0,
        games_played=25,
        last_game_date="2026-12-16",
        updated_at=now,
    )
    lakers = TeamStats(
        team_id="14",
        name="Los Angeles Lakers",
        abbreviation="LAL",
        conference="West",
        division="Pacific",
        wins=12,
        losses=13,
        home_wins=8,
        home_losses=5,
        away_wins=4,
        away_losses=8,
        streak=-2,
        ppg=112.0,
        oppg=114.5,
        point_diff=-2.5,
        fg_pct=46.8,
        three_pt_pct=35.2,
        rebounds_pg=43.2,
        turnovers_pg=14.1,
        elo_rating=1470.0,
        games_played=25,
        last_game_date="2026-12-18",
        updated_at=now,
    )
    return celtics, lakers


@pytest.fixture()
def test_client(
    settings: SportsBettingSettings,
    repo: DynamoDBBettingRepository,
    mock_api_sports_adapter: ApiSportsNbaAdapter,
    mock_odds_adapter: TheOddsApiAdapter,
    mock_rss_adapter: RssNewsAggregatorAdapter,
    stub_sentiment: StubSentimentAnalyzer,
) -> Iterator[TestClient]:
    """FastAPI TestClient wired to moto DynamoDB and stubbed external adapters."""
    fastapi_app = create_app(
        settings=settings,
        repository=repo,
        sports_data=mock_api_sports_adapter,
        odds_provider=mock_odds_adapter,
        news_aggregator=mock_rss_adapter,
        sentiment_analyzer=stub_sentiment,
    )
    with TestClient(fastapi_app) as client:
        yield client


def make_mock_ollama_transport(
    content_payload: dict[str, Any] | str,
    *,
    status_code: int = 200,
    timeout: bool = False,
) -> httpx.MockTransport:
    """Helper to build a mock Ollama /api/chat + /api/tags httpx transport."""

    def handler(request: httpx.Request) -> httpx.Response:
        if timeout:
            raise httpx.ReadTimeout("Simulated Ollama timeout")
        if request.url.path.endswith("/api/tags"):
            return httpx.Response(
                200,
                json={"models": [{"name": "huihui_ai/qwen3-abliterated:8b-v2"}]},
            )
        if request.url.path.endswith("/api/chat"):
            content = (
                json.dumps(content_payload)
                if isinstance(content_payload, dict)
                else content_payload
            )
            return httpx.Response(
                status_code,
                json={"message": {"role": "assistant", "content": content}},
            )
        return httpx.Response(404, json={"error": "not found"})

    return httpx.MockTransport(handler)


def reference_pregame_now() -> datetime:
    """Timestamp exactly 2 hours before the sample_odds_api_payload tip-off."""
    return datetime(2026, 12, 19, 20, 0, tzinfo=UTC) - timedelta(hours=2)
