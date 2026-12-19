"""CDK unit tests verifying DynamoDB schema, least-privilege IAM, and zero-cost guardrails."""

from __future__ import annotations

import json
from pathlib import Path

from aws_cdk import assertions

from sports_betting_infra.constructs.access import ALLOWED_DYNAMODB_ACTIONS


def test_dynamodb_table_keys_gsi_and_retention(cfn_template: assertions.Template) -> None:
    """Table must use pk/sk keys, gsi1 GSI, PAY_PER_REQUEST, Retain policy, and PITR off."""
    cfn_template.resource_count_is("AWS::DynamoDB::Table", 1)
    cfn_template.has_resource(
        "AWS::DynamoDB::Table",
        {
            "DeletionPolicy": "Retain",
            "UpdateReplacePolicy": "Retain",
            "Properties": assertions.Match.object_like(
                {
                    "TableName": "sports-betting-lab",
                    "BillingMode": "PAY_PER_REQUEST",
                    "PointInTimeRecoverySpecification": {"PointInTimeRecoveryEnabled": False},
                    "KeySchema": [
                        {"AttributeName": "pk", "KeyType": "HASH"},
                        {"AttributeName": "sk", "KeyType": "RANGE"},
                    ],
                    "AttributeDefinitions": assertions.Match.array_with(
                        [
                            {"AttributeName": "pk", "AttributeType": "S"},
                            {"AttributeName": "sk", "AttributeType": "S"},
                            {"AttributeName": "gsi1pk", "AttributeType": "S"},
                            {"AttributeName": "gsi1sk", "AttributeType": "S"},
                        ]
                    ),
                    "GlobalSecondaryIndexes": [
                        assertions.Match.object_like(
                            {
                                "IndexName": "gsi1",
                                "KeySchema": [
                                    {"AttributeName": "gsi1pk", "KeyType": "HASH"},
                                    {"AttributeName": "gsi1sk", "KeyType": "RANGE"},
                                ],
                                "Projection": {"ProjectionType": "ALL"},
                            }
                        )
                    ],
                }
            ),
        },
    )


def test_managed_policy_allows_only_allowlisted_actions_on_table_and_gsi(
    cfn_template: assertions.Template,
) -> None:
    """ManagedPolicy must grant only allowlisted item actions on table ARN and table/index/*."""
    cfn_template.resource_count_is("AWS::IAM::ManagedPolicy", 1)

    tables = cfn_template.find_resources("AWS::DynamoDB::Table")
    table_logical_id = next(iter(tables.keys()))

    policies = cfn_template.find_resources("AWS::IAM::ManagedPolicy")
    policy_res = next(iter(policies.values()))
    props = policy_res["Properties"]
    assert props["ManagedPolicyName"] == "sports-betting-lab-dynamodb-rw"

    statements = props["PolicyDocument"]["Statement"]
    assert len(statements) == 1
    stmt = statements[0]
    assert stmt["Effect"] == "Allow"

    actions = stmt["Action"] if isinstance(stmt["Action"], list) else [stmt["Action"]]
    assert set(actions) == set(ALLOWED_DYNAMODB_ACTIONS)

    forbidden_actions = {
        "dynamodb:DeleteTable",
        "dynamodb:DeleteItem",
        "dynamodb:Scan",
        "dynamodb:UpdateTable",
        "dynamodb:*",
        "*",
    }
    assert forbidden_actions.isdisjoint(set(actions))

    resources = stmt["Resource"]
    assert isinstance(resources, list)
    assert len(resources) == 2
    assert "*" not in resources

    expected_table_arn = {"Fn::GetAtt": [table_logical_id, "Arn"]}
    expected_index_arn = {
        "Fn::Join": [
            "",
            [
                {"Fn::GetAtt": [table_logical_id, "Arn"]},
                "/index/*",
            ],
        ]
    }
    assert expected_table_arn in resources
    assert expected_index_arn in resources


def test_iam_user_has_permissions_boundary_and_managed_policy(
    cfn_template: assertions.Template,
) -> None:
    """Created IAM user must attach antigravity-cdk-boundary and the scoped ManagedPolicy."""
    cfn_template.resource_count_is("AWS::IAM::User", 1)

    policies = cfn_template.find_resources("AWS::IAM::ManagedPolicy")
    policy_logical_id = next(iter(policies.keys()))

    expected_boundary_arn = {
        "Fn::Join": [
            "",
            [
                "arn:",
                {"Ref": "AWS::Partition"},
                ":iam::111122223333:policy/antigravity-cdk-boundary",
            ],
        ]
    }

    cfn_template.has_resource_properties(
        "AWS::IAM::User",
        {
            "UserName": "homelab-sports-betting",
            "PermissionsBoundary": expected_boundary_arn,
            "ManagedPolicyArns": [{"Ref": policy_logical_id}],
        },
    )


def test_zero_forbidden_paid_or_credential_resources(
    cfn_template: assertions.Template,
) -> None:
    """Template must contain zero AccessKeys, zero KMS keys, and zero VPCs."""
    cfn_template.resource_count_is("AWS::IAM::AccessKey", 0)
    cfn_template.resource_count_is("AWS::KMS::Key", 0)
    cfn_template.resource_count_is("AWS::EC2::VPC", 0)
    cfn_template.resource_count_is("AWS::EC2::NatGateway", 0)


def test_outputs_and_cdk_json_context(cfn_template: assertions.Template) -> None:
    """Stack exports expected non-secret outputs and cdk.json pins agy01 and boundary."""
    cfn_template.has_output("SportsBettingTableName", {})
    cfn_template.has_output("SportsBettingTableArn", {})
    cfn_template.has_output("SportsBettingDynamoDbPolicyArn", {})
    cfn_template.has_output("SportsBettingIamUserName", {})
    cfn_template.has_output("SportsBettingIamUserArn", {})

    cdk_json = json.loads(
        (Path(__file__).resolve().parents[1] / "cdk.json").read_text(encoding="utf-8")
    )
    assert cdk_json["context"]["@aws-cdk/core:bootstrapQualifier"] == "agy01"
    assert cdk_json["context"]["@aws-cdk/core:permissionsBoundary"] == {
        "name": "antigravity-cdk-boundary"
    }


def test_provisioned_billing_and_policy_only_modes(
    provisioned_cfn_template: assertions.Template,
    policy_only_cfn_template: assertions.Template,
) -> None:
    """Supports Always Free PROVISIONED billing and policy-only mode via constructor/context."""
    provisioned_cfn_template.has_resource_properties(
        "AWS::DynamoDB::Table",
        {
            "ProvisionedThroughput": {
                "ReadCapacityUnits": 5,
                "WriteCapacityUnits": 5,
            }
        },
    )

    policy_only_cfn_template.resource_count_is("AWS::IAM::ManagedPolicy", 1)
    policy_only_cfn_template.resource_count_is("AWS::IAM::User", 0)
    policy_only_cfn_template.resource_count_is("AWS::IAM::AccessKey", 0)
