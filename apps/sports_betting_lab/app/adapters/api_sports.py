"""API-Sports NBA v2 adapter with free-tier rate limiting and daily quota guardrails."""

from __future__ import annotations

import logging
import time
from collections import deque
from collections.abc import Callable
from typing import Any

import httpx

from app.schemas import (
    ApiStanding,
    ApiTeamInfo,
    ApiTeamSeasonStats,
    CompletedGameResult,
    QuotaExceededError,
    QuotaSnapshot,
    utc_now,
)
from app.teams import canonical_team_name, resolve_canonical_team

logger = logging.getLogger(__name__)


def _parse_int_header(headers: httpx.Headers, *names: str) -> int | None:
    for name in names:
        raw = headers.get(name)
        if raw is None:
            continue
        try:
            return int(str(raw).strip())
        except ValueError:
            continue
    return None


def _safe_float(value: Any, default: float = 0.0) -> float:
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _safe_int(value: Any, default: int = 0) -> int:
    if value is None or value == "":
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


class ApiSportsNbaAdapter:
    """Client for API-Sports NBA v2 free tier (10 req/min, 100 req/day)."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = "https://v2.nba.api-sports.io",
        max_rpm: int = 8,
        min_daily_remaining: int = 10,
        timeout_seconds: float = 20.0,
        transport: httpx.BaseTransport | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._max_rpm = max(1, min(max_rpm, 10))
        self._min_daily_remaining = max(0, min_daily_remaining)
        self._timeout_seconds = timeout_seconds
        self._transport = transport
        self._sleep = sleep_fn
        self._monotonic = monotonic_fn
        self._request_timestamps: deque[float] = deque()
        self._daily_remaining: int | None = None
        self._last_quota: QuotaSnapshot | None = None

    @property
    def last_quota(self) -> QuotaSnapshot | None:
        return self._last_quota

    def _enforce_rate_limit(self) -> None:
        """Enforce <= max_rpm requests in any rolling 60-second window."""
        now = self._monotonic()
        while self._request_timestamps and (now - self._request_timestamps[0]) >= 60.0:
            self._request_timestamps.popleft()

        if len(self._request_timestamps) >= self._max_rpm:
            wait_seconds = 60.0 - (now - self._request_timestamps[0]) + 0.1
            if wait_seconds > 0:
                logger.info(
                    "API-Sports rate limiter pacing: sleeping %.2fs (cap=%d rpm)",
                    wait_seconds,
                    self._max_rpm,
                )
                self._sleep(wait_seconds)
            now = self._monotonic()
            while self._request_timestamps and (now - self._request_timestamps[0]) >= 60.0:
                self._request_timestamps.popleft()

        self._request_timestamps.append(self._monotonic())

    def _request_json(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self._api_key.strip():
            msg = "API_SPORTS_KEY is required to query API-Sports NBA endpoints."
            raise ValueError(msg)

        if (
            self._daily_remaining is not None
            and self._daily_remaining < self._min_daily_remaining
        ):
            raise QuotaExceededError(
                "API_SPORTS",
                self._daily_remaining,
                self._min_daily_remaining,
            )

        self._enforce_rate_limit()

        headers = {"x-apisports-key": self._api_key}
        url = f"{self._base_url}{path}"
        with httpx.Client(
            timeout=self._timeout_seconds,
            transport=self._transport,
        ) as client:
            response = client.get(url, headers=headers, params=params)
            response.raise_for_status()

        daily_remaining = _parse_int_header(
            response.headers,
            "x-ratelimit-requests-remaining",
        )
        minute_remaining = _parse_int_header(
            response.headers,
            "X-RateLimit-Remaining",
            "x-ratelimit-remaining",
        )
        daily_limit = _parse_int_header(
            response.headers,
            "x-ratelimit-requests-limit",
        )

        effective_remaining = daily_remaining
        if effective_remaining is not None:
            self._daily_remaining = effective_remaining
            used = (
                max(0, daily_limit - effective_remaining)
                if daily_limit is not None
                else None
            )
            self._last_quota = QuotaSnapshot(
                provider="API_SPORTS",
                remaining=effective_remaining,
                used=used,
                limit=daily_limit,
                updated_at=utc_now(),
            )
            logger.info(
                "API-Sports %s quota: daily_remaining=%s minute_remaining=%s",
                path,
                daily_remaining,
                minute_remaining,
            )
            if effective_remaining < self._min_daily_remaining:
                raise QuotaExceededError(
                    "API_SPORTS",
                    effective_remaining,
                    self._min_daily_remaining,
                )
        elif minute_remaining is not None:
            self._last_quota = QuotaSnapshot(
                provider="API_SPORTS",
                remaining=minute_remaining,
                used=None,
                limit=daily_limit,
                updated_at=utc_now(),
            )

        payload: dict[str, Any] = response.json()
        return payload

    def fetch_teams(self) -> list[ApiTeamInfo]:
        """Fetch standard NBA franchises (nbaFranchise=true and allStar=false)."""
        data = self._request_json("/teams")
        teams: list[ApiTeamInfo] = []
        for raw in data.get("response", []):
            if not isinstance(raw, dict):
                continue
            if not raw.get("nbaFranchise") or raw.get("allStar"):
                continue
            team_id = str(raw.get("id", "")).strip()
            raw_name = str(raw.get("name", "")).strip()
            if not team_id or not raw_name:
                continue
            canonical = resolve_canonical_team(raw_name)
            leagues = raw.get("leagues") or {}
            standard = leagues.get("standard") if isinstance(leagues, dict) else {}
            conference = (
                str(standard.get("conference") or "")
                if isinstance(standard, dict)
                else ""
            )
            division = (
                str(standard.get("division") or "")
                if isinstance(standard, dict)
                else ""
            )
            abbreviation = str(raw.get("code") or (canonical.abbreviation if canonical else ""))
            teams.append(
                ApiTeamInfo(
                    team_id=team_id,
                    name=canonical.canonical_name if canonical else raw_name,
                    abbreviation=abbreviation.upper(),
                    conference=conference or (canonical.conference if canonical else ""),
                    division=division or (canonical.division if canonical else ""),
                )
            )
        return teams

    def fetch_standings(self, *, season: int) -> list[ApiStanding]:
        """Fetch NBA standard standings for the given season year."""
        data = self._request_json(
            "/standings",
            params={"league": "standard", "season": str(season)},
        )
        standings: list[ApiStanding] = []
        for raw in data.get("response", []):
            if not isinstance(raw, dict):
                continue
            team = raw.get("team") or {}
            team_id = str(team.get("id", "")).strip()
            if not team_id:
                continue
            win_block = raw.get("win") or {}
            loss_block = raw.get("loss") or {}
            conf_block = raw.get("conference") or {}
            div_block = raw.get("division") or {}

            raw_streak = _safe_int(raw.get("streak"), 0)
            win_streak_flag = bool(raw.get("winStreak", True))
            signed_streak = raw_streak if win_streak_flag else -abs(raw_streak)

            standings.append(
                ApiStanding(
                    team_id=team_id,
                    conference=str(conf_block.get("name") or ""),
                    division=str(div_block.get("name") or ""),
                    wins=_safe_int(win_block.get("total"), 0),
                    losses=_safe_int(loss_block.get("total"), 0),
                    home_wins=_safe_int(win_block.get("home"), 0),
                    home_losses=_safe_int(loss_block.get("home"), 0),
                    away_wins=_safe_int(win_block.get("away"), 0),
                    away_losses=_safe_int(loss_block.get("away"), 0),
                    streak=signed_streak,
                )
            )
        return standings

    def fetch_team_statistics(self, *, team_id: str, season: int) -> ApiTeamSeasonStats:
        """Fetch season aggregate stats for one NBA team and normalize per-game rates."""
        data = self._request_json(
            "/teams/statistics",
            params={"id": str(team_id), "season": str(season)},
        )
        items = data.get("response", [])
        if not items or not isinstance(items[0], dict):
            return ApiTeamSeasonStats(team_id=str(team_id))

        raw = items[0]
        games = max(0, _safe_int(raw.get("games"), 0))
        if games == 0:
            return ApiTeamSeasonStats(team_id=str(team_id))

        points_total = _safe_float(raw.get("points"), 0.0)
        plus_minus_total = _safe_float(raw.get("plusMinus"), 0.0)
        rebounds_total = _safe_float(raw.get("totReb"), 0.0)
        turnovers_total = _safe_float(raw.get("turnovers"), 0.0)

        ppg = round(points_total / games, 2)
        point_diff = round(plus_minus_total / games, 2)
        oppg = round(ppg - point_diff, 2)

        return ApiTeamSeasonStats(
            team_id=str(team_id),
            games_played=games,
            ppg=ppg,
            oppg=oppg,
            point_diff=point_diff,
            fg_pct=round(_safe_float(raw.get("fgp"), 0.0), 2),
            three_pt_pct=round(_safe_float(raw.get("tpp"), 0.0), 2),
            rebounds_pg=round(rebounds_total / games, 2),
            turnovers_pg=round(turnovers_total / games, 2),
        )

    def fetch_games_by_date(self, *, game_date: str) -> list[CompletedGameResult]:
        """Fetch completed NBA games for YYYY-MM-DD."""
        data = self._request_json("/games", params={"date": game_date})
        results: list[CompletedGameResult] = []
        for raw in data.get("response", []):
            if not isinstance(raw, dict):
                continue
            status_block = raw.get("status") or {}
            status_long = str(status_block.get("long") or "")
            status_short = status_block.get("short")
            is_finished = status_short == 3 or status_long.lower() == "finished"
            if not is_finished:
                continue

            teams_block = raw.get("teams") or {}
            scores_block = raw.get("scores") or {}
            home_team = teams_block.get("home") or {}
            away_team = teams_block.get("visitors") or {}
            home_scores = scores_block.get("home") or {}
            away_scores = scores_block.get("visitors") or {}

            home_pts = home_scores.get("points")
            away_pts = away_scores.get("points")
            if home_pts is None or away_pts is None:
                continue

            raw_start = str((raw.get("date") or {}).get("start") or game_date)
            parsed_date = raw_start[:10] if len(raw_start) >= 10 else game_date

            results.append(
                CompletedGameResult(
                    game_id=str(raw.get("id", "")),
                    game_date=parsed_date,
                    home_team_id=str(home_team.get("id", "")),
                    home_team_name=canonical_team_name(str(home_team.get("name", ""))),
                    away_team_id=str(away_team.get("id", "")),
                    away_team_name=canonical_team_name(str(away_team.get("name", ""))),
                    home_score=_safe_int(home_pts),
                    away_score=_safe_int(away_pts),
                    status="Finished",
                )
            )
        return results
