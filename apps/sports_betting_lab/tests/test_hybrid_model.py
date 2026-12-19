"""Tests for bounded qwen3 sentiment, EV calculation, Quarter-Kelly sizing, and dry-run slate."""

from __future__ import annotations

from app.adapters.ollama_sentiment import OllamaSentimentAdapter
from app.adapters.rss_news import RssNewsAggregatorAdapter
from app.adapters.the_odds_api import TheOddsApiAdapter
from app.config import SportsBettingSettings
from app.engine.model import HybridPredictionEngine, compute_kelly_stake
from app.persistence.dynamodb_repo import DynamoDBBettingRepository
from app.schemas import BetStatus, NewsArticle, SentimentAnalysis, TeamStats
from app.services.evaluator import SlateEvaluatorService
from tests.conftest import (
    StubSentimentAnalyzer,
    make_mock_ollama_transport,
    reference_pregame_now,
)


def test_hybrid_engine_bounds_sentiment_and_caps_quarter_kelly_at_5_pct(
    sample_celtics_and_lakers: tuple[TeamStats, TeamStats],
    mock_odds_adapter: TheOddsApiAdapter,
) -> None:
    """Sentiment shift must stay within +/-0.05 and Quarter-Kelly stake within 5% of bankroll."""
    celtics, lakers = sample_celtics_and_lakers
    events = mock_odds_adapter.fetch_upcoming_odds()
    assert len(events) == 1

    engine = HybridPredictionEngine(
        home_court_elo_advantage=65.0,
        max_sentiment_prob_adjustment=0.05,
        kelly_fraction=0.25,
        max_stake_pct=0.05,
    )

    extreme_sentiment = SentimentAnalysis(
        home_sentiment_delta=1.0,
        away_sentiment_delta=-1.0,
        key_injuries_detected=["Lakers starters out"],
        confidence=1.0,
        rationale="Extreme positive home news",
    )

    result = engine.evaluate_matchup(
        event=events[0],
        home_team=celtics,
        away_team=lakers,
        sentiment=extreme_sentiment,
        bankroll=1000.0,
        available_bankroll=1000.0,
    )

    # Sentiment adjustment strictly capped at +0.05.
    assert result.sentiment_adjustment == 0.05
    assert abs((result.adjusted_home_prob - result.baseline_home_prob) - 0.05) < 1e-5
    assert result.best_candidate is not None
    assert result.best_candidate.ev > 0.03
    assert result.best_candidate.stake <= 50.0  # 5% of $1,000 bankroll cap

    # Explicit Kelly cap test on huge synthetic edge.
    kelly_frac, stake = compute_kelly_stake(
        model_prob=0.90,
        decimal_odds=2.50,
        bankroll=1000.0,
        available_bankroll=1000.0,
        kelly_fraction=0.25,
        max_stake_pct=0.05,
    )
    assert kelly_frac == 0.05
    assert stake == 50.0


def test_ollama_sentiment_adapter_parses_json_and_falls_back_on_timeout() -> None:
    """Ollama adapter validates JSON output and gracefully returns 0.0 on timeout."""
    articles = [
        NewsArticle(
            title="Anthony Davis questionable",
            link="https://example.com/1",
            source="espn.com",
            matched_teams=["Los Angeles Lakers"],
        )
    ]

    ok_adapter = OllamaSentimentAdapter(
        base_url="http://mock-ollama:11434",
        model="huihui_ai/qwen3-abliterated:8b-v2",
        transport=make_mock_ollama_transport(
            {
                "home_sentiment_delta": 0.4,
                "away_sentiment_delta": -0.5,
                "key_injuries_detected": ["Anthony Davis (LAL) - Questionable"],
                "confidence": 0.78,
                "rationale": "Lakers interior defense weakened.",
            }
        ),
    )
    parsed = ok_adapter.analyze_matchup(
        home_team="Boston Celtics",
        away_team="Los Angeles Lakers",
        articles=articles,
    )
    assert parsed.fallback_used is False
    assert parsed.home_sentiment_delta == 0.4
    assert parsed.away_sentiment_delta == -0.5
    assert parsed.confidence == 0.78

    timeout_adapter = OllamaSentimentAdapter(
        base_url="http://mock-ollama:11434",
        model="huihui_ai/qwen3-abliterated:8b-v2",
        transport=make_mock_ollama_transport({}, timeout=True),
    )
    fallback = timeout_adapter.analyze_matchup(
        home_team="Boston Celtics",
        away_team="Los Angeles Lakers",
        articles=articles,
    )
    assert fallback.fallback_used is True
    assert fallback.home_sentiment_delta == 0.0
    assert fallback.away_sentiment_delta == 0.0


def test_slate_evaluator_dry_run_and_live_write_with_dedup(
    settings: SportsBettingSettings,
    repo: DynamoDBBettingRepository,
    sample_celtics_and_lakers: tuple[TeamStats, TeamStats],
    mock_odds_adapter: TheOddsApiAdapter,
    mock_rss_adapter: RssNewsAggregatorAdapter,
    stub_sentiment: StubSentimentAnalyzer,
) -> None:
    """evaluate-slate --dry-run writes nothing; live run places bet once and records evaluation."""
    celtics, lakers = sample_celtics_and_lakers
    repo.batch_upsert_team_stats([celtics, lakers])
    repo.init_ledger_if_missing(starting_bankroll=1000.0, league="NBA")

    evaluator = SlateEvaluatorService(
        settings=settings,
        odds_provider=mock_odds_adapter,
        news_aggregator=mock_rss_adapter,
        sentiment_analyzer=stub_sentiment,
        repository=repo,
    )
    now = reference_pregame_now()

    dry_result = evaluator.run(dry_run=True, now=now)
    assert dry_result["dry_run"] is True
    assert dry_result["games_evaluated"] == 1
    assert dry_result["bets_placed"] == 1
    assert repo.list_bets_by_status(BetStatus.PENDING) == []
    assert repo.list_recent_evaluations(limit=10) == []

    live_result = evaluator.run(dry_run=False, now=now)
    assert live_result["bets_placed"] == 1
    pending = repo.list_bets_by_status(BetStatus.PENDING)
    assert len(pending) == 1
    assert pending[0].stake <= 50.0
    assert len(repo.list_recent_evaluations(limit=10)) == 1

    # Running again in same window must skip already-bet game.
    second_run = evaluator.run(dry_run=False, now=now)
    assert second_run["bets_placed"] == 0
    assert second_run["skipped_already_bet"] == 1
