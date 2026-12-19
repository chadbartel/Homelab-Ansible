#!/usr/bin/env python3
"""AWS CDK v2 entrypoint for the Sports Betting Lab DynamoDB and IAM stack."""

from __future__ import annotations

import os

import aws_cdk as cdk

from sports_betting_infra.stack import SportsBettingLabStack


def _parse_bool(value: object, *, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    cleaned = str(value).strip().lower()
    if cleaned in {"true", "1", "yes"}:
        return True
    if cleaned in {"false", "0", "no"}:
        return False
    return default


def _parse_int(value: object, *, default: int) -> int:
    if value is None or str(value).strip() == "":
        return default
    return int(str(value).strip())


def create_app(context: dict[str, object] | None = None) -> cdk.App:
    """Create and configure the CDK App from cdk.json or supplied test context."""
    app = cdk.App(context=context)

    aws_region = str(app.node.try_get_context("aws_region") or "us-west-2")
    bootstrap_qualifier = str(
        app.node.try_get_context("@aws-cdk/core:bootstrapQualifier") or "agy01"
    ).strip()
    table_name = str(app.node.try_get_context("table_name") or "sports-betting-lab")
    billing_mode = str(app.node.try_get_context("billing_mode") or "PAY_PER_REQUEST")
    read_capacity = _parse_int(app.node.try_get_context("read_capacity"), default=5)
    write_capacity = _parse_int(app.node.try_get_context("write_capacity"), default=5)
    permissions_boundary_name = str(
        app.node.try_get_context("permissions_boundary_name") or "antigravity-cdk-boundary"
    )
    managed_policy_name = str(
        app.node.try_get_context("managed_policy_name") or "sports-betting-lab-dynamodb-rw"
    )
    iam_user_name = str(app.node.try_get_context("iam_user_name") or "homelab-sports-betting")
    create_iam_user = _parse_bool(app.node.try_get_context("create_iam_user"), default=True)
    raw_existing_user = app.node.try_get_context("existing_homelab_user")
    existing_homelab_user = str(raw_existing_user).strip() if raw_existing_user else None

    account = os.getenv("CDK_DEFAULT_ACCOUNT")
    env = (
        cdk.Environment(account=account, region=aws_region)
        if account
        else cdk.Environment(region=aws_region)
    )

    SportsBettingLabStack(
        app,
        "sports-betting-lab-stack",
        table_name=table_name,
        billing_mode=billing_mode,
        read_capacity=read_capacity,
        write_capacity=write_capacity,
        permissions_boundary_name=permissions_boundary_name,
        managed_policy_name=managed_policy_name,
        iam_user_name=iam_user_name,
        create_iam_user=create_iam_user,
        existing_homelab_user=existing_homelab_user,
        env=env,
        description=(
            "Zero-cost single-table DynamoDB persistence and scoped homelab IAM identity "
            "for Sports Betting Lab."
        ),
        synthesizer=cdk.DefaultStackSynthesizer(qualifier=bootstrap_qualifier),
    )

    return app


def main() -> None:
    app = create_app()
    app.synth()


if __name__ == "__main__":
    main()
