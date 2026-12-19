"""Tests for post-game bet settlement (h2h + spreads), bankroll drawdown, and Elo updates."""

from __future__ import annotations

from datetime import UTC, datetime

from app.adapters.api_sports import ApiSportsNbaAdapter
from app.config import SportsBettingSettings
from app.persistence.dynamodb_repo import DynamoDBBettingRepository
from app.schemas import BetStatus, MarketType, PaperBet, TeamStats, utc_now
from app.services.settlement import GameSettlementService, grade_bet


def _make_test_bet(
    *,
    bet_id: str,
    market: MarketType,
    selection: str,
    selection_side: str,
    line: float | None = None,
    decimal_odds: float = 1.91,
    american_odds: int = -110,
    stake: float = 40.0,
) -> PaperBet:
    return PaperBet(
        bet_id=bet_id,
        game_id="g1",
        commence_time=datetime(2026, 12, 18, 0, 30, tzinfo=UTC),
        home_team="Boston Celtics",
        away_team="Los Angeles Lakers",
        home_team_id="2",
        away_team_id="14",
        market=market,
        selection=selection,
        selection_side="home" if selection_side == "home" else "away",
        line=line,
        bookmaker="DraftKings",
        american_odds=american_odds,
        decimal_odds=decimal_odds,
        implied_probability=0.5236,
        devigged_probability=0.50,
        model_probability=0.58,
        ev=0.1078,
        kelly_fraction=0.03,
        stake=stake,
    )


def test_grade_bet_handles_h2h_and_spreads_won_lost_push() -> None:
    """Verify grading logic for h2h and spreads across WON, LOST, and PUSH outcomes."""
    h2h_win = _make_test_bet(
        bet_id="b1",
        market=MarketType.H2H,
        selection="Boston Celtics",
        selection_side="home",
        decimal_odds=1.80,
        american_odds=-125,
    )
    status, pnl = grade_bet(bet=h2h_win, home_score=118, away_score=110)
    assert status == BetStatus.WON
    assert pnl == 32.0

    spread_win = _make_test_bet(
        bet_id="b2",
        market=MarketType.SPREADS,
        selection="Boston Celtics",
        selection_side="home",
        line=-4.5,
    )
    status, pnl = grade_bet(bet=spread_win, home_score=118, away_score=110)
    assert status == BetStatus.WON
    assert pnl == 36.4

    spread_loss = _make_test_bet(
        bet_id="b3",
        market=MarketType.SPREADS,
        selection="Los Angeles Lakers",
        selection_side="away",
        line=4.5,
    )
    status, pnl = grade_bet(bet=spread_loss, home_score=118, away_score=110)
    assert status == BetStatus.LOST
    assert pnl == -40.0

    spread_push = _make_test_bet(
        bet_id="b4",
        market=MarketType.SPREADS,
        selection="Denver Nuggets",
        selection_side="home",
        line=-4.0,
    )
    status, pnl = grade_bet(bet=spread_push, home_score=104, away_score=100)
    assert status == BetStatus.PUSH
    assert pnl == 0.0


def test_settlement_service_updates_ledger_drawdown_and_team_elo_stats(
    settings: SportsBettingSettings,
    repo: DynamoDBBettingRepository,
    mock_api_sports_adapter: ApiSportsNbaAdapter,
    sample_celtics_and_lakers: tuple[TeamStats, TeamStats],
) -> None:
    """settle-games grades h2h/spreads tickets, updates bankroll/drawdown, and recalculates Elo."""
    celtics, lakers = sample_celtics_and_lakers
    nuggets = TeamStats(
        team_id="8",
        name="Denver Nuggets",
        abbreviation="DEN",
        conference="West",
        division="Northwest",
        wins=15,
        losses=10,
        ppg=115.0,
        oppg=111.0,
        point_diff=4.0,
        elo_rating=1560.0,
        games_played=25,
        last_game_date="2026-12-15",
        updated_at=utc_now(),
    )
    warriors = TeamStats(
        team_id="10",
        name="Golden State Warriors",
        abbreviation="GSW",
        conference="West",
        division="Pacific",
        wins=14,
        losses=11,
        ppg=114.0,
        oppg=112.0,
        point_diff=2.0,
        elo_rating=1520.0,
        games_played=25,
        last_game_date="2026-12-15",
        updated_at=utc_now(),
    )
    repo.batch_upsert_team_stats([celtics, lakers, nuggets, warriors])
    ledger, _ = repo.init_ledger_if_missing(starting_bankroll=1000.0, league="NBA")

    # Place 3 pending tickets: 1 losing h2h, 1 winning spread, 1 push spread.
    bet_loss = PaperBet(
        bet_id="bet-lal-ml",
        game_id="odds-1",
        commence_time=datetime(2026, 12, 18, 0, 30, tzinfo=UTC),
        home_team="Boston Celtics",
        away_team="Los Angeles Lakers",
        home_team_id="2",
        away_team_id="14",
        market=MarketType.H2H,
        selection="Los Angeles Lakers",
        selection_side="away",
        bookmaker="FanDuel",
        american_odds=130,
        decimal_odds=2.30,
        implied_probability=0.4348,
        devigged_probability=0.42,
        model_probability=0.48,
        ev=0.104,
        kelly_fraction=0.04,
        stake=50.0,
    )
    bet_win = PaperBet(
        bet_id="bet-bos-spread",
        game_id="odds-1b",
        commence_time=datetime(2026, 12, 18, 0, 30, tzinfo=UTC),
        home_team="Boston Celtics",
        away_team="Los Angeles Lakers",
        home_team_id="2",
        away_team_id="14",
        market=MarketType.SPREADS,
        selection="Boston Celtics",
        selection_side="home",
        line=-4.5,
        bookmaker="DraftKings",
        american_odds=-110,
        decimal_odds=1.91,
        implied_probability=0.5236,
        devigged_probability=0.50,
        model_probability=0.58,
        ev=0.1078,
        kelly_fraction=0.03,
        stake=30.0,
    )
    bet_push = PaperBet(
        bet_id="bet-den-push",
        game_id="odds-2",
        commence_time=datetime(2026, 12, 18, 3, 0, tzinfo=UTC),
        home_team="Denver Nuggets",
        away_team="Golden State Warriors",
        home_team_id="8",
        away_team_id="10",
        market=MarketType.SPREADS,
        selection="Denver Nuggets",
        selection_side="home",
        line=-4.0,
        bookmaker="DraftKings",
        american_odds=-110,
        decimal_odds=1.91,
        implied_probability=0.5236,
        devigged_probability=0.50,
        model_probability=0.56,
        ev=0.0696,
        kelly_fraction=0.02,
        stake=20.0,
    )
    for b in (bet_loss, bet_win, bet_push):
        repo.put_paper_bet(b)
    repo.save_ledger(ledger.model_copy(update={"open_exposure": 100.0}))

    initial_celtics_elo = celtics.elo_rating
    initial_lakers_elo = lakers.elo_rating

    service = GameSettlementService(
        settings=settings,
        sports_data=mock_api_sports_adapter,
        repository=repo,
    )
    summary = service.run(target_dates=["2026-12-18"])
    assert summary["bets_settled"] == 3

    assert repo.list_bets_by_status(BetStatus.PENDING) == []
    assert len(repo.list_bets_by_status(BetStatus.WON)) == 1
    assert len(repo.list_bets_by_status(BetStatus.LOST)) == 1
    assert len(repo.list_bets_by_status(BetStatus.PUSH)) == 1

    updated_ledger = repo.get_ledger(league="NBA")
    assert updated_ledger is not None
    # Net P&L = -50.0 + (30.0 * 0.91 = 27.3) + 0.0 = -22.7
    assert updated_ledger.realized_pnl == -22.7
    assert updated_ledger.current_bankroll == 977.3
    assert updated_ledger.open_exposure == 0.0
    assert updated_ledger.wins == 1
    assert updated_ledger.losses == 1
    assert updated_ledger.pushes == 1
    assert updated_ledger.max_drawdown > 0.0

    # Celtics beat Lakers 118-110 -> Celtics Elo increases, Lakers Elo decreases.
    updated_celtics = repo.get_team_stats(team_id="2")
    updated_lakers = repo.get_team_stats(team_id="14")
    assert updated_celtics is not None
    assert updated_lakers is not None
    assert updated_celtics.elo_rating > initial_celtics_elo
    assert updated_lakers.elo_rating < initial_lakers_elo
    assert updated_celtics.last_game_date == "2026-12-18"
    assert updated_lakers.last_game_date == "2026-12-18"
