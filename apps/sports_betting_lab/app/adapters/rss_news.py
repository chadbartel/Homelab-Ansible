"""NBA RSS news aggregator with deduplication, noise filtering, and alias matching."""

from __future__ import annotations

import calendar
import logging
import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

import feedparser
import httpx

from app.schemas import NewsArticle, utc_now
from app.teams import canonical_team_name, match_teams_in_text

logger = logging.getLogger(__name__)

_PUNDIT_NOISE_RE = re.compile(
    r"\b("
    r"best bets?|expert picks?|nba picks?|picks?\s+and\s+predictions?|"
    r"predictions?\s+and\s+picks?|power rankings?|against the spread|"
    r"parlay|prop bets?|betting odds|betting guide|odds,\s*picks|"
    r"fantasy (?:basketball )?rankings?|mock draft|lock of the (?:day|night)"
    r")\b",
    re.IGNORECASE,
)

_WHITESPACE_RE = re.compile(r"\s+")
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _normalize_title(title: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()
    return _WHITESPACE_RE.sub(" ", cleaned)


def _normalize_link(link: str) -> str:
    parsed = urlparse(link.strip())
    return f"{parsed.netloc.lower()}{parsed.path.rstrip('/')}".strip()


def _strip_html(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", _HTML_TAG_RE.sub(" ", text or "")).strip()


def _is_pundit_noise(title: str, summary: str) -> bool:
    combined = f"{title} {summary}"
    return bool(_PUNDIT_NOISE_RE.search(combined))


def _extract_published_at(entry: dict[str, object]) -> datetime | None:
    for key in ("published_parsed", "updated_parsed"):
        parsed_struct = entry.get(key)
        if parsed_struct is not None:
            try:
                ts = calendar.timegm(parsed_struct)  # type: ignore[arg-type]
                return datetime.fromtimestamp(ts, tz=UTC)
            except (TypeError, ValueError, OverflowError):
                continue
    return None


class RssNewsAggregatorAdapter:
    """Fetches, deduplicates, filters, and team-matches NBA RSS news feeds."""

    def __init__(
        self,
        *,
        feed_urls: Sequence[str],
        lookback_hours: int = 48,
        timeout_seconds: float = 15.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._feed_urls = list(feed_urls)
        self._lookback_hours = lookback_hours
        self._timeout_seconds = timeout_seconds
        self._transport = transport

    def fetch_recent_news(self, *, now: datetime | None = None) -> list[NewsArticle]:
        """Fetch all configured RSS feeds, deduplicate, filter pundit noise, and match teams."""
        reference_now = now or utc_now()
        cutoff = reference_now - timedelta(hours=self._lookback_hours)

        articles: list[NewsArticle] = []
        seen_titles: set[str] = set()
        seen_links: set[str] = set()

        with httpx.Client(
            timeout=self._timeout_seconds,
            follow_redirects=True,
            transport=self._transport,
        ) as client:
            for feed_url in self._feed_urls:
                try:
                    response = client.get(feed_url)
                    response.raise_for_status()
                    parsed = feedparser.parse(response.text)
                except Exception as exc:
                    logger.warning("Failed to fetch RSS feed %s: %s", feed_url, exc)
                    continue

                source_host = urlparse(feed_url).netloc.lower() or feed_url
                for entry in parsed.entries:
                    title = _strip_html(str(entry.get("title", "")))
                    link = str(entry.get("link", "")).strip()
                    summary = _strip_html(
                        str(entry.get("summary") or entry.get("description") or "")
                    )
                    if not title:
                        continue

                    norm_title = _normalize_title(title)
                    norm_link = _normalize_link(link) if link else ""
                    if norm_title in seen_titles or (norm_link and norm_link in seen_links):
                        continue

                    if _is_pundit_noise(title, summary):
                        continue

                    published_at = _extract_published_at(entry)
                    if published_at is not None and published_at < cutoff:
                        continue

                    matched_teams = match_teams_in_text(f"{title} {summary}")
                    seen_titles.add(norm_title)
                    if norm_link:
                        seen_links.add(norm_link)

                    articles.append(
                        NewsArticle(
                            title=title[:300],
                            link=link,
                            summary=summary[:500],
                            source=source_host,
                            published_at=published_at,
                            matched_teams=matched_teams,
                        )
                    )

        return articles

    def match_articles_for_matchup(
        self,
        *,
        home_team: str,
        away_team: str,
        articles: Sequence[NewsArticle],
    ) -> list[NewsArticle]:
        """Return deduplicated articles mentioning either competing NBA franchise."""
        targets = {
            canonical_team_name(home_team),
            canonical_team_name(away_team),
        }
        matched: list[NewsArticle] = []
        for article in articles:
            if targets.intersection(article.matched_teams):
                matched.append(article)
        return matched
