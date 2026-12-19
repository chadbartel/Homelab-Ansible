"""Application settings loaded from environment variables."""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_RSS_FEEDS = (
    "https://www.espn.com/espn/rss/nba/news,"
    "https://basketball.realgm.com/rss/wiretap/0/0.xml,"
    "https://sports.yahoo.com/nba/rss/,"
    "https://www.cbssports.com/rss/headlines/nba/"
)


class SportsBettingSettings(BaseSettings):
    """Typed runtime configuration for the NBA Sports Betting Lab."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    aws_region: str = Field(default="us-west-2", alias="AWS_REGION")
    dynamodb_table_name: str = Field(default="sports-betting-lab", alias="DYNAMODB_TABLE_NAME")

    api_sports_key: str = Field(default="", alias="API_SPORTS_KEY")
    api_sports_base_url: str = Field(
        default="https://v2.nba.api-sports.io",
        alias="API_SPORTS_BASE_URL",
    )
    api_sports_max_rpm: int = Field(default=8, ge=1, le=10, alias="API_SPORTS_MAX_RPM")
    api_sports_min_daily_remaining: int = Field(
        default=10,
        ge=0,
        alias="API_SPORTS_MIN_DAILY_REMAINING",
    )

    the_odds_api_key: str = Field(default="", alias="THE_ODDS_API_KEY")
    odds_api_base_url: str = Field(
        default="https://api.the-odds-api.com/v4",
        alias="ODDS_API_BASE_URL",
    )
    odds_api_min_credits_remaining: int = Field(
        default=25,
        ge=0,
        alias="ODDS_API_MIN_CREDITS_REMAINING",
    )

    nba_season: int = Field(default=2026, ge=2020, le=2050, alias="NBA_SEASON")

    ollama_base_url: str = Field(default="http://ollama:11434", alias="OLLAMA_BASE_URL")
    ollama_model: str = Field(
        default="huihui_ai/qwen3-abliterated:8b-v2",
        alias="OLLAMA_MODEL",
    )
    ollama_timeout_seconds: float = Field(
        default=90.0,
        gt=0.0,
        alias="OLLAMA_TIMEOUT_SECONDS",
    )

    rss_feeds: str = Field(default=DEFAULT_RSS_FEEDS, alias="RSS_FEEDS")
    rss_lookback_hours: int = Field(default=48, ge=1, le=168, alias="RSS_LOOKBACK_HOURS")

    starting_bankroll: float = Field(default=1000.0, gt=0.0, alias="STARTING_BANKROLL")
    min_edge_threshold: float = Field(default=0.03, ge=0.0, le=0.5, alias="MIN_EDGE_THRESHOLD")
    min_confidence: float = Field(default=0.55, ge=0.0, le=1.0, alias="MIN_CONFIDENCE")
    max_stake_pct: float = Field(default=0.05, gt=0.0, le=0.25, alias="MAX_STAKE_PCT")
    kelly_fraction: float = Field(default=0.25, gt=0.0, le=1.0, alias="KELLY_FRACTION")
    max_sentiment_prob_adjustment: float = Field(
        default=0.05,
        ge=0.0,
        le=0.15,
        alias="MAX_SENTIMENT_PROB_ADJUSTMENT",
    )
    home_court_elo_advantage: float = Field(
        default=65.0,
        ge=0.0,
        le=200.0,
        alias="HOME_COURT_ELO_ADVANTAGE",
    )
    pregame_window_min_hours: float = Field(
        default=1.0,
        ge=0.0,
        alias="PREGAME_WINDOW_MIN_HOURS",
    )
    pregame_window_max_hours: float = Field(
        default=4.0,
        gt=0.0,
        alias="PREGAME_WINDOW_MAX_HOURS",
    )

    scheduler_enabled: bool = Field(default=True, alias="SCHEDULER_ENABLED")
    scheduler_timezone: str = Field(default="America/New_York", alias="SCHEDULER_TIMEZONE")
    scheduler_evaluate_cron: str = Field(
        default="0 14,17,20 * * *",
        alias="SCHEDULER_EVALUATE_CRON",
    )
    scheduler_settle_cron: str = Field(default="0 6 * * *", alias="SCHEDULER_SETTLE_CRON")
    log_dir: str = Field(default="/app/logs", alias="LOG_DIR")

    @property
    def rss_feed_urls(self) -> list[str]:
        """Return configured non-empty RSS feed URLs."""
        return [url.strip() for url in self.rss_feeds.split(",") if url.strip()]
