"""Centralized pytest fixtures for Sports Betting Lab CDK stack assertions."""

from __future__ import annotations

import aws_cdk as cdk
import pytest
from aws_cdk import assertions

from sports_betting_infra.stack import SportsBettingLabStack


@pytest.fixture()
def cdk_app() -> cdk.App:
    """CDK App configured with agy01 qualifier and antigravity-cdk-boundary."""
    return cdk.App(
        context={
            "@aws-cdk/core:bootstrapQualifier": "agy01",
            "@aws-cdk/core:permissionsBoundary": {"name": "antigravity-cdk-boundary"},
            "aws_region": "us-west-2",
        }
    )


@pytest.fixture()
def sports_betting_stack(cdk_app: cdk.App) -> SportsBettingLabStack:
    """Default on-demand SportsBettingLabStack with bounded homelab IAM user."""
    return SportsBettingLabStack(
        cdk_app,
        "SportsBettingLabTestStack",
        env=cdk.Environment(account="111122223333", region="us-west-2"),
        synthesizer=cdk.DefaultStackSynthesizer(qualifier="agy01"),
    )


@pytest.fixture()
def cfn_template(sports_betting_stack: SportsBettingLabStack) -> assertions.Template:
    """Synthesized CloudFormation template for the default SportsBettingLabStack."""
    return assertions.Template.from_stack(sports_betting_stack)


@pytest.fixture()
def provisioned_cfn_template() -> assertions.Template:
    """Synthesized CloudFormation template using Always Free PROVISIONED billing."""
    app = cdk.App(
        context={
            "@aws-cdk/core:bootstrapQualifier": "agy01",
        }
    )
    stack = SportsBettingLabStack(
        app,
        "SportsBettingLabProvisionedStack",
        billing_mode="PROVISIONED",
        read_capacity=5,
        write_capacity=5,
        env=cdk.Environment(account="111122223333", region="us-west-2"),
        synthesizer=cdk.DefaultStackSynthesizer(qualifier="agy01"),
    )
    return assertions.Template.from_stack(stack)


@pytest.fixture()
def policy_only_cfn_template() -> assertions.Template:
    """Synthesized CloudFormation template when create_iam_user is disabled."""
    app = cdk.App(
        context={
            "@aws-cdk/core:bootstrapQualifier": "agy01",
        }
    )
    stack = SportsBettingLabStack(
        app,
        "SportsBettingLabPolicyOnlyStack",
        create_iam_user=False,
        env=cdk.Environment(account="111122223333", region="us-west-2"),
        synthesizer=cdk.DefaultStackSynthesizer(qualifier="agy01"),
    )
    return assertions.Template.from_stack(stack)
