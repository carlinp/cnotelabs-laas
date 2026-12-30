"""Assertions on the synthesized CloudFormation template, not on app.py source.

A placeholder ZIP keeps these tests independent of the build. The real ZIP is
checked in test_package.py.
"""

import json
import os
import zipfile

import pytest

os.environ.setdefault("JSII_SILENCE_WARNING_UNTESTED_NODE_VERSION", "1")

from aws_cdk import App, Environment  # noqa: E402
from aws_cdk.assertions import Match, Template  # noqa: E402

from app import REGION, LocationServiceStack  # noqa: E402


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    placeholder = tmp_path_factory.mktemp("asset") / "placeholder.zip"
    with zipfile.ZipFile(placeholder, "w") as bundle:
        bundle.writestr("location_resolver.py", "")
    app = App(outdir=str(tmp_path_factory.mktemp("cdk.out")))
    stack = LocationServiceStack(
        app, "Test", lambda_zip=placeholder, env=Environment(region=REGION)
    )
    return Template.from_stack(stack)


def only(template, resource_type):
    [resource] = template.find_resources(resource_type).values()
    return resource


def test_table_schema_billing_recovery_and_retention(template):
    table = only(template, "AWS::DynamoDB::GlobalTable")  # what TableV2 becomes
    properties = table["Properties"]
    assert properties["KeySchema"] == [
        {"AttributeName": "PK", "KeyType": "HASH"},
        {"AttributeName": "SK", "KeyType": "RANGE"},
    ]
    assert properties["BillingMode"] == "PAY_PER_REQUEST"
    assert {item["AttributeType"] for item in properties["AttributeDefinitions"]} == {"S"}
    [replica] = properties["Replicas"]  # one region, so nothing is replicated
    assert replica["PointInTimeRecoverySpecification"] == {
        "PointInTimeRecoveryEnabled": True
    }
    assert table["DeletionPolicy"] == table["UpdateReplacePolicy"] == "Retain"


def test_index_projects_only_what_ranking_needs(template):
    table = only(template, "AWS::DynamoDB::GlobalTable")
    [index] = table["Properties"]["GlobalSecondaryIndexes"]
    assert index["IndexName"] == "GSI1"
    assert index["KeySchema"] == [
        {"AttributeName": "GSI1PK", "KeyType": "HASH"},
        {"AttributeName": "GSI1SK", "KeyType": "RANGE"},
    ]
    assert index["Projection"] == {
        "ProjectionType": "INCLUDE",
        "NonKeyAttributes": ["location_id", "standardized_address"],
    }


def test_function_configuration(template):
    template.has_resource_properties(
        "AWS::Lambda::Function",
        {
            "Runtime": "python3.12",
            "Architectures": ["arm64"],
            "MemorySize": 256,
            "Timeout": 10,
            "Handler": "location_resolver.lambda_handler",
            "Environment": {
                "Variables": {"TABLE_NAME": Match.any_value(), "GSI1_NAME": "GSI1"}
            },
        },
    )
    function = only(template, "AWS::Lambda::Function")["Properties"]
    assert "PackageType" not in function  # a ZIP, not a container image
    assert set(function["Environment"]["Variables"]) == {"TABLE_NAME", "GSI1_NAME"}


def test_the_only_route_requires_iam(template):
    route = only(template, "AWS::ApiGatewayV2::Route")["Properties"]
    assert route["RouteKey"] == "POST /v1/locations/resolve"
    assert route["AuthorizationType"] == "AWS_IAM"


def test_execution_role_can_do_exactly_this_and_nothing_else(template):
    policy = only(template, "AWS::IAM::Policy")["Properties"]["PolicyDocument"]
    [(table_id, _)] = template.find_resources("AWS::DynamoDB::GlobalTable").items()
    [(logs_id, _)] = template.find_resources("AWS::Logs::LogGroup").items()
    table_arn = {"Fn::GetAtt": [table_id, "Arn"]}

    granted = {}
    for statement in policy["Statement"]:
        assert statement["Effect"] == "Allow"
        actions = statement["Action"]
        for action in [actions] if isinstance(actions, str) else actions:
            assert action not in granted
            granted[action] = statement["Resource"]
    assert granted == {
        "dynamodb:GetItem": table_arn,
        "dynamodb:PutItem": table_arn,
        "dynamodb:Query": {"Fn::Join": ["", [table_arn, "/index/GSI1"]]},
        "logs:CreateLogStream": {"Fn::GetAtt": [logs_id, "Arn"]},
        "logs:PutLogEvents": {"Fn::GetAtt": [logs_id, "Arn"]},
    }


def test_caller_and_execution_permissions_are_separate(template):
    role = only(template, "AWS::IAM::Role")["Properties"]  # only one role exists
    assert "ManagedPolicyArns" not in role
    [trust] = role["AssumeRolePolicyDocument"]["Statement"]
    assert trust["Principal"] == {"Service": "lambda.amazonaws.com"}
    # No policy in the stack lets anyone call the API.
    policies = json.dumps(template.find_resources("AWS::IAM::Policy"))
    assert "execute-api:Invoke" not in policies
    permission = only(template, "AWS::Lambda::Permission")["Properties"]
    assert permission["Principal"] == "apigateway.amazonaws.com"
    assert json.dumps(permission["SourceArn"]).endswith('/v1/locations/resolve"]]}')
    template.has_output("ResolveInvokeArn", {})


def test_logs_expire(template):
    template.has_resource_properties("AWS::Logs::LogGroup", {"RetentionInDays": 14})


def test_no_account_is_embedded(template):
    assert "AWS::AccountId" in json.dumps(template.to_json())
