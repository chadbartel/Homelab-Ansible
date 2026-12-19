"""SOLID typing.Protocol ports for external APIs, RSS, Ollama, and DynamoDB persistence."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, Protocol

from app.schemas import (
    ApiStanding,
    ApiTeamInfo,
    ApiTeamSeasonStats,
    BankrollLedger,
    BetStatus,
    CompletedGameResult,
    GameEvaluation,
    NewsArticle,
    OddsEvent,
    PaperBet,
    QuotaSnapshot,
    SentimentAnalysis,
    TeamStats,
)


class SportsDataPort(Protocol):
    """Port for fetching NBA team metadata, standings, team stats, and completed games."""

    @property
    def last_quota(self) -> QuotaSnapshot | None: ...

    def fetch_teams(self) -> list[ApiTeamInfo]: ...

    def fetch_standings(self, *, season: int) -> list[ApiStanding]: ...

    def fetch_team_statistics(self, *, team_id: str, season: int) -> ApiTeamSeasonStats: ...

    def fetch_games_by_date(self, *, game_date: str) -> list[CompletedGameResult]: ...


class OddsProviderPort(Protocol):
    """Port for fetching live upcoming NBA betting markets."""

    @property
    def last_quota(self) -> QuotaSnapshot | None: ...

    def fetch_upcoming_odds(self) -> list[OddsEvent]: ...


class NewsAggregatorPort(Protocol):
    """Port for fetching and filtering recent NBA RSS news articles."""

    def fetch_recent_news(self, *, now: datetime | None = None) -> list[NewsArticle]: ...

    def match_articles_for_matchup(
        self,
        *,
        home_team: str,
        away_team: str,
        articles: Sequence[NewsArticle],
    ) -> list[NewsArticle]: ...


class SentimentAnalyzerPort(Protocol):
    """Port for local LLM matchup sentiment and injury synthesis."""

    def analyze_matchup(
        self,
        *,
        home_team: str,
        away_team: str,
        articles: Sequence[NewsArticle],
    ) -> SentimentAnalysis: ...

    def check_health(self) -> dict[str, Any]: ...


class BettingRepositoryPort(Protocol):
    """Port for single-table DynamoDB persistence (zero Scan operations)."""

    def verify_table(self) -> dict[str, Any]: ...

    def upsert_team_stats(self, team: TeamStats) -> None: ...

    def batch_upsert_team_stats(self, teams: Sequence[TeamStats]) -> None: ...

    def get_team_stats(self, *, team_id: str, league: str = "NBA") -> TeamStats | None: ...

    def list_team_stats(self, *, league: str = "NBA") -> list[TeamStats]: ...

    def init_ledger_if_missing(
        self,
        *,
        starting_bankroll: float,
        league: str = "NBA",
    ) -> tuple[BankrollLedger, bool]: ...

    def get_ledger(self, *, league: str = "NBA") -> BankrollLedger | None: ...

    def save_ledger(self, ledger: BankrollLedger) -> None: ...

    def put_paper_bet(self, bet: PaperBet) -> None: ...

    def update_paper_bet(self, bet: PaperBet) -> None: ...

    def list_bets_by_status(self, status: BetStatus) -> list[PaperBet]: ...

    def list_all_bets(self) -> list[PaperBet]: ...

    def put_game_evaluation(self, evaluation: GameEvaluation) -> None: ...

    def list_evaluations_by_date(
        self,
        *,
        eval_date: str,
        league: str = "NBA",
    ) -> list[GameEvaluation]: ...

    def list_recent_evaluations(
        self,
        *,
        limit: int = 50,
        league: str = "NBA",
    ) -> list[GameEvaluation]: ...

    def save_quota_snapshot(self, quota: QuotaSnapshot) -> None: ...

    def list_quota_snapshots(self) -> list[QuotaSnapshot]: ...
