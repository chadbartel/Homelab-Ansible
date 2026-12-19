"""APScheduler runner pinned to America/New_York for NBA slate evaluation and settlement."""

from __future__ import annotations

import logging
from typing import Any
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from app.config import SportsBettingSettings
from app.schemas import QuotaExceededError
from app.services.evaluator import SlateEvaluatorService
from app.services.settlement import GameSettlementService

logger = logging.getLogger(__name__)


def build_cron_trigger(crontab: str, *, timezone: ZoneInfo) -> CronTrigger:
    """Build an APScheduler CronTrigger explicitly pinned to the configured timezone."""
    return CronTrigger.from_crontab(crontab, timezone=timezone)


class SportsBettingScheduler:
    """Manages recurring America/New_York jobs for pre-game analysis and morning settlement."""

    def __init__(
        self,
        *,
        settings: SportsBettingSettings,
        evaluator_service: SlateEvaluatorService,
        settlement_service: GameSettlementService,
    ) -> None:
        self._settings = settings
        self._evaluator = evaluator_service
        self._settlement = settlement_service
        self._timezone = ZoneInfo(settings.scheduler_timezone)
        self._scheduler = AsyncIOScheduler(timezone=self._timezone)
        self._started = False

    def _run_evaluate_job(self) -> None:
        try:
            result = self._evaluator.run(dry_run=False)
            logger.info(
                "Scheduled evaluate-slate complete: evaluated=%s bets_placed=%s",
                result["games_evaluated"],
                result["bets_placed"],
            )
        except QuotaExceededError as exc:
            logger.warning("Scheduled evaluate-slate paused by quota guard: %s", exc)
        except Exception as exc:
            logger.exception("Scheduled evaluate-slate failed: %s", exc)

    def _run_settle_job(self) -> None:
        try:
            result = self._settlement.run()
            logger.info(
                "Scheduled settle-games complete: settled=%s teams_updated=%s",
                result["bets_settled"],
                result["teams_updated"],
            )
        except QuotaExceededError as exc:
            logger.warning("Scheduled settle-games paused by quota guard: %s", exc)
        except Exception as exc:
            logger.exception("Scheduled settle-games failed: %s", exc)

    def start(self) -> None:
        if not self._settings.scheduler_enabled or self._started:
            return
        self._scheduler.add_job(
            self._run_evaluate_job,
            trigger=build_cron_trigger(
                self._settings.scheduler_evaluate_cron,
                timezone=self._timezone,
            ),
            id="evaluate_slate",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        self._scheduler.add_job(
            self._run_settle_job,
            trigger=build_cron_trigger(
                self._settings.scheduler_settle_cron,
                timezone=self._timezone,
            ),
            id="settle_games",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        self._scheduler.start()
        self._started = True

    def shutdown(self) -> None:
        if self._started:
            self._scheduler.shutdown(wait=False)
            self._started = False

    def status(self) -> dict[str, Any]:
        jobs = []
        if self._started:
            for job in self._scheduler.get_jobs():
                jobs.append(
                    {
                        "id": job.id,
                        "next_run_time": (
                            job.next_run_time.isoformat() if job.next_run_time else None
                        ),
                    }
                )
        return {
            "enabled": self._settings.scheduler_enabled,
            "running": self._started,
            "timezone": self._settings.scheduler_timezone,
            "evaluate_cron": self._settings.scheduler_evaluate_cron,
            "settle_cron": self._settings.scheduler_settle_cron,
            "jobs": jobs,
        }
