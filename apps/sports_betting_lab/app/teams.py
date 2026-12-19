"""Canonical NBA franchise metadata and team-alias matching helpers."""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class CanonicalNbaTeam:
    """Canonical representation of an NBA franchise and its common aliases."""

    canonical_name: str
    abbreviation: str
    conference: str
    division: str
    aliases: tuple[str, ...]


NBA_TEAMS: tuple[CanonicalNbaTeam, ...] = (
    CanonicalNbaTeam(
        "Atlanta Hawks", "ATL", "East", "Southeast", ("Atlanta Hawks", "Hawks", "ATL")
    ),
    CanonicalNbaTeam(
        "Boston Celtics", "BOS", "East", "Atlantic", ("Boston Celtics", "Celtics", "BOS")
    ),
    CanonicalNbaTeam(
        "Brooklyn Nets", "BKN", "East", "Atlantic", ("Brooklyn Nets", "Nets", "BKN", "BRK")
    ),
    CanonicalNbaTeam(
        "Charlotte Hornets", "CHA", "East", "Southeast", ("Charlotte Hornets", "Hornets", "CHA")
    ),
    CanonicalNbaTeam("Chicago Bulls", "CHI", "East", "Central", ("Chicago Bulls", "Bulls", "CHI")),
    CanonicalNbaTeam(
        "Cleveland Cavaliers",
        "CLE",
        "East",
        "Central",
        ("Cleveland Cavaliers", "Cavaliers", "Cavs", "CLE"),
    ),
    CanonicalNbaTeam(
        "Dallas Mavericks",
        "DAL",
        "West",
        "Southwest",
        ("Dallas Mavericks", "Mavericks", "Mavs", "DAL"),
    ),
    CanonicalNbaTeam(
        "Denver Nuggets", "DEN", "West", "Northwest", ("Denver Nuggets", "Nuggets", "DEN")
    ),
    CanonicalNbaTeam(
        "Detroit Pistons", "DET", "East", "Central", ("Detroit Pistons", "Pistons", "DET")
    ),
    CanonicalNbaTeam(
        "Golden State Warriors",
        "GSW",
        "West",
        "Pacific",
        ("Golden State Warriors", "Warriors", "Golden State", "GSW"),
    ),
    CanonicalNbaTeam(
        "Houston Rockets", "HOU", "West", "Southwest", ("Houston Rockets", "Rockets", "HOU")
    ),
    CanonicalNbaTeam(
        "Indiana Pacers", "IND", "East", "Central", ("Indiana Pacers", "Pacers", "IND")
    ),
    CanonicalNbaTeam(
        "LA Clippers",
        "LAC",
        "West",
        "Pacific",
        ("LA Clippers", "Los Angeles Clippers", "Clippers", "LAC"),
    ),
    CanonicalNbaTeam(
        "Los Angeles Lakers",
        "LAL",
        "West",
        "Pacific",
        ("Los Angeles Lakers", "LA Lakers", "Lakers", "LAL"),
    ),
    CanonicalNbaTeam(
        "Memphis Grizzlies", "MEM", "West", "Southwest", ("Memphis Grizzlies", "Grizzlies", "MEM")
    ),
    CanonicalNbaTeam("Miami Heat", "MIA", "East", "Southeast", ("Miami Heat", "Heat", "MIA")),
    CanonicalNbaTeam(
        "Milwaukee Bucks", "MIL", "East", "Central", ("Milwaukee Bucks", "Bucks", "MIL")
    ),
    CanonicalNbaTeam(
        "Minnesota Timberwolves",
        "MIN",
        "West",
        "Northwest",
        ("Minnesota Timberwolves", "Timberwolves", "Wolves", "MIN"),
    ),
    CanonicalNbaTeam(
        "New Orleans Pelicans",
        "NOP",
        "West",
        "Southwest",
        ("New Orleans Pelicans", "Pelicans", "NOP"),
    ),
    CanonicalNbaTeam(
        "New York Knicks", "NYK", "East", "Atlantic", ("New York Knicks", "Knicks", "NYK")
    ),
    CanonicalNbaTeam(
        "Oklahoma City Thunder",
        "OKC",
        "West",
        "Northwest",
        ("Oklahoma City Thunder", "Thunder", "OKC"),
    ),
    CanonicalNbaTeam(
        "Orlando Magic", "ORL", "East", "Southeast", ("Orlando Magic", "Magic", "ORL")
    ),
    CanonicalNbaTeam(
        "Philadelphia 76ers",
        "PHI",
        "East",
        "Atlantic",
        ("Philadelphia 76ers", "76ers", "Sixers", "PHI"),
    ),
    CanonicalNbaTeam("Phoenix Suns", "PHX", "West", "Pacific", ("Phoenix Suns", "Suns", "PHX")),
    CanonicalNbaTeam(
        "Portland Trail Blazers",
        "POR",
        "West",
        "Northwest",
        ("Portland Trail Blazers", "Trail Blazers", "Blazers", "POR"),
    ),
    CanonicalNbaTeam(
        "Sacramento Kings", "SAC", "West", "Pacific", ("Sacramento Kings", "Kings", "SAC")
    ),
    CanonicalNbaTeam(
        "San Antonio Spurs", "SAS", "West", "Southwest", ("San Antonio Spurs", "Spurs", "SAS")
    ),
    CanonicalNbaTeam(
        "Toronto Raptors", "TOR", "East", "Atlantic", ("Toronto Raptors", "Raptors", "TOR")
    ),
    CanonicalNbaTeam("Utah Jazz", "UTA", "West", "Northwest", ("Utah Jazz", "Jazz", "UTA")),
    CanonicalNbaTeam(
        "Washington Wizards", "WAS", "East", "Southeast", ("Washington Wizards", "Wizards", "WAS")
    ),
)


def _normalize_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()


_ALIAS_TO_TEAM: dict[str, CanonicalNbaTeam] = {}
for _team in NBA_TEAMS:
    _ALIAS_TO_TEAM[_normalize_key(_team.canonical_name)] = _team
    _ALIAS_TO_TEAM[_normalize_key(_team.abbreviation)] = _team
    for _alias in _team.aliases:
        _ALIAS_TO_TEAM[_normalize_key(_alias)] = _team

_TEAM_PATTERNS: tuple[tuple[CanonicalNbaTeam, re.Pattern[str]], ...] = tuple(
    (
        team,
        re.compile(
            r"(?<!\w)(?:"
            + "|".join(re.escape(alias) for alias in sorted(team.aliases, key=len, reverse=True))
            + r")(?!\w)",
            re.IGNORECASE,
        ),
    )
    for team in NBA_TEAMS
)


def resolve_canonical_team(name_or_alias: str) -> CanonicalNbaTeam | None:
    """Resolve a team name, nickname, or abbreviation to a canonical NBA team."""
    key = _normalize_key(name_or_alias)
    if not key:
        return None
    if key in _ALIAS_TO_TEAM:
        return _ALIAS_TO_TEAM[key]
    for alias_key, team in _ALIAS_TO_TEAM.items():
        if len(alias_key) >= 4 and alias_key in key:
            return team
    return None


def canonical_team_name(name_or_alias: str) -> str:
    """Return canonical franchise name when recognized, otherwise stripped input."""
    team = resolve_canonical_team(name_or_alias)
    return team.canonical_name if team is not None else name_or_alias.strip()


def match_teams_in_text(text: str) -> list[str]:
    """Identify all canonical NBA team names mentioned in an article title/summary."""
    if not text or not text.strip():
        return []
    matched: list[str] = []
    for team, pattern in _TEAM_PATTERNS:
        # Abbreviations like 'MIN' or 'ORL' or 'OKC' should match case-sensitively when 3 chars,
        # while nicknames/full names match case-insensitively.
        if pattern.search(text) and _has_non_ambiguous_match(team, text):
            matched.append(team.canonical_name)
    return matched


def _has_non_ambiguous_match(team: CanonicalNbaTeam, text: str) -> bool:
    for alias in team.aliases:
        if len(alias) <= 3 and alias.isupper():
            if re.search(rf"(?<!\w){re.escape(alias)}(?!\w)", text):
                return True
        else:
            if re.search(rf"(?<!\w){re.escape(alias)}(?!\w)", text, re.IGNORECASE):
                return True
    return False
