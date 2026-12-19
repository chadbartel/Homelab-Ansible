"""Hybrid NBA matchup prediction, de-vigged EV pricing, and Quarter-Kelly sizing."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date

from app.engine.elo import elo_win_probability, rest_fatigue_elo_adjustment
from app.schemas import (
    CandidateBet,
    MarketType,
    OddsEvent,
    SentimentAnalysis,
    TeamStats,
)
from app.teams import canonical_team_name

NBA_MARGIN_STD_DEV = 11.5
ELO_POINTS_PER_SPREAD_POINT = 25.0


def decimal_to_american(decimal_odds: float) -> int:
    """Convert decimal odds (> 1.0) to standard American integer odds."""
    if decimal_odds <= 1.0:
        msg = f"decimal_odds must be > 1.0, got {decimal_odds}"
        raise ValueError(msg)
    if decimal_odds >= 2.0:
        return round((decimal_odds - 1.0) * 100.0)
    return round(-100.0 / (decimal_odds - 1.0))


def devig_two_way(odds_a: float, odds_b: float) -> tuple[float, float]:
    """Compute de-vigged fair implied probabilities for a two-way sportsbook market."""
    raw_a = 1.0 / odds_a
    raw_b = 1.0 / odds_b
    overround = raw_a + raw_b
    if overround <= 0.0:
        return 0.5, 0.5
    return raw_a / overround, raw_b / overround


def compute_expected_value(*, model_prob: float, decimal_odds: float) -> float:
    """Return expected value per $1 staked: p * (odds - 1) - (1 - p) == p * odds - 1."""
    return (model_prob * decimal_odds) - 1.0


def compute_kelly_stake(
    *,
    model_prob: float,
    decimal_odds: float,
    bankroll: float,
    available_bankroll: float,
    kelly_fraction: float = 0.25,
    max_stake_pct: float = 0.05,
) -> tuple[float, float]:
    """Compute fractional Kelly fraction and dollar stake capped at max_stake_pct."""
    net_odds = decimal_odds - 1.0
    if net_odds <= 0.0 or bankroll <= 0.0 or available_bankroll <= 0.0:
        return 0.0, 0.0

    full_kelly = ((net_odds * model_prob) - (1.0 - model_prob)) / net_odds
    if full_kelly <= 0.0:
        return 0.0, 0.0

    scaled_fraction = min(kelly_fraction * full_kelly, max_stake_pct)
    raw_stake = bankroll * scaled_fraction
    capped_stake = min(raw_stake, available_bankroll)
    return round(scaled_fraction, 6), round(max(0.0, capped_stake), 2)


def _normal_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


@dataclass(frozen=True, slots=True)
class MatchupModelResult:
    """Combined statistical baseline, bounded sentiment adjustment, and best market candidate."""

    baseline_home_prob: float
    sentiment_adjustment: float
    adjusted_home_prob: float
    expected_home_margin: float
    best_candidate: CandidateBet | None


class HybridPredictionEngine:
    """Combines deterministic NBA Elo/stats baseline with bounded Ollama qwen3 sentiment."""

    def __init__(
        self,
        *,
        home_court_elo_advantage: float = 65.0,
        max_sentiment_prob_adjustment: float = 0.05,
        kelly_fraction: float = 0.25,
        max_stake_pct: float = 0.05,
    ) -> None:
        self._home_court_elo_advantage = home_court_elo_advantage
        self._max_sentiment_prob_adjustment = max_sentiment_prob_adjustment
        self._kelly_fraction = kelly_fraction
        self._max_stake_pct = max_stake_pct

    def compute_baseline(
        self,
        *,
        home_team: TeamStats,
        away_team: TeamStats,
        game_date: date,
    ) -> tuple[float, float]:
        """Return (baseline_home_win_prob, expected_home_margin) from Elo, point diff, and rest."""
        point_diff_elo_bonus = (home_team.point_diff - away_team.point_diff) * 4.0
        rest_diff_elo = rest_fatigue_elo_adjustment(
            last_game_date=home_team.last_game_date,
            game_date=game_date,
        ) - rest_fatigue_elo_adjustment(
            last_game_date=away_team.last_game_date,
            game_date=game_date,
        )
        effective_home_elo = home_team.elo_rating + point_diff_elo_bonus + rest_diff_elo
        baseline_prob = elo_win_probability(
            home_elo=effective_home_elo,
            away_elo=away_team.elo_rating,
            home_court_advantage=self._home_court_elo_advantage,
        )
        elo_edge = (effective_home_elo + self._home_court_elo_advantage) - away_team.elo_rating
        expected_margin = elo_edge / ELO_POINTS_PER_SPREAD_POINT
        return round(baseline_prob, 6), round(expected_margin, 3)

    def bound_sentiment_adjustment(self, sentiment: SentimentAnalysis) -> float:
        """Convert LLM home/away deltas into a strictly bounded home probability shift."""
        if sentiment.fallback_used:
            return 0.0
        net_delta = sentiment.home_sentiment_delta - sentiment.away_sentiment_delta
        raw_shift = (net_delta / 2.0) * self._max_sentiment_prob_adjustment * sentiment.confidence
        clamped = max(
            -self._max_sentiment_prob_adjustment,
            min(self._max_sentiment_prob_adjustment, raw_shift),
        )
        return round(clamped, 6)

    def spread_cover_probability(
        self,
        *,
        expected_home_margin: float,
        side: str,
        line: float,
    ) -> float:
        """Estimate probability that selected side covers its point spread."""
        # For home with spread L (e.g. -4.5): covers when home_margin + L > 0 -> home_margin > -L
        # For away with spread L (e.g. +4.5): covers when -home_margin + L > 0 -> home_margin < L
        if side == "home":
            z = (expected_home_margin + line) / NBA_MARGIN_STD_DEV
            prob = _normal_cdf(z)
        else:
            z = (line - expected_home_margin) / NBA_MARGIN_STD_DEV
            prob = _normal_cdf(z)
        return max(0.02, min(0.98, prob))

    def evaluate_matchup(
        self,
        *,
        event: OddsEvent,
        home_team: TeamStats,
        away_team: TeamStats,
        sentiment: SentimentAnalysis,
        bankroll: float,
        available_bankroll: float,
    ) -> MatchupModelResult:
        """Score every available h2h/spreads market outcome and pick the best EV candidate."""
        game_date = event.commence_time.date()
        baseline_home_prob, base_margin = self.compute_baseline(
            home_team=home_team,
            away_team=away_team,
            game_date=game_date,
        )
        sentiment_adj = self.bound_sentiment_adjustment(sentiment)
        adjusted_home_prob = round(
            max(0.02, min(0.98, baseline_home_prob + sentiment_adj)),
            6,
        )
        adjusted_away_prob = round(1.0 - adjusted_home_prob, 6)
        adjusted_margin = round(base_margin + (sentiment_adj * 12.0), 3)

        home_canonical = canonical_team_name(event.home_team)
        away_canonical = canonical_team_name(event.away_team)

        candidates: list[CandidateBet] = []
        for market in event.markets:
            home_outcome = next(
                (o for o in market.outcomes if canonical_team_name(o.name) == home_canonical),
                None,
            )
            away_outcome = next(
                (o for o in market.outcomes if canonical_team_name(o.name) == away_canonical),
                None,
            )
            if home_outcome is None or away_outcome is None:
                continue

            fair_home, fair_away = devig_two_way(
                home_outcome.decimal_odds,
                away_outcome.decimal_odds,
            )

            pairs = [
                ("home", home_canonical, home_outcome, fair_home),
                ("away", away_canonical, away_outcome, fair_away),
            ]
            for side, selection_name, outcome, fair_prob in pairs:
                if market.market == MarketType.H2H:
                    model_prob = adjusted_home_prob if side == "home" else adjusted_away_prob
                else:
                    if outcome.point is None:
                        continue
                    model_prob = self.spread_cover_probability(
                        expected_home_margin=adjusted_margin,
                        side=side,
                        line=outcome.point,
                    )

                raw_implied = 1.0 / outcome.decimal_odds
                ev = compute_expected_value(
                    model_prob=model_prob,
                    decimal_odds=outcome.decimal_odds,
                )
                kelly_frac, stake = compute_kelly_stake(
                    model_prob=model_prob,
                    decimal_odds=outcome.decimal_odds,
                    bankroll=bankroll,
                    available_bankroll=available_bankroll,
                    kelly_fraction=self._kelly_fraction,
                    max_stake_pct=self._max_stake_pct,
                )
                candidates.append(
                    CandidateBet(
                        market=market.market,
                        selection=selection_name,
                        selection_side="home" if side == "home" else "away",
                        line=outcome.point,
                        bookmaker=market.bookmaker,
                        decimal_odds=round(outcome.decimal_odds, 4),
                        american_odds=decimal_to_american(outcome.decimal_odds),
                        implied_probability=round(raw_implied, 6),
                        devigged_probability=round(fair_prob, 6),
                        model_probability=round(model_prob, 6),
                        ev=round(ev, 6),
                        kelly_fraction=kelly_frac,
                        stake=stake,
                    )
                )

        best_candidate = max(candidates, key=lambda c: c.ev) if candidates else None
        return MatchupModelResult(
            baseline_home_prob=baseline_home_prob,
            sentiment_adjustment=sentiment_adj,
            adjusted_home_prob=adjusted_home_prob,
            expected_home_margin=adjusted_margin,
            best_candidate=best_candidate,
        )
