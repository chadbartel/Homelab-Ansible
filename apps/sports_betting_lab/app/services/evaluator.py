"""Pre-game slate evaluation and paper-betting workflow."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from app.config import SportsBettingSettings
from app.engine.model import HybridPredictionEngine
from app.ports import (
    BettingRepositoryPort,
    NewsAggregatorPort,
    OddsProviderPort,
    SentimentAnalyzerPort,
)
from app.schemas import (
    BankrollLedger,
    BetStatus,
    GameEvaluation,
    PaperBet,
    TeamStats,
    utc_now,
)
from app.teams import canonical_team_name

logger = logging.getLogger(__name__)


class SlateEvaluatorService:
    """Evaluates upcoming NBA games in the pre-game window and places positive-EV paper bets."""

    def __init__(
        self,
        *,
        settings: SportsBettingSettings,
        odds_provider: OddsProviderPort,
        news_aggregator: NewsAggregatorPort,
        sentiment_analyzer: SentimentAnalyzerPort,
        repository: BettingRepositoryPort,
        engine: HybridPredictionEngine | None = None,
    ) -> None:
        self._settings = settings
        self._odds_provider = odds_provider
        self._news_aggregator = news_aggregator
        self._sentiment_analyzer = sentiment_analyzer
        self._repository = repository
        self._engine = engine or HybridPredictionEngine(
            home_court_elo_advantage=settings.home_court_elo_advantage,
            max_sentiment_prob_adjustment=settings.max_sentiment_prob_adjustment,
            kelly_fraction=settings.kelly_fraction,
            max_stake_pct=settings.max_stake_pct,
        )

    def run(
        self,
        *,
        dry_run: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Fetch live odds, score eligible games, record evaluations, and place paper bets."""
        reference_now = now or utc_now()
        tz = ZoneInfo(self._settings.scheduler_timezone)

        events = self._odds_provider.fetch_upcoming_odds()
        if not dry_run and self._odds_provider.last_quota is not None:
            self._repository.save_quota_snapshot(self._odds_provider.last_quota)

        teams = self._repository.list_team_stats(league="NBA")
        teams_by_name: dict[str, TeamStats] = {
            canonical_team_name(t.name): t for t in teams
        }

        ledger = self._repository.get_ledger(league="NBA")
        if ledger is None:
            if dry_run:
                ledger = BankrollLedger(
                    league="NBA",
                    starting_bankroll=self._settings.starting_bankroll,
                    current_bankroll=self._settings.starting_bankroll,
                    peak_bankroll=self._settings.starting_bankroll,
                    updated_at=reference_now,
                )
            else:
                ledger, _ = self._repository.init_ledger_if_missing(
                    starting_bankroll=self._settings.starting_bankroll,
                    league="NBA",
                )

        existing_bets = self._repository.list_all_bets()
        bet_game_ids = {bet.game_id for bet in existing_bets}

        recent_articles = self._news_aggregator.fetch_recent_news(now=reference_now)

        evaluations: list[GameEvaluation] = []
        placed_bets: list[PaperBet] = []
        skipped_window = 0
        skipped_already_bet = 0
        skipped_missing_teams = 0

        for event in events:
            hours_until_tip = (event.commence_time - reference_now).total_seconds() / 3600.0
            if (
                hours_until_tip < self._settings.pregame_window_min_hours
                or hours_until_tip > self._settings.pregame_window_max_hours
            ):
                skipped_window += 1
                continue

            if event.game_id in bet_game_ids:
                skipped_already_bet += 1
                continue

            home_name = canonical_team_name(event.home_team)
            away_name = canonical_team_name(event.away_team)
            home_stats = teams_by_name.get(home_name)
            away_stats = teams_by_name.get(away_name)
            if home_stats is None or away_stats is None:
                logger.warning(
                    "Skipping game %s (%s @ %s): missing team stats in DynamoDB",
                    event.game_id,
                    away_name,
                    home_name,
                )
                skipped_missing_teams += 1
                continue

            matched_articles = self._news_aggregator.match_articles_for_matchup(
                home_team=home_name,
                away_team=away_name,
                articles=recent_articles,
            )
            sentiment = self._sentiment_analyzer.analyze_matchup(
                home_team=home_name,
                away_team=away_name,
                articles=matched_articles,
            )

            model_result = self._engine.evaluate_matchup(
                event=event,
                home_team=home_stats,
                away_team=away_stats,
                sentiment=sentiment,
                bankroll=ledger.current_bankroll,
                available_bankroll=ledger.available_bankroll,
            )
            best = model_result.best_candidate

            decision: str = "PASS"
            pass_reason: str | None = None
            bet_id: str | None = None

            if best is None:
                pass_reason = "no_supported_markets"
            elif best.ev < self._settings.min_edge_threshold:
                pass_reason = (
                    f"ev_below_threshold ({best.ev:.4f} < {self._settings.min_edge_threshold:.4f})"
                )
            elif sentiment.confidence < self._settings.min_confidence:
                pass_reason = (
                    f"confidence_below_threshold "
                    f"({sentiment.confidence:.2f} < {self._settings.min_confidence:.2f})"
                )
            elif best.stake <= 0.0:
                pass_reason = "insufficient_available_bankroll"
            else:
                decision = "BET"
                bet_id = f"nba-{uuid.uuid4().hex[:12]}"
                bet = PaperBet(
                    bet_id=bet_id,
                    game_id=event.game_id,
                    league="NBA",
                    commence_time=event.commence_time,
                    home_team=home_name,
                    away_team=away_name,
                    home_team_id=home_stats.team_id,
                    away_team_id=away_stats.team_id,
                    market=best.market,
                    selection=best.selection,
                    selection_side=best.selection_side,
                    line=best.line,
                    bookmaker=best.bookmaker,
                    american_odds=best.american_odds,
                    decimal_odds=best.decimal_odds,
                    implied_probability=best.implied_probability,
                    devigged_probability=best.devigged_probability,
                    model_probability=best.model_probability,
                    ev=best.ev,
                    kelly_fraction=best.kelly_fraction,
                    stake=best.stake,
                    sentiment_score=model_result.sentiment_adjustment,
                    sentiment_rationale=sentiment.rationale,
                    key_injuries=sentiment.key_injuries_detected,
                    status=BetStatus.PENDING,
                    placed_at=reference_now,
                )
                placed_bets.append(bet)
                bet_game_ids.add(event.game_id)
                ledger.open_exposure = round(ledger.open_exposure + bet.stake, 2)
                ledger.updated_at = reference_now
                if not dry_run:
                    self._repository.put_paper_bet(bet)
                    self._repository.save_ledger(ledger)

            eval_date_et = event.commence_time.astimezone(tz).strftime("%Y-%m-%d")
            evaluation = GameEvaluation(
                league="NBA",
                eval_date=eval_date_et,
                game_id=event.game_id,
                commence_time=event.commence_time,
                home_team=home_name,
                away_team=away_name,
                baseline_home_prob=model_result.baseline_home_prob,
                sentiment_adjustment=model_result.sentiment_adjustment,
                adjusted_home_prob=model_result.adjusted_home_prob,
                best_market=best.market if best else None,
                best_selection=best.selection if best else None,
                best_line=best.line if best else None,
                best_bookmaker=best.bookmaker if best else None,
                best_decimal_odds=best.decimal_odds if best else None,
                best_implied_prob=best.implied_probability if best else None,
                best_devigged_prob=best.devigged_probability if best else None,
                computed_edge=best.ev if best else 0.0,
                confidence=sentiment.confidence,
                decision="BET" if decision == "BET" else "PASS",
                pass_reason=pass_reason,
                bet_id=bet_id,
                sentiment_rationale=sentiment.rationale,
                key_injuries=sentiment.key_injuries_detected,
                evaluated_at=reference_now,
            )
            evaluations.append(evaluation)
            if not dry_run:
                self._repository.put_game_evaluation(evaluation)

        return {
            "dry_run": dry_run,
            "events_fetched": len(events),
            "games_evaluated": len(evaluations),
            "bets_placed": len(placed_bets),
            "skipped_window": skipped_window,
            "skipped_already_bet": skipped_already_bet,
            "skipped_missing_teams": skipped_missing_teams,
            "placed_bets": [b.model_dump(mode="json") for b in placed_bets],
            "evaluations": [e.model_dump(mode="json") for e in evaluations],
            "quota": (
                self._odds_provider.last_quota.model_dump(mode="json")
                if self._odds_provider.last_quota
                else None
            ),
        }
