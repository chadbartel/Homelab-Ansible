"""Single-table DynamoDB repository using boto3 resource interface (zero Scan calls)."""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any

import boto3
from boto3.dynamodb.conditions import Attr, Key
from botocore.config import Config

from app.schemas import (
    BankrollLedger,
    BetStatus,
    GameEvaluation,
    PaperBet,
    QuotaSnapshot,
    TeamStats,
    utc_now,
)


def _to_dynamodb(value: Any) -> Any:
    """Recursively convert floats to Decimal and datetimes to ISO-8601 strings."""
    if isinstance(value, bool) or value is None or isinstance(value, (str, int, Decimal)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            return Decimal("0")
        return Decimal(str(value))
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _to_dynamodb(v) for k, v in value.items() if v is not None}
    if isinstance(value, (list, tuple)):
        return [_to_dynamodb(v) for v in value]
    return str(value)


def _from_dynamodb(value: Any) -> Any:
    """Recursively convert Decimal back to native int/float for Pydantic deserialization."""
    if isinstance(value, Decimal):
        if value == value.to_integral_value():
            return int(value)
        return float(value)
    if isinstance(value, dict):
        return {k: _from_dynamodb(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_from_dynamodb(v) for v in value]
    return value


class DynamoDBBettingRepository:
    """Single-table DynamoDB repository adhering to least-privilege IAM permissions.

    Uses ONLY: GetItem, BatchGetItem, PutItem, UpdateItem, BatchWriteItem, Query, DescribeTable.
    Never invokes Scan, DeleteItem, DeleteTable, or UpdateTable.
    """

    def __init__(
        self,
        *,
        table_name: str,
        region_name: str = "us-west-2",
        table_resource: Any | None = None,
    ) -> None:
        self._table_name = table_name
        self._region_name = region_name
        if table_resource is not None:
            self._table = table_resource
        else:
            config = Config(
                retries={"total_max_attempts": 3, "mode": "adaptive"},
                connect_timeout=5,
                read_timeout=10,
            )
            resource = boto3.resource("dynamodb", region_name=region_name, config=config)
            self._table = resource.Table(table_name)

    def verify_table(self) -> dict[str, Any]:
        """Validate DynamoDB table reachability via DescribeTable."""
        client = self._table.meta.client
        try:
            response = client.describe_table(TableName=self._table_name)
        except client.exceptions.ResourceNotFoundException:
            return {
                "status": "missing",
                "table_name": self._table_name,
                "region": self._region_name,
            }
        table_desc = response.get("Table", {})
        gsi_names = [
            idx.get("IndexName", "")
            for idx in table_desc.get("GlobalSecondaryIndexes", [])
        ]
        return {
            "status": "ok",
            "table_name": table_desc.get("TableName", self._table_name),
            "table_status": table_desc.get("TableStatus", "UNKNOWN"),
            "item_count": table_desc.get("ItemCount", 0),
            "gsi_names": gsi_names,
            "region": self._region_name,
        }

    def _query_all(self, **kwargs: Any) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        last_key: dict[str, Any] | None = None
        while True:
            call_kwargs = dict(kwargs)
            if last_key is not None:
                call_kwargs["ExclusiveStartKey"] = last_key
            response = self._table.query(**call_kwargs)
            items.extend(response.get("Items", []))
            last_key = response.get("LastEvaluatedKey")
            if not last_key:
                break
        return items

    def _team_to_item(self, team: TeamStats) -> dict[str, Any]:
        payload = team.model_dump(mode="python")
        payload["pk"] = f"LEAGUE#{team.league.upper()}"
        payload["sk"] = f"TEAM#{team.team_id}"
        payload["entity_type"] = "TEAM_STATS"
        result: dict[str, Any] = _to_dynamodb(payload)
        return result

    def upsert_team_stats(self, team: TeamStats) -> None:
        self._table.put_item(Item=self._team_to_item(team))

    def batch_upsert_team_stats(self, teams: Sequence[TeamStats]) -> None:
        with self._table.batch_writer() as batch:
            for team in teams:
                batch.put_item(Item=self._team_to_item(team))

    def get_team_stats(self, *, team_id: str, league: str = "NBA") -> TeamStats | None:
        response = self._table.get_item(
            Key={
                "pk": f"LEAGUE#{league.upper()}",
                "sk": f"TEAM#{team_id}",
            }
        )
        raw = response.get("Item")
        if not raw:
            return None
        return TeamStats.model_validate(_from_dynamodb(raw))

    def list_team_stats(self, *, league: str = "NBA") -> list[TeamStats]:
        raw_items = self._query_all(
            KeyConditionExpression=Key("pk").eq(f"LEAGUE#{league.upper()}")
            & Key("sk").begins_with("TEAM#"),
        )
        teams = [TeamStats.model_validate(_from_dynamodb(item)) for item in raw_items]
        teams.sort(key=lambda t: t.elo_rating, reverse=True)
        return teams

    def init_ledger_if_missing(
        self,
        *,
        starting_bankroll: float,
        league: str = "NBA",
    ) -> tuple[BankrollLedger, bool]:
        """Conditionally create LEDGER#<league> STATE without overwriting existing history."""
        ledger = BankrollLedger(
            league=league.upper(),
            starting_bankroll=starting_bankroll,
            current_bankroll=starting_bankroll,
            open_exposure=0.0,
            realized_pnl=0.0,
            wins=0,
            losses=0,
            pushes=0,
            peak_bankroll=starting_bankroll,
            max_drawdown=0.0,
            updated_at=utc_now(),
        )
        payload = ledger.model_dump(mode="python")
        payload["pk"] = f"LEDGER#{league.upper()}"
        payload["sk"] = "STATE"
        payload["entity_type"] = "BANKROLL_LEDGER"
        try:
            self._table.put_item(
                Item=_to_dynamodb(payload),
                ConditionExpression=Attr("pk").not_exists(),
            )
            return ledger, True
        except self._table.meta.client.exceptions.ConditionalCheckFailedException:
            existing = self.get_ledger(league=league)
            if existing is None:
                msg = "Ledger conditional check failed but item was not found"
                raise RuntimeError(msg) from None
            return existing, False

    def get_ledger(self, *, league: str = "NBA") -> BankrollLedger | None:
        response = self._table.get_item(
            Key={
                "pk": f"LEDGER#{league.upper()}",
                "sk": "STATE",
            }
        )
        raw = response.get("Item")
        if not raw:
            return None
        return BankrollLedger.model_validate(_from_dynamodb(raw))

    def save_ledger(self, ledger: BankrollLedger) -> None:
        payload = ledger.model_dump(mode="python")
        payload["pk"] = f"LEDGER#{ledger.league.upper()}"
        payload["sk"] = "STATE"
        payload["entity_type"] = "BANKROLL_LEDGER"
        self._table.put_item(Item=_to_dynamodb(payload))

    def _bet_to_item(self, bet: PaperBet) -> dict[str, Any]:
        payload = bet.model_dump(mode="python")
        payload["pk"] = f"BET#{bet.bet_id}"
        payload["sk"] = "META"
        payload["gsi1pk"] = f"BET_STATUS#{bet.status.value}"
        payload["gsi1sk"] = f"{bet.commence_time.isoformat()}#{bet.bet_id}"
        payload["entity_type"] = "PAPER_BET"
        result: dict[str, Any] = _to_dynamodb(payload)
        return result

    def put_paper_bet(self, bet: PaperBet) -> None:
        self._table.put_item(Item=self._bet_to_item(bet))

    def update_paper_bet(self, bet: PaperBet) -> None:
        """Update bet fields and status GSI keys on settlement."""
        self._table.put_item(Item=self._bet_to_item(bet))

    def list_bets_by_status(self, status: BetStatus) -> list[PaperBet]:
        raw_items = self._query_all(
            IndexName="gsi1",
            KeyConditionExpression=Key("gsi1pk").eq(f"BET_STATUS#{status.value}"),
            ScanIndexForward=False,
        )
        return [PaperBet.model_validate(_from_dynamodb(item)) for item in raw_items]

    def list_all_bets(self) -> list[PaperBet]:
        bets: list[PaperBet] = []
        for status in (BetStatus.PENDING, BetStatus.WON, BetStatus.LOST, BetStatus.PUSH):
            bets.extend(self.list_bets_by_status(status))
        bets.sort(key=lambda b: b.placed_at, reverse=True)
        return bets

    def put_game_evaluation(self, evaluation: GameEvaluation) -> None:
        payload = evaluation.model_dump(mode="python")
        payload["pk"] = f"EVAL#{evaluation.league.upper()}#{evaluation.eval_date}"
        payload["sk"] = f"GAME#{evaluation.game_id}"
        payload["gsi1pk"] = f"EVAL_LEAGUE#{evaluation.league.upper()}"
        payload["gsi1sk"] = f"{evaluation.evaluated_at.isoformat()}#{evaluation.game_id}"
        payload["entity_type"] = "GAME_EVALUATION"
        self._table.put_item(Item=_to_dynamodb(payload))

    def list_evaluations_by_date(
        self,
        *,
        eval_date: str,
        league: str = "NBA",
    ) -> list[GameEvaluation]:
        raw_items = self._query_all(
            KeyConditionExpression=Key("pk").eq(f"EVAL#{league.upper()}#{eval_date}")
            & Key("sk").begins_with("GAME#"),
        )
        evals = [GameEvaluation.model_validate(_from_dynamodb(item)) for item in raw_items]
        evals.sort(key=lambda e: e.evaluated_at, reverse=True)
        return evals

    def list_recent_evaluations(
        self,
        *,
        limit: int = 50,
        league: str = "NBA",
    ) -> list[GameEvaluation]:
        response = self._table.query(
            IndexName="gsi1",
            KeyConditionExpression=Key("gsi1pk").eq(f"EVAL_LEAGUE#{league.upper()}"),
            ScanIndexForward=False,
            Limit=limit,
        )
        return [
            GameEvaluation.model_validate(_from_dynamodb(item))
            for item in response.get("Items", [])
        ]

    def save_quota_snapshot(self, quota: QuotaSnapshot) -> None:
        payload = quota.model_dump(mode="python")
        payload["pk"] = "QUOTA#NBA"
        payload["sk"] = f"PROVIDER#{quota.provider}"
        payload["entity_type"] = "QUOTA_SNAPSHOT"
        self._table.put_item(Item=_to_dynamodb(payload))

    def list_quota_snapshots(self) -> list[QuotaSnapshot]:
        raw_items = self._query_all(
            KeyConditionExpression=Key("pk").eq("QUOTA#NBA")
            & Key("sk").begins_with("PROVIDER#"),
        )
        return [QuotaSnapshot.model_validate(_from_dynamodb(item)) for item in raw_items]
