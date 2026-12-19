"""Tests for RSS deduplication, undated CBS items, noise filtering, and alias matching."""

from __future__ import annotations

from datetime import UTC, datetime

from app.adapters.rss_news import RssNewsAggregatorAdapter


def test_rss_aggregator_dedups_filters_noise_handles_missing_dates_and_matches_aliases(
    mock_rss_adapter: RssNewsAggregatorAdapter,
) -> None:
    """Verify RSS parsing across ESPN, RealGM, Yahoo, and undated CBS Sports items."""
    ref_now = datetime(2026, 12, 19, 18, 0, tzinfo=UTC)
    articles = mock_rss_adapter.fetch_recent_news(now=ref_now)

    titles = [a.title for a in articles]

    # 1. Deduplicated across ESPN & RealGM (same Anthony Davis headline kept only once).
    assert sum("Anthony Davis" in t for t in titles) == 1

    # 2. Pundit noise ("Best Bets / Expert Picks" and "Power Rankings") filtered out.
    assert not any("Best Bets" in t for t in titles)
    assert not any("Power Rankings" in t for t in titles)

    # 3. Stale article (> 48h old Heat rumor) excluded.
    assert not any("Old Heat trade rumor" in t for t in titles)

    # 4. Undated CBS Sports item ("Sixers" alias -> Philadelphia 76ers) kept cleanly.
    cbs_items = [a for a in articles if "Tyrese Maxey" in a.title]
    assert len(cbs_items) == 1
    assert cbs_items[0].published_at is None
    assert "Philadelphia 76ers" in cbs_items[0].matched_teams

    # 5. Alias matching ("BOS" + "Celtics" and "Lakers") matches matchup accurately.
    matchup_articles = mock_rss_adapter.match_articles_for_matchup(
        home_team="Boston Celtics",
        away_team="Los Angeles Lakers",
        articles=articles,
    )
    assert len(matchup_articles) == 2
    assert any("Anthony Davis" in a.title for a in matchup_articles)
    assert any("Porzingis" in a.title for a in matchup_articles)
