"""Pydantic v2 domain schemas and DynamoDB entity models for Sports Betting Lab."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


def utc_now() -> datetime:
    """Return a timezone-aware UTC timestamp."""
    return datetime.now(UTC)


class QuotaExceededError(RuntimeError):
    """Raised when a free-tier external API falls below its configured quota safety floor."""

    def __init__(self, provider: str, remaining: int, floor: int) -> None:
        self.provider = provider
        self.remaining = remaining
        self.floor = floor
        super().__init__(
            f"{provider} quota floor reached: remaining={remaining} < floor={floor}"
        )


class BetStatus(StrEnum):
    """Lifecycle states for virtual paper bets."""

    PENDING = "PENDING"
    WON = "WON"
    LOST = "LOST"
    PUSH = "PUSH"


class MarketType(StrEnum):
    """Supported betting markets."""

    H2H = "h2h"
    SPREADS = "spreads"


class TeamStats(BaseModel):
    """Per-team NBA statistics and Elo rating stored under pk=LEAGUE#NBA, sk=TEAM#<team_id>."""

    model_config = ConfigDict(extra="ignore")

    league: str = "NBA"
    team_id: str
    name: str
    abbreviation: str
    conference: str = ""
    division: str = ""
    wins: int = 0
    losses: int = 0
    home_wins: int = 0
    home_losses: int = 0
    away_wins: int = 0
    away_losses: int = 0
    streak: int = 0
    ppg: float = 0.0
    oppg: float = 0.0
    point_diff: float = 0.0
    fg_pct: float = 0.0
    three_pt_pct: float = 0.0
    rebounds_pg: float = 0.0
    turnovers_pg: float = 0.0
    elo_rating: float = 1500.0
    games_played: int = 0
    last_game_date: str | None = None
    updated_at: datetime = Field(default_factory=utc_now)

    @property
    def win_pct(self) -> float:
        total = self.wins + self.losses
        if total == 0:
            return 0.5
        return self.wins / total


class PaperBet(BaseModel):
    """Virtual paper bet entity stored under pk=BET#<bet_id>, sk=META with gsi1 status index."""

    model_config = ConfigDict(extra="ignore")

    bet_id: str
    game_id: str
    league: str = "NBA"
    commence_time: datetime
    home_team: str
    away_team: str
    home_team_id: str
    away_team_id: str
    market: MarketType
    selection: str
    selection_side: Literal["home", "away"]
    line: float | None = None
    bookmaker: str
    american_odds: int
    decimal_odds: float
    implied_probability: float
    devigged_probability: float
    model_probability: float
    ev: float
    kelly_fraction: float
    stake: float
    sentiment_score: float = 0.0
    sentiment_rationale: str = ""
    key_injuries: list[str] = Field(default_factory=list)
    closing_decimal_odds: float | None = None
    clv: float | None = None
    final_home_score: int | None = None
    final_away_score: int | None = None
    status: BetStatus = BetStatus.PENDING
    realized_pnl: float = 0.0
    placed_at: datetime = Field(default_factory=utc_now)
    settled_at: datetime | None = None


class GameEvaluation(BaseModel):
    """Pre-game evaluation record for both bet and pass decisions (pk=EVAL#NBA#<YYYY-MM-DD>)."""

    model_config = ConfigDict(extra="ignore")

    league: str = "NBA"
    eval_date: str
    game_id: str
    commence_time: datetime
    home_team: str
    away_team: str
    baseline_home_prob: float
    sentiment_adjustment: float
    adjusted_home_prob: float
    best_market: MarketType | None = None
    best_selection: str | None = None
    best_line: float | None = None
    best_bookmaker: str | None = None
    best_decimal_odds: float | None = None
    best_implied_prob: float | None = None
    best_devigged_prob: float | None = None
    computed_edge: float = 0.0
    confidence: float = 0.0
    decision: Literal["BET", "PASS"] = "PASS"
    pass_reason: str | None = None
    bet_id: str | None = None
    sentiment_rationale: str = ""
    key_injuries: list[str] = Field(default_factory=list)
    evaluated_at: datetime = Field(default_factory=utc_now)


class BankrollLedger(BaseModel):
    """Virtual bankroll ledger stored under pk=LEDGER#NBA, sk=STATE."""

    model_config = ConfigDict(extra="ignore")

    league: str = "NBA"
    starting_bankroll: float = 1000.0
    current_bankroll: float = 1000.0
    open_exposure: float = 0.0
    realized_pnl: float = 0.0
    wins: int = 0
    losses: int = 0
    pushes: int = 0
    peak_bankroll: float = 1000.0
    max_drawdown: float = 0.0
    updated_at: datetime = Field(default_factory=utc_now)

    @property
    def roi_pct(self) -> float:
        if self.starting_bankroll <= 0.0:
            return 0.0
        return (self.realized_pnl / self.starting_bankroll) * 100.0

    @property
    def available_bankroll(self) -> float:
        return max(0.0, self.current_bankroll - self.open_exposure)


class QuotaSnapshot(BaseModel):
    """Latest observed free-tier API quota counters stored under pk=QUOTA#NBA."""

    model_config = ConfigDict(extra="ignore")

    provider: Literal["API_SPORTS", "THE_ODDS_API"]
    remaining: int | None = None
    used: int | None = None
    limit: int | None = None
    updated_at: datetime = Field(default_factory=utc_now)


class ApiTeamInfo(BaseModel):
    """Normalized NBA franchise record from API-Sports /teams."""

    team_id: str
    name: str
    abbreviation: str
    conference: str = ""
    division: str = ""


class ApiStanding(BaseModel):
    """Normalized NBA standings record from API-Sports /standings."""

    team_id: str
    conference: str = ""
    division: str = ""
    wins: int = 0
    losses: int = 0
    home_wins: int = 0
    home_losses: int = 0
    away_wins: int = 0
    away_losses: int = 0
    streak: int = 0


class ApiTeamSeasonStats(BaseModel):
    """Normalized season statistics from API-Sports /teams/statistics."""

    team_id: str
    games_played: int = 0
    ppg: float = 0.0
    oppg: float = 0.0
    point_diff: float = 0.0
    fg_pct: float = 0.0
    three_pt_pct: float = 0.0
    rebounds_pg: float = 0.0
    turnovers_pg: float = 0.0


class CompletedGameResult(BaseModel):
    """Completed NBA game score from API-Sports /games."""

    game_id: str
    game_date: str
    home_team_id: str
    home_team_name: str
    away_team_id: str
    away_team_name: str
    home_score: int
    away_score: int
    status: str = "Finished"


class OddsOutcome(BaseModel):
    """Single bookmaker outcome price and optional spread point."""

    name: str
    decimal_odds: float = Field(gt=1.0)
    point: float | None = None


class BookmakerMarket(BaseModel):
    """Single market (h2h or spreads) offered by one bookmaker."""

    bookmaker: str
    market: MarketType
    outcomes: list[OddsOutcome]


class OddsEvent(BaseModel):
    """Upcoming NBA event with available bookmaker markets from The Odds API."""

    game_id: str
    commence_time: datetime
    home_team: str
    away_team: str
    markets: list[BookmakerMarket] = Field(default_factory=list)


class NewsArticle(BaseModel):
    """Normalized RSS article matched to NBA teams."""

    title: str
    link: str
    summary: str = ""
    source: str
    published_at: datetime | None = None
    matched_teams: list[str] = Field(default_factory=list)


class SentimentAnalysis(BaseModel):
    """Validated structured sentiment output from local Ollama qwen3 model."""

    home_sentiment_delta: float = Field(default=0.0, ge=-1.0, le=1.0)
    away_sentiment_delta: float = Field(default=0.0, ge=-1.0, le=1.0)
    key_injuries_detected: list[str] = Field(default_factory=list)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    rationale: str = ""
    fallback_used: bool = False


class CandidateBet(BaseModel):
    """Evaluated positive- or negative-EV betting candidate for a single market outcome."""

    market: MarketType
    selection: str
    selection_side: Literal["home", "away"]
    line: float | None = None
    bookmaker: str
    decimal_odds: float
    american_odds: int
    implied_probability: float
    devigged_probability: float
    model_probability: float
    ev: float
    kelly_fraction: float
    stake: float
