"""Tests for idempotent NBA team seeding and conditional LEDGER#NBA creation."""

from __future__ import annotations

from app.adapters.api_sports import ApiSportsNbaAdapter
from app.config import SportsBettingSettings
from app.persistence.dynamodb_repo import DynamoDBBettingRepository
from app.services.seed import SeedTeamsService


def test_seed_teams_populates_30_franchises_and_preserves_existing_ledger(
    settings: SportsBettingSettings,
    repo: DynamoDBBettingRepository,
    mock_api_sports_adapter: ApiSportsNbaAdapter,
) -> None:
    """seed-teams must seed 30 NBA teams and never overwrite an existing bankroll on re-run."""
    service = SeedTeamsService(
        settings=settings,
        sports_data=mock_api_sports_adapter,
        repository=repo,
    )

    first_run = service.run()
    assert first_run["teams_seeded"] == 30
    assert first_run["ledger_created"] is True
    assert first_run["current_bankroll"] == 1000.0

    seeded_teams = repo.list_team_stats(league="NBA")
    assert len(seeded_teams) == 30
    assert all(1250.0 <= t.elo_rating <= 1750.0 for t in seeded_teams)
    assert all(t.ppg > 0.0 and t.oppg > 0.0 for t in seeded_teams)

    # Simulate bankroll progress after real paper betting activity.
    ledger = repo.get_ledger(league="NBA")
    assert ledger is not None
    mutated = ledger.model_copy(
        update={
            "current_bankroll": 1245.50,
            "realized_pnl": 245.50,
            "wins": 5,
            "losses": 2,
            "peak_bankroll": 1245.50,
        }
    )
    repo.save_ledger(mutated)

    # Re-run seed-teams and verify bankroll history is untouched.
    second_run = service.run()
    assert second_run["teams_seeded"] == 30
    assert second_run["ledger_created"] is False
    assert second_run["current_bankroll"] == 1245.50

    persisted_ledger = repo.get_ledger(league="NBA")
    assert persisted_ledger is not None
    assert persisted_ledger.current_bankroll == 1245.50
    assert persisted_ledger.wins == 5
    assert persisted_ledger.losses == 2
