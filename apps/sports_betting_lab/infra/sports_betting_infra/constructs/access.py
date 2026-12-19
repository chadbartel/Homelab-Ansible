"""Least-privilege DynamoDB IAM policy and bounded homelab user construct."""

from __future__ import annotations

from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_iam as iam
from constructs import Construct

ALLOWED_DYNAMODB_ACTIONS: tuple[str, ...] = (
    "dynamodb:GetItem",
    "dynamodb:BatchGetItem",
    "dynamodb:PutItem",
    "dynamodb:UpdateItem",
    "dynamodb:BatchWriteItem",
    "dynamodb:Query",
    "dynamodb:DescribeTable",
)


class SportsBettingAccessConstruct(Construct):
    """Provisions least-privilege DynamoDB access for the homelab Sports Betting Lab.

    Guardrails:
    - Grants only the explicit item-level DynamoDB actions needed by the app.
    - Scopes permissions strictly to the table ARN and ``<table-arn>/index/*``.
    - Excludes ``DeleteTable``, ``DeleteItem``, ``Scan``, ``UpdateTable``, and wildcards.
    - Attaches the existing ``antigravity-cdk-boundary`` permissions boundary to created users.
    - Never creates ``AWS::IAM::AccessKey`` or console login profiles in CloudFormation.
    """

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        table: dynamodb.ITable,
        permissions_boundary_name: str,
        managed_policy_name: str = "sports-betting-lab-dynamodb-rw",
        user_name: str = "homelab-sports-betting",
        create_iam_user: bool = True,
        existing_homelab_user: str | None = None,
    ) -> None:
        super().__init__(scope, construct_id)

        if not permissions_boundary_name.strip():
            msg = "permissions_boundary_name must be a non-empty IAM managed policy name."
            raise ValueError(msg)

        boundary_policy = iam.ManagedPolicy.from_managed_policy_name(
            self,
            "PermissionsBoundary",
            permissions_boundary_name.strip(),
        )
        iam.PermissionsBoundary.of(self).apply(boundary_policy)

        self.dynamodb_policy = iam.ManagedPolicy(
            self,
            "SportsBettingDynamoDbPolicy",
            managed_policy_name=managed_policy_name,
            description=(
                "Least-privilege item-level DynamoDB read/write policy for Sports Betting Lab "
                "(no Scan, DeleteItem, DeleteTable, or UpdateTable)."
            ),
            statements=[
                iam.PolicyStatement(
                    sid="SportsBettingItemLevelTableAndGsiAccess",
                    effect=iam.Effect.ALLOW,
                    actions=list(ALLOWED_DYNAMODB_ACTIONS),
                    resources=[
                        table.table_arn,
                        f"{table.table_arn}/index/*",
                    ],
                )
            ],
        )

        self.iam_user: iam.User | None = None
        cleaned_existing = (existing_homelab_user or "").strip()

        if cleaned_existing:
            imported_user = iam.User.from_user_name(
                self,
                "ExistingHomelabUser",
                cleaned_existing,
            )
            imported_user.add_managed_policy(self.dynamodb_policy)
        elif create_iam_user:
            self.iam_user = iam.User(
                self,
                "HomelabSportsBettingUser",
                user_name=user_name,
                permissions_boundary=boundary_policy,
                managed_policies=[self.dynamodb_policy],
            )
