"""Zero-cost AWS CDK v2 stack for Sports Betting Lab DynamoDB and scoped IAM."""

from __future__ import annotations

import aws_cdk as cdk
from aws_cdk import aws_dynamodb as dynamodb
from constructs import Construct

from sports_betting_infra.constructs.access import SportsBettingAccessConstruct


class SportsBettingLabStack(cdk.Stack):
    """Single-table DynamoDB store and scoped homelab IAM identity for Sports Betting Lab."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        table_name: str = "sports-betting-lab",
        billing_mode: str = "PAY_PER_REQUEST",
        read_capacity: int = 5,
        write_capacity: int = 5,
        permissions_boundary_name: str = "antigravity-cdk-boundary",
        managed_policy_name: str = "sports-betting-lab-dynamodb-rw",
        iam_user_name: str = "homelab-sports-betting",
        create_iam_user: bool = True,
        existing_homelab_user: str | None = None,
        **kwargs: object,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)  # type: ignore[arg-type]

        normalized_billing = billing_mode.strip().upper()
        is_provisioned = normalized_billing == "PROVISIONED"
        if normalized_billing == "PAY_PER_REQUEST":
            table_billing = dynamodb.BillingMode.PAY_PER_REQUEST
        elif is_provisioned:
            if read_capacity < 1 or write_capacity < 1:
                msg = "Provisioned read_capacity and write_capacity must be >= 1."
                raise ValueError(msg)
            table_billing = dynamodb.BillingMode.PROVISIONED
        else:
            msg = f"Unsupported billing_mode {billing_mode!r}; use PAY_PER_REQUEST or PROVISIONED."
            raise ValueError(msg)

        self.table = dynamodb.Table(
            self,
            "SportsBettingTable",
            table_name=table_name,
            partition_key=dynamodb.Attribute(name="pk", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="sk", type=dynamodb.AttributeType.STRING),
            billing_mode=table_billing,
            read_capacity=read_capacity if is_provisioned else None,
            write_capacity=write_capacity if is_provisioned else None,
            removal_policy=cdk.RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=False
            ),
            encryption=dynamodb.TableEncryption.DEFAULT,
        )

        self.table.add_global_secondary_index(
            index_name="gsi1",
            partition_key=dynamodb.Attribute(name="gsi1pk", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="gsi1sk", type=dynamodb.AttributeType.STRING),
            projection_type=dynamodb.ProjectionType.ALL,
            read_capacity=read_capacity if is_provisioned else None,
            write_capacity=write_capacity if is_provisioned else None,
        )

        self.access = SportsBettingAccessConstruct(
            self,
            "SportsBettingAccess",
            table=self.table,
            permissions_boundary_name=permissions_boundary_name,
            managed_policy_name=managed_policy_name,
            user_name=iam_user_name,
            create_iam_user=create_iam_user,
            existing_homelab_user=existing_homelab_user,
        )

        cdk.CfnOutput(
            self,
            "SportsBettingTableName",
            value=self.table.table_name,
            description="Single-table DynamoDB name for Sports Betting Lab.",
        )
        cdk.CfnOutput(
            self,
            "SportsBettingTableArn",
            value=self.table.table_arn,
            description="Single-table DynamoDB ARN for Sports Betting Lab.",
        )
        cdk.CfnOutput(
            self,
            "SportsBettingDynamoDbPolicyArn",
            value=self.access.dynamodb_policy.managed_policy_arn,
            description="ARN of the least-privilege DynamoDB managed policy.",
        )

        if self.access.iam_user is not None:
            cdk.CfnOutput(
                self,
                "SportsBettingIamUserName",
                value=self.access.iam_user.user_name,
                description=(
                    "Bounded homelab IAM user name (mint access keys out-of-band via AWS CLI)."
                ),
            )
            cdk.CfnOutput(
                self,
                "SportsBettingIamUserArn",
                value=self.access.iam_user.user_arn,
                description="ARN of the bounded homelab Sports Betting Lab IAM user.",
            )
