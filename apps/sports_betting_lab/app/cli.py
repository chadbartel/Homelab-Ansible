"""CLI entrypoint for Sports Betting Lab workflows (python -m app.cli <command>)."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Sequence
from typing import Any

from botocore.exceptions import ClientError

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
from app.schemas import QuotaExceededError
from app.services.evaluator import SlateEvaluatorService
from app.services.seed import SeedTeamsService
from app.services.settlement import GameSettlementService


def _build_default_dependencies(
    settings: SportsBettingSettings,
) -> tuple[
    BettingRepositoryPort,
    SportsDataPort,
    OddsProviderPort,
    NewsAggregatorPort,
    SentimentAnalyzerPort,
]:
    repo = DynamoDBBettingRepository(
        table_name=settings.dynamodb_table_name,
        region_name=settings.aws_region,
    )
    sports_data = ApiSportsNbaAdapter(
        api_key=settings.api_sports_key,
        base_url=settings.api_sports_base_url,
        max_rpm=settings.api_sports_max_rpm,
        min_daily_remaining=settings.api_sports_min_daily_remaining,
    )
    odds_provider = TheOddsApiAdapter(
        api_key=settings.the_odds_api_key,
        base_url=settings.odds_api_base_url,
        min_credits_remaining=settings.odds_api_min_credits_remaining,
    )
    news_aggregator = RssNewsAggregatorAdapter(
        feed_urls=settings.rss_feed_urls,
        lookback_hours=settings.rss_lookback_hours,
    )
    sentiment_analyzer = OllamaSentimentAdapter(
        base_url=settings.ollama_base_url,
        model=settings.ollama_model,
        timeout_seconds=settings.ollama_timeout_seconds,
    )
    return repo, sports_data, odds_provider, news_aggregator, sentiment_analyzer


def execute_command(
    args: argparse.Namespace,
    *,
    settings: SportsBettingSettings | None = None,
    repository: BettingRepositoryPort | None = None,
    sports_data: SportsDataPort | None = None,
    odds_provider: OddsProviderPort | None = None,
    news_aggregator: NewsAggregatorPort | None = None,
    sentiment_analyzer: SentimentAnalyzerPort | None = None,
) -> tuple[int, dict[str, Any]]:
    """Run a CLI subcommand and return (exit_code, result_payload)."""
    cfg = settings or SportsBettingSettings()
    if any(
        dep is None
        for dep in (repository, sports_data, odds_provider, news_aggregator, sentiment_analyzer)
    ):
        d_repo, d_sports, d_odds, d_news, d_sent = _build_default_dependencies(cfg)
        repo = repository or d_repo
        sports = sports_data or d_sports
        odds = odds_provider or d_odds
        news = news_aggregator or d_news
        sentiment = sentiment_analyzer or d_sent
    else:
        assert repository is not None
        assert sports_data is not None
        assert odds_provider is not None
        assert news_aggregator is not None
        assert sentiment_analyzer is not None
        repo = repository
        sports = sports_data
        odds = odds_provider
        news = news_aggregator
        sentiment = sentiment_analyzer

    if args.command == "verify-table":
        status = repo.verify_table()
        exit_code = 0 if status.get("status") == "ok" else 1
        return exit_code, status

    if args.command == "seed-teams":
        table_status = repo.verify_table()
        if table_status.get("status") != "ok":
            return 1, {"error": "DynamoDB table is not reachable", "table": table_status}
        seed_svc = SeedTeamsService(
            settings=cfg,
            sports_data=sports,
            repository=repo,
        )
        return 0, seed_svc.run()

    if args.command == "evaluate-slate":
        if not args.dry_run:
            table_status = repo.verify_table()
            if table_status.get("status") != "ok":
                return 1, {"error": "DynamoDB table is not reachable", "table": table_status}
        eval_svc = SlateEvaluatorService(
            settings=cfg,
            odds_provider=odds,
            news_aggregator=news,
            sentiment_analyzer=sentiment,
            repository=repo,
        )
        return 0, eval_svc.run(dry_run=bool(args.dry_run))

    if args.command == "settle-games":
        table_status = repo.verify_table()
        if table_status.get("status") != "ok":
            return 1, {"error": "DynamoDB table is not reachable", "table": table_status}
        settle_svc = GameSettlementService(
            settings=cfg,
            sports_data=sports,
            repository=repo,
        )
        target_dates = [args.date] if getattr(args, "date", None) else None
        return 0, settle_svc.run(target_dates=target_dates)

    return 2, {"error": f"Unknown command: {args.command}"}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli",
        description="Sports Betting Lab CLI (NBA DynamoDB + Ollama qwen3)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("verify-table", help="Verify DynamoDB table reachability and GSI status.")
    sub.add_parser("seed-teams", help="Seed 30 NBA teams and initialize LEDGER#NBA idempotently.")

    eval_cmd = sub.add_parser(
        "evaluate-slate",
        help="Analyze upcoming NBA games in pre-game window and place virtual paper bets.",
    )
    eval_cmd.add_argument(
        "--dry-run",
        action="store_true",
        help="Run full analysis and print proposed bets without writing to DynamoDB.",
    )

    settle_cmd = sub.add_parser(
        "settle-games",
        help="Settle completed NBA games, update LEDGER#NBA, and refresh team Elo/stats.",
    )
    settle_cmd.add_argument(
        "--date",
        type=str,
        default=None,
        help="Optional YYYY-MM-DD date override (defaults to yesterday and today in ET).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        exit_code, payload = execute_command(args)
        print(json.dumps(payload, indent=2, default=str))
        return exit_code
    except QuotaExceededError as exc:
        print(f"Quota safety floor triggered: {exc}", file=sys.stderr)
        return 2
    except ClientError as exc:
        print(f"AWS DynamoDB error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Command failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
