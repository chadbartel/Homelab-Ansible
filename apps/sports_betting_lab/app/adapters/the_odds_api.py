"""The Odds API v4 adapter enforcing strict credit-floor guardrails."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

import httpx

from app.schemas import (
    BookmakerMarket,
    MarketType,
    OddsEvent,
    OddsOutcome,
    QuotaExceededError,
    QuotaSnapshot,
    utc_now,
)
from app.teams import canonical_team_name

logger = logging.getLogger(__name__)

_ALLOWED_ENDPOINT = "/sports/basketball_nba/odds"


def _parse_int_header(headers: httpx.Headers, name: str) -> int | None:
    raw = headers.get(name)
    if raw is None:
        return None
    try:
        return int(str(raw).strip())
    except ValueError:
        return None


class TheOddsApiAdapter:
    """Client for The Odds API v4 NBA live odds (500 credits/month free tier).

    Guardrails:
    - Calls ONLY ``/sports/basketball_nba/odds`` (never ``/historical`` or ``/scores``).
    - Parses ``x-requests-remaining`` and ``x-requests-used`` on every call.
    - Halts cleanly via ``QuotaExceededError`` when remaining credits drop below
      ``min_credits_remaining`` (default 25).
    """

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = "https://api.the-odds-api.com/v4",
        min_credits_remaining: int = 25,
        timeout_seconds: float = 20.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._min_credits_remaining = max(0, min_credits_remaining)
        self._timeout_seconds = timeout_seconds
        self._transport = transport
        self._credits_remaining: int | None = None
        self._last_quota: QuotaSnapshot | None = None

    @property
    def last_quota(self) -> QuotaSnapshot | None:
        return self._last_quota

    def fetch_upcoming_odds(self) -> list[OddsEvent]:
        """Fetch full upcoming NBA slate odds for h2h and spreads (2 credits per call)."""
        if not self._api_key.strip():
            msg = "THE_ODDS_API_KEY is required to fetch upcoming NBA odds."
            raise ValueError(msg)

        if (
            self._credits_remaining is not None
            and self._credits_remaining < self._min_credits_remaining
        ):
            raise QuotaExceededError(
                "THE_ODDS_API",
                self._credits_remaining,
                self._min_credits_remaining,
            )

        url = f"{self._base_url}{_ALLOWED_ENDPOINT}"
        params = {
            "apiKey": self._api_key,
            "regions": "us",
            "markets": "h2h,spreads",
            "oddsFormat": "decimal",
            "dateFormat": "iso",
        }
        with httpx.Client(
            timeout=self._timeout_seconds,
            transport=self._transport,
        ) as client:
            response = client.get(url, params=params)
            response.raise_for_status()

        remaining = _parse_int_header(response.headers, "x-requests-remaining")
        used = _parse_int_header(response.headers, "x-requests-used")
        if remaining is not None:
            self._credits_remaining = remaining
            self._last_quota = QuotaSnapshot(
                provider="THE_ODDS_API",
                remaining=remaining,
                used=used,
                limit=(remaining + used) if used is not None else 500,
                updated_at=utc_now(),
            )
            logger.info(
                "The Odds API quota: credits_remaining=%s credits_used=%s",
                remaining,
                used,
            )
            if remaining < self._min_credits_remaining:
                raise QuotaExceededError(
                    "THE_ODDS_API",
                    remaining,
                    self._min_credits_remaining,
                )

        raw_events: list[dict[str, Any]] = response.json()
        events: list[OddsEvent] = []
        for raw in raw_events:
            if not isinstance(raw, dict):
                continue
            event_id = str(raw.get("id", "")).strip()
            commence_raw = str(raw.get("commence_time", "")).strip()
            if not event_id or not commence_raw:
                continue
            commence_time = datetime.fromisoformat(commence_raw.replace("Z", "+00:00"))
            home_team = canonical_team_name(str(raw.get("home_team", "")))
            away_team = canonical_team_name(str(raw.get("away_team", "")))

            markets: list[BookmakerMarket] = []
            for bm in raw.get("bookmakers", []):
                if not isinstance(bm, dict):
                    continue
                bookmaker_key = str(bm.get("title") or bm.get("key") or "unknown")
                for market_raw in bm.get("markets", []):
                    if not isinstance(market_raw, dict):
                        continue
                    market_key = str(market_raw.get("key") or "")
                    if market_key not in {MarketType.H2H.value, MarketType.SPREADS.value}:
                        continue
                    outcomes: list[OddsOutcome] = []
                    for out in market_raw.get("outcomes", []):
                        if not isinstance(out, dict):
                            continue
                        price = out.get("price")
                        if price is None or float(price) <= 1.0:
                            continue
                        point_val = out.get("point")
                        outcomes.append(
                            OddsOutcome(
                                name=canonical_team_name(str(out.get("name", ""))),
                                decimal_odds=float(price),
                                point=float(point_val) if point_val is not None else None,
                            )
                        )
                    if len(outcomes) >= 2:
                        markets.append(
                            BookmakerMarket(
                                bookmaker=bookmaker_key,
                                market=MarketType(market_key),
                                outcomes=outcomes,
                            )
                        )

            events.append(
                OddsEvent(
                    game_id=event_id,
                    commence_time=commence_time,
                    home_team=home_team,
                    away_team=away_team,
                    markets=markets,
                )
            )
        return events
