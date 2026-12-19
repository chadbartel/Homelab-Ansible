"""Read-only FastAPI dashboard, JSON API endpoints, and lifespan scheduler."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app.adapters.api_sports import ApiSportsNbaAdapter
from app.adapters.ollama_sentiment import OllamaSentimentAdapter
from app.adapters.rss_news import RssNewsAggregatorAdapter
from app.adapters.the_odds_api import TheOddsApiAdapter
from app.config import SportsBettingSettings
from app.persistence.dynamodb_repo import DynamoDBBettingRepository
from app.ports import (
    BettingRepositoryPort,
    NewsAggregatorPort,
    OddsProviderPort,
    SentimentAnalyzerPort,
    SportsDataPort,
)
from app.scheduler.runner import SportsBettingScheduler
from app.schemas import BankrollLedger, BetStatus
from app.services.evaluator import SlateEvaluatorService
from app.services.settlement import GameSettlementService

logger = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"


def _configure_logging(log_dir: str) -> None:
    root = logging.getLogger("app")
    if root.handlers:
        return
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(fmt)
    root.addHandler(stream_handler)

    try:
        path = Path(log_dir)
        path.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(path / "sports_betting_lab.log", encoding="utf-8")
        file_handler.setFormatter(fmt)
        root.addHandler(file_handler)
    except OSError:
        pass


def create_app(
    *,
    settings: SportsBettingSettings | None = None,
    repository: BettingRepositoryPort | None = None,
    sports_data: SportsDataPort | None = None,
    odds_provider: OddsProviderPort | None = None,
    news_aggregator: NewsAggregatorPort | None = None,
    sentiment_analyzer: SentimentAnalyzerPort | None = None,
    scheduler: SportsBettingScheduler | None = None,
) -> FastAPI:
    """Create and wire the read-only FastAPI Sports Betting Lab dashboard."""
    cfg = settings or SportsBettingSettings()
    _configure_logging(cfg.log_dir)

    repo: BettingRepositoryPort = repository or DynamoDBBettingRepository(
        table_name=cfg.dynamodb_table_name,
        region_name=cfg.aws_region,
    )
    sports: SportsDataPort = sports_data or ApiSportsNbaAdapter(
        api_key=cfg.api_sports_key,
        base_url=cfg.api_sports_base_url,
        max_rpm=cfg.api_sports_max_rpm,
        min_daily_remaining=cfg.api_sports_min_daily_remaining,
    )
    odds: OddsProviderPort = odds_provider or TheOddsApiAdapter(
        api_key=cfg.the_odds_api_key,
        base_url=cfg.odds_api_base_url,
        min_credits_remaining=cfg.odds_api_min_credits_remaining,
    )
    news: NewsAggregatorPort = news_aggregator or RssNewsAggregatorAdapter(
        feed_urls=cfg.rss_feed_urls,
        lookback_hours=cfg.rss_lookback_hours,
    )
    sentiment: SentimentAnalyzerPort = sentiment_analyzer or OllamaSentimentAdapter(
        base_url=cfg.ollama_base_url,
        model=cfg.ollama_model,
        timeout_seconds=cfg.ollama_timeout_seconds,
    )

    evaluator_svc = SlateEvaluatorService(
        settings=cfg,
        odds_provider=odds,
        news_aggregator=news,
        sentiment_analyzer=sentiment,
        repository=repo,
    )
    settlement_svc = GameSettlementService(
        settings=cfg,
        sports_data=sports,
        repository=repo,
    )
    sched = scheduler or SportsBettingScheduler(
        settings=cfg,
        evaluator_service=evaluator_svc,
        settlement_service=settlement_svc,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        sched.start()
        try:
            yield
        finally:
            sched.shutdown()

    fastapi_app = FastAPI(
        title="Sports Betting Lab — NBA Paper-Betting Dashboard",
        version="0.1.0",
        lifespan=lifespan,
    )
    fastapi_app.state.settings = cfg
    fastapi_app.state.repository = repo
    fastapi_app.state.scheduler = sched
    fastapi_app.state.sentiment = sentiment

    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

    def _load_summary_payload() -> dict[str, Any]:
        ledger = repo.get_ledger(league="NBA") or BankrollLedger(
            league="NBA",
            starting_bankroll=cfg.starting_bankroll,
            current_bankroll=cfg.starting_bankroll,
            peak_bankroll=cfg.starting_bankroll,
        )
        pending_bets = repo.list_bets_by_status(BetStatus.PENDING)
        quotas = repo.list_quota_snapshots()
        teams = repo.list_team_stats(league="NBA")
        return {
            "league": "NBA",
            "season": cfg.nba_season,
            "paper_only": True,
            "ledger": {
                **ledger.model_dump(mode="json"),
                "roi_pct": round(ledger.roi_pct, 2),
                "available_bankroll": round(ledger.available_bankroll, 2),
            },
            "open_bets_count": len(pending_bets),
            "teams_tracked": len(teams),
            "quotas": [q.model_dump(mode="json") for q in quotas],
            "scheduler": sched.status(),
            "ollama": sentiment.check_health(),
        }

    @fastapi_app.get("/health")
    def health() -> dict[str, Any]:
        table_health = repo.verify_table()
        ollama_health = sentiment.check_health()
        sched_status = sched.status()
        db_ok = table_health.get("status") == "ok"
        ollama_ok = ollama_health.get("status") == "ok"
        return {
            "status": "ok" if db_ok else "degraded",
            "service": "sports-betting-lab",
            "paper_only": True,
            "dynamodb_ok": db_ok,
            "ollama_ok": ollama_ok,
            "dynamodb": table_health,
            "ollama": ollama_health,
            "scheduler_running": sched_status["running"],
        }

    @fastapi_app.get("/api/summary")
    def api_summary() -> dict[str, Any]:
        return _load_summary_payload()

    @fastapi_app.get("/api/teams")
    def api_teams() -> dict[str, Any]:
        teams = repo.list_team_stats(league="NBA")
        return {
            "league": "NBA",
            "count": len(teams),
            "teams": [t.model_dump(mode="json") for t in teams],
        }

    @fastapi_app.get("/api/bets")
    def api_bets(
        status: BetStatus | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        bets = repo.list_bets_by_status(status) if status is not None else repo.list_all_bets()
        sliced = bets[:limit]
        return {
            "count": len(sliced),
            "bets": [b.model_dump(mode="json") for b in sliced],
        }

    @fastapi_app.get("/api/evaluations")
    def api_evaluations(
        date: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        if date:
            evals = repo.list_evaluations_by_date(eval_date=date, league="NBA")[:limit]
        else:
            evals = repo.list_recent_evaluations(limit=limit, league="NBA")
        return {
            "count": len(evals),
            "evaluations": [e.model_dump(mode="json") for e in evals],
        }

    @fastapi_app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request) -> HTMLResponse:
        summary = _load_summary_payload()
        teams = repo.list_team_stats(league="NBA")
        bets = repo.list_all_bets()[:50]
        evaluations = repo.list_recent_evaluations(limit=30, league="NBA")
        return templates.TemplateResponse(
            request=request,
            name="dashboard.html",
            context={
                "settings": cfg,
                "summary": summary,
                "ledger": summary["ledger"],
                "quotas": summary["quotas"],
                "teams": teams,
                "bets": bets,
                "evaluations": evaluations,
            },
        )

    return fastapi_app
