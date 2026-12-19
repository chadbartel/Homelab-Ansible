"""Post-game settlement, bankroll accounting, and Elo/team stats reconciliation."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.config import SportsBettingSettings
from app.engine.elo import update_elo_after_game
from app.ports import BettingRepositoryPort, SportsDataPort
from app.schemas import (
    ApiStanding,
    BankrollLedger,
    BetStatus,
    CompletedGameResult,
    MarketType,
    PaperBet,
    TeamStats,
    utc_now,
)
from app.teams import canonical_team_name

logger = logging.getLogger(__name__)


def grade_bet(
    *,
    bet: PaperBet,
    home_score: int,
    away_score: int,
) -> tuple[BetStatus, float]:
    """Grade an h2h or spreads paper bet and return (status, realized_pnl)."""
    if bet.market == MarketType.H2H:
        if home_score == away_score:
            return BetStatus.PUSH, 0.0
        selected_won = (
            home_score > away_score
            if bet.selection_side == "home"
            else away_score > home_score
        )
        if selected_won:
            return BetStatus.WON, round(bet.stake * (bet.decimal_odds - 1.0), 2)
        return BetStatus.LOST, round(-bet.stake, 2)

    line = bet.line if bet.line is not None else 0.0
    if bet.selection_side == "home":
        adjusted_margin = (home_score + line) - away_score
    else:
        adjusted_margin = (away_score + line) - home_score

    if abs(adjusted_margin) < 1e-9:
        return BetStatus.PUSH, 0.0
    if adjusted_margin > 0.0:
        return BetStatus.WON, round(bet.stake * (bet.decimal_odds - 1.0), 2)
    return BetStatus.LOST, round(-bet.stake, 2)


def _apply_team_game_result(
    *,
    team: TeamStats,
    points_for: int,
    points_against: int,
    is_home: bool,
    new_elo: float,
    game_date: str,
    now: datetime,
) -> TeamStats:
    """Update rolling team averages, splits, streak, and Elo after one completed game."""
    prev_games = max(0, team.games_played)
    new_games = prev_games + 1
    new_ppg = round(((team.ppg * prev_games) + points_for) / new_games, 2)
    new_oppg = round(((team.oppg * prev_games) + points_against) / new_games, 2)
    new_point_diff = round(new_ppg - new_oppg, 2)

    won = points_for > points_against
    wins = team.wins + (1 if won else 0)
    losses = team.losses + (0 if won else 1)
    home_wins = team.home_wins + (1 if (is_home and won) else 0)
    home_losses = team.home_losses + (1 if (is_home and not won) else 0)
    away_wins = team.away_wins + (1 if (not is_home and won) else 0)
    away_losses = team.away_losses + (1 if (not is_home and not won) else 0)

    if won:
        streak = (team.streak + 1) if team.streak >= 0 else 1
    else:
        streak = (team.streak - 1) if team.streak <= 0 else -1

    return team.model_copy(
        update={
            "wins": wins,
            "losses": losses,
            "home_wins": home_wins,
            "home_losses": home_losses,
            "away_wins": away_wins,
            "away_losses": away_losses,
            "streak": streak,
            "ppg": new_ppg,
            "oppg": new_oppg,
            "point_diff": new_point_diff,
            "elo_rating": new_elo,
            "games_played": new_games,
            "last_game_date": game_date,
            "updated_at": now,
        }
    )


class GameSettlementService:
    """Settles pending paper bets, updates LEDGER#NBA, and refreshes NBA team Elo/stats."""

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

    def run(
        self,
        *,
        target_dates: Sequence[str] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Fetch completed NBA games, grade pending tickets, update bankroll and team stats."""
        reference_now = now or utc_now()
        tz = ZoneInfo(self._settings.scheduler_timezone)
        if target_dates:
            dates = list(target_dates)
        else:
            today_et = reference_now.astimezone(tz).date()
            yesterday_et = today_et - timedelta(days=1)
            dates = [yesterday_et.isoformat(), today_et.isoformat()]

        completed_games: list[CompletedGameResult] = []
        seen_game_ids: set[str] = set()
        for game_date in dates:
            for game in self._sports_data.fetch_games_by_date(game_date=game_date):
                if game.game_id not in seen_game_ids:
                    seen_game_ids.add(game.game_id)
                    completed_games.append(game)

        pending_bets = self._repository.list_bets_by_status(BetStatus.PENDING)
        ledger = self._repository.get_ledger(league="NBA")
        if ledger is None:
            ledger, _ = self._repository.init_ledger_if_missing(
                starting_bankroll=self._settings.starting_bankroll,
                league="NBA",
            )

        games_by_matchup: dict[tuple[str, str], list[CompletedGameResult]] = {}
        for game in completed_games:
            key = (
                canonical_team_name(game.home_team_name),
                canonical_team_name(game.away_team_name),
            )
            games_by_matchup.setdefault(key, []).append(game)

        settled_bets: list[PaperBet] = []
        for bet in pending_bets:
            match_key = (
                canonical_team_name(bet.home_team),
                canonical_team_name(bet.away_team),
            )
            matched_game = self._match_game_for_bet(bet, games_by_matchup.get(match_key, []))
            if matched_game is None:
                continue

            status, pnl = grade_bet(
                bet=bet,
                home_score=matched_game.home_score,
                away_score=matched_game.away_score,
            )
            updated_bet = bet.model_copy(
                update={
                    "status": status,
                    "realized_pnl": pnl,
                    "final_home_score": matched_game.home_score,
                    "final_away_score": matched_game.away_score,
                    "settled_at": reference_now,
                }
            )
            self._repository.update_paper_bet(updated_bet)
            settled_bets.append(updated_bet)
            ledger = self._update_ledger(ledger=ledger, bet=updated_bet, now=reference_now)

        if settled_bets:
            self._repository.save_ledger(ledger)

        teams = self._repository.list_team_stats(league="NBA")
        teams_by_id: dict[str, TeamStats] = {t.team_id: t for t in teams}
        teams_by_name: dict[str, TeamStats] = {
            canonical_team_name(t.name): t for t in teams
        }

        teams_updated_ids: set[str] = set()
        for game in sorted(completed_games, key=lambda g: g.game_date):
            home = teams_by_id.get(game.home_team_id) or teams_by_name.get(
                canonical_team_name(game.home_team_name)
            )
            away = teams_by_id.get(game.away_team_id) or teams_by_name.get(
                canonical_team_name(game.away_team_name)
            )
            if home is None or away is None:
                continue

            # Idempotency guard: skip games already reflected on both teams' last_game_date.
            if (
                home.last_game_date is not None
                and home.last_game_date >= game.game_date
                and away.last_game_date is not None
                and away.last_game_date >= game.game_date
            ):
                continue

            new_home_elo, new_away_elo = update_elo_after_game(
                home_elo=home.elo_rating,
                away_elo=away.elo_rating,
                home_score=game.home_score,
                away_score=game.away_score,
                home_court_advantage=self._settings.home_court_elo_advantage,
            )
            updated_home = _apply_team_game_result(
                team=home,
                points_for=game.home_score,
                points_against=game.away_score,
                is_home=True,
                new_elo=new_home_elo,
                game_date=game.game_date,
                now=reference_now,
            )
            updated_away = _apply_team_game_result(
                team=away,
                points_for=game.away_score,
                points_against=game.home_score,
                is_home=False,
                new_elo=new_away_elo,
                game_date=game.game_date,
                now=reference_now,
            )
            teams_by_id[updated_home.team_id] = updated_home
            teams_by_id[updated_away.team_id] = updated_away
            teams_by_name[canonical_team_name(updated_home.name)] = updated_home
            teams_by_name[canonical_team_name(updated_away.name)] = updated_away
            teams_updated_ids.add(updated_home.team_id)
            teams_updated_ids.add(updated_away.team_id)

        standings_reconciled = 0
        try:
            standings = self._sports_data.fetch_standings(season=self._settings.nba_season)
            standings_by_id: dict[str, ApiStanding] = {s.team_id: s for s in standings}
            for tid, standing in standings_by_id.items():
                if tid not in teams_by_id:
                    continue
                current = teams_by_id[tid]
                teams_by_id[tid] = current.model_copy(
                    update={
                        "conference": standing.conference or current.conference,
                        "division": standing.division or current.division,
                        "wins": standing.wins,
                        "losses": standing.losses,
                        "home_wins": standing.home_wins,
                        "home_losses": standing.home_losses,
                        "away_wins": standing.away_wins,
                        "away_losses": standing.away_losses,
                        "streak": standing.streak,
                        "games_played": max(current.games_played, standing.wins + standing.losses),
                        "updated_at": reference_now,
                    }
                )
                teams_updated_ids.add(tid)
                standings_reconciled += 1
        except Exception as exc:
            logger.warning("Standings reconciliation skipped due to error: %s", exc)

        if teams_updated_ids:
            self._repository.batch_upsert_team_stats(
                [teams_by_id[tid] for tid in sorted(teams_updated_ids)]
            )

        if self._sports_data.last_quota is not None:
            self._repository.save_quota_snapshot(self._sports_data.last_quota)

        return {
            "dates_checked": dates,
            "completed_games_found": len(completed_games),
            "bets_settled": len(settled_bets),
            "teams_updated": len(teams_updated_ids),
            "standings_reconciled": standings_reconciled,
            "ledger": ledger.model_dump(mode="json"),
            "settled_bets": [b.model_dump(mode="json") for b in settled_bets],
        }

    def _match_game_for_bet(
        self,
        bet: PaperBet,
        candidates: Sequence[CompletedGameResult],
    ) -> CompletedGameResult | None:
        if not candidates:
            return None
        bet_date = bet.commence_time.date()
        for game in candidates:
            try:
                g_date = datetime.fromisoformat(game.game_date).date()
            except ValueError:
                return game
            if abs((g_date - bet_date).days) <= 1:
                return game
        return None

    def _update_ledger(
        self,
        *,
        ledger: BankrollLedger,
        bet: PaperBet,
        now: datetime,
    ) -> BankrollLedger:
        realized_pnl = round(ledger.realized_pnl + bet.realized_pnl, 2)
        current_bankroll = round(ledger.starting_bankroll + realized_pnl, 2)
        open_exposure = round(max(0.0, ledger.open_exposure - bet.stake), 2)
        peak_bankroll = max(ledger.peak_bankroll, current_bankroll)
        drawdown = (
            (peak_bankroll - current_bankroll) / peak_bankroll
            if peak_bankroll > 0.0
            else 0.0
        )
        max_drawdown = round(max(ledger.max_drawdown, drawdown), 6)

        wins = ledger.wins + (1 if bet.status == BetStatus.WON else 0)
        losses = ledger.losses + (1 if bet.status == BetStatus.LOST else 0)
        pushes = ledger.pushes + (1 if bet.status == BetStatus.PUSH else 0)

        return ledger.model_copy(
            update={
                "current_bankroll": current_bankroll,
                "open_exposure": open_exposure,
                "realized_pnl": realized_pnl,
                "wins": wins,
                "losses": losses,
                "pushes": pushes,
                "peak_bankroll": peak_bankroll,
                "max_drawdown": max_drawdown,
                "updated_at": now,
            }
        )
