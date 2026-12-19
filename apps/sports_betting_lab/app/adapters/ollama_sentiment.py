"""Local Ollama qwen3 sentiment adapter with strict JSON schema validation and safe fallback."""

from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Sequence
from typing import Any

import httpx

from app.schemas import NewsArticle, SentimentAnalysis

logger = logging.getLogger(__name__)

_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """Extract a JSON object from raw text, fenced markdown, or balanced braces."""
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("Empty LLM response")

    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    for match in _FENCE_RE.finditer(text):
        try:
            parsed = json.loads(match.group(1))
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue

    search_pos = 0
    while True:
        start = text.find("{", search_pos)
        if start == -1:
            break
        depth = 0
        in_str = False
        escape = False
        end_idx = -1
        for idx in range(start, len(text)):
            ch = text[idx]
            if escape:
                escape = False
                continue
            if ch == "\\" and in_str:
                escape = True
                continue
            if ch == '"':
                in_str = not in_str
                continue
            if not in_str:
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        end_idx = idx
                        break
        if end_idx != -1:
            candidate = text[start : end_idx + 1]
            try:
                parsed = json.loads(candidate)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
            search_pos = start + 1
        else:
            break

    raise ValueError("No valid JSON object found in Ollama response")


class OllamaSentimentAdapter:
    """Queries existing local Ollama model on monolith for NBA injury/news sentiment."""

    def __init__(
        self,
        *,
        base_url: str = "http://ollama:11434",
        model: str = "huihui_ai/qwen3-abliterated:8b-v2",
        timeout_seconds: float = 90.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._timeout_seconds = timeout_seconds
        self._transport = transport

    def analyze_matchup(
        self,
        *,
        home_team: str,
        away_team: str,
        articles: Sequence[NewsArticle],
    ) -> SentimentAnalysis:
        """Synthesize structured team sentiment and injury impact from matched RSS headlines."""
        if not articles:
            return SentimentAnalysis(
                home_sentiment_delta=0.0,
                away_sentiment_delta=0.0,
                key_injuries_detected=[],
                confidence=0.6,
                rationale=(
                    "No recent team-specific RSS news; relying purely on statistical baseline."
                ),
                fallback_used=False,
            )

        system_prompt = (
            "You are an NBA matchup injury and news analyst. "
            "Evaluate ONLY factual injury reports, lineup availability, rest, and team news. "
            "Ignore betting picks or speculation. Return ONLY a single valid JSON object:\n"
            "{\n"
            '  "home_sentiment_delta": float between -1.0 and 1.0,\n'
            '  "away_sentiment_delta": float between -1.0 and 1.0,\n'
            '  "key_injuries_detected": ["Player Name (Team) - status"],\n'
            '  "confidence": float between 0.0 and 1.0,\n'
            '  "rationale": "concise 1-2 sentence explanation of news impact"\n'
            "}"
        )
        headlines_payload = {
            "home_team": home_team,
            "away_team": away_team,
            "articles": [
                {
                    "title": art.title,
                    "source": art.source,
                    "summary": art.summary[:240],
                    "matched_teams": art.matched_teams,
                }
                for art in articles[:8]
            ],
        }
        payload = {
            "model": self._model,
            "stream": False,
            "format": "json",
            "think": False,
            "options": {"temperature": 0.1},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(headlines_payload, indent=2)},
            ],
        }

        try:
            with httpx.Client(
                timeout=self._timeout_seconds,
                transport=self._transport,
            ) as client:
                response = client.post(f"{self._base_url}/api/chat", json=payload)
                response.raise_for_status()
                body = response.json()

            content = (body.get("message") or {}).get("content")
            if not isinstance(content, str):
                raise ValueError("Ollama response missing message.content")
            parsed = extract_json_object(content)
            return self._validate_output(parsed)
        except Exception as exc:
            logger.warning(
                "Ollama sentiment analysis failed for %s vs %s (%s); defaulting to neutral 0.0",
                away_team,
                home_team,
                exc,
            )
            return SentimentAnalysis(
                home_sentiment_delta=0.0,
                away_sentiment_delta=0.0,
                key_injuries_detected=[],
                confidence=0.0,
                rationale=f"Ollama fallback (0.0 adjustment): {type(exc).__name__}: {exc}",
                fallback_used=True,
            )

    def _validate_output(self, parsed: dict[str, Any]) -> SentimentAnalysis:
        home_delta = float(parsed.get("home_sentiment_delta", 0.0))
        away_delta = float(parsed.get("away_sentiment_delta", 0.0))
        confidence = float(parsed.get("confidence", 0.5))
        if not all(math.isfinite(val) for val in (home_delta, away_delta, confidence)):
            raise ValueError("Non-finite float returned by Ollama")

        raw_injuries = parsed.get("key_injuries_detected") or []
        injuries = (
            [str(item).strip()[:160] for item in raw_injuries if str(item).strip()]
            if isinstance(raw_injuries, list)
            else []
        )
        rationale = str(parsed.get("rationale") or "").strip()[:500]
        return SentimentAnalysis(
            home_sentiment_delta=round(max(-1.0, min(1.0, home_delta)), 4),
            away_sentiment_delta=round(max(-1.0, min(1.0, away_delta)), 4),
            key_injuries_detected=injuries,
            confidence=round(max(0.0, min(1.0, confidence)), 4),
            rationale=rationale or "Structured NBA news sentiment evaluated.",
            fallback_used=False,
        )

    def check_health(self) -> dict[str, Any]:
        """Verify local Ollama daemon reachability and model presence."""
        try:
            with httpx.Client(timeout=2.5, transport=self._transport) as client:
                response = client.get(f"{self._base_url}/api/tags")
                response.raise_for_status()
                data = response.json()
            models = [str(m.get("name", "")) for m in data.get("models", [])]
            available = self._model in models
            return {
                "status": "ok",
                "base_url": self._base_url,
                "model": self._model,
                "model_available": available,
                "installed_models_count": len(models),
            }
        except Exception as exc:
            return {
                "status": "unreachable",
                "base_url": self._base_url,
                "model": self._model,
                "model_available": False,
                "error": str(exc),
            }
