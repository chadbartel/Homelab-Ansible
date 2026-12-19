"""NBA Elo rating initialization, rest fatigue adjustments, and MOV updates."""

from __future__ import annotations

from datetime import date

MIN_INITIAL_ELO = 1250.0
MAX_INITIAL_ELO = 1750.0
BASE_ELO = 1500.0


def initialize_elo(*, win_pct: float, point_diff: float) -> float:
    """Initialize team Elo from season win percentage and average point differential."""
    raw = BASE_ELO + (win_pct - 0.5) * 300.0 + point_diff * 8.0
    return round(max(MIN_INITIAL_ELO, min(MAX_INITIAL_ELO, raw)), 2)


def elo_win_probability(
    *,
    home_elo: float,
    away_elo: float,
    home_court_advantage: float = 65.0,
) -> float:
    """Compute home win probability from Elo ratings and home-court advantage."""
    diff = (home_elo + home_court_advantage) - away_elo
    return float(1.0 / (1.0 + (10.0 ** (-diff / 400.0))))


def rest_fatigue_elo_adjustment(
    *,
    last_game_date: str | None,
    game_date: date,
) -> float:
    """Derive Elo rest/back-to-back adjustment from team's last_game_date."""
    if not last_game_date:
        return 0.0
    try:
        prev = date.fromisoformat(last_game_date[:10])
    except ValueError:
        return 0.0
    days_between = (game_date - prev).days
    if days_between <= 1:
        return -35.0
    if days_between == 2:
        return 0.0
    return 15.0


def update_elo_after_game(
    *,
    home_elo: float,
    away_elo: float,
    home_score: int,
    away_score: int,
    home_court_advantage: float = 65.0,
    k_factor: float = 20.0,
) -> tuple[float, float]:
    """Update home and away Elo ratings with margin-of-victory scaling."""
    margin = home_score - away_score
    if margin == 0:
        return round(home_elo, 2), round(away_elo, 2)

    expected_home = elo_win_probability(
        home_elo=home_elo,
        away_elo=away_elo,
        home_court_advantage=home_court_advantage,
    )
    home_won = margin > 0
    winner_elo_diff = (
        (home_elo + home_court_advantage) - away_elo
        if home_won
        else away_elo - (home_elo + home_court_advantage)
    )
    denom = max(1.0, 7.5 + 0.006 * winner_elo_diff)
    mov_multiplier = ((abs(margin) + 3.0) ** 0.8) / denom
    actual_home = 1.0 if home_won else 0.0
    delta = k_factor * mov_multiplier * (actual_home - expected_home)

    return round(home_elo + delta, 2), round(away_elo - delta, 2)
