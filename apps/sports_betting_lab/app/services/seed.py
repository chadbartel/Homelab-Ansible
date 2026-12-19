"""Idempotent NBA team stats seeding and bankroll ledger initialization workflow."""

from __future__ import annotations

import logging
from typing import Any

from app.config import SportsBettingSettings
from app.engine.elo import initialize_elo
from app.ports import BettingRepositoryPort, SportsDataPort
from app.schemas import ApiStanding, ApiTeamSeasonStats, TeamStats, utc_now

logger = logging.getLogger(__name__)


class SeedTeamsService:
    """Seeds all 30 NBA teams and conditionally initializes the LEDGER#NBA bankroll."""

    def __init__(
        self,
        *,
        settings: SportsBettingSettings,
        sports_data: SportsDataPort,
        repository: BettingRepositoryPort,
    ) -> None:
        self._settings = settings
        self._sports_data = sports_data
        self._repository = repository

    def run(self) -> dict[str, Any]:
        """Fetch NBA franchises, standings, and team statistics and upsert into DynamoDB."""
        teams = self._sports_data.fetch_teams()
        standings_list = self._sports_data.fetch_standings(season=self._settings.nba_season)
        standings_by_id: dict[str, ApiStanding] = {s.team_id: s for s in standings_list}

        existing_by_id: dict[str, TeamStats] = {
            t.team_id: t for t in self._repository.list_team_stats(league="NBA")
        }

        seeded_teams: list[TeamStats] = []
        now = utc_now()
        for team_info in teams:
            standing = standings_by_id.get(
                team_info.team_id,
                ApiStanding(team_id=team_info.team_id),
            )
            stats: ApiTeamSeasonStats = self._sports_data.fetch_team_statistics(
                team_id=team_info.team_id,
                season=self._settings.nba_season,
            )
            total_games = standing.wins + standing.losses
            win_pct = (standing.wins / total_games) if total_games > 0 else 0.5
            elo = initialize_elo(win_pct=win_pct, point_diff=stats.point_diff)

            existing = existing_by_id.get(team_info.team_id)
            seeded_teams.append(
                TeamStats(
                    league="NBA",
                    team_id=team_info.team_id,
                    name=team_info.name,
                    abbreviation=team_info.abbreviation,
                    conference=standing.conference or team_info.conference,
                    division=standing.division or team_info.division,
                    wins=standing.wins,
                    losses=standing.losses,
                    home_wins=standing.home_wins,
                    home_losses=standing.home_losses,
                    away_wins=standing.away_wins,
                    away_losses=standing.away_losses,
                    streak=standing.streak,
                    ppg=stats.ppg,
                    oppg=stats.oppg,
                    point_diff=stats.point_diff,
                    fg_pct=stats.fg_pct,
                    three_pt_pct=stats.three_pt_pct,
                    rebounds_pg=stats.rebounds_pg,
                    turnovers_pg=stats.turnovers_pg,
                    elo_rating=elo,
                    games_played=max(stats.games_played, total_games),
                    last_game_date=existing.last_game_date if existing else None,
                    updated_at=now,
                )
            )

        self._repository.batch_upsert_team_stats(seeded_teams)
        ledger, ledger_created = self._repository.init_ledger_if_missing(
            starting_bankroll=self._settings.starting_bankroll,
            league="NBA",
        )

        if self._sports_data.last_quota is not None:
            self._repository.save_quota_snapshot(self._sports_data.last_quota)

        logger.info(
            "Seeded %d NBA teams (ledger_created=%s, bankroll=%.2f)",
            len(seeded_teams),
            ledger_created,
            ledger.current_bankroll,
        )
        return {
            "teams_seeded": len(seeded_teams),
            "ledger_created": ledger_created,
            "current_bankroll": ledger.current_bankroll,
            "quota": (
                self._sports_data.last_quota.model_dump(mode="json")
                if self._sports_data.last_quota
                else None
            ),
        }
