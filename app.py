"""CDK app: the AWS resources for Location as a Service.

Synthesis is offline. The stack names a region but no account, so CDK has
nothing to look up. Build the ZIP first with ``scripts/build.ps1``.
"""

from pathlib import Path

from aws_cdk import App, CfnOutput, Duration, Environment, RemovalPolicy, Stack
from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk.aws_apigatewayv2_authorizers import HttpIamAuthorizer
from aws_cdk.aws_apigatewayv2_integrations import HttpLambdaIntegration
from constructs import Construct

REGION = "us-east-1"
INDEX_NAME = "GSI1"
ROUTE_PATH = "/v1/locations/resolve"
LAMBDA_ZIP = Path(__file__).parent / "build" / "location_resolver.zip"


class LocationServiceStack(Stack):
    """One table, one function, one IAM-protected route."""

    def __init__(
        self, scope: Construct, construct_id: str, *, lambda_zip: Path, **kwargs
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)
        table = self._create_table()
        function = self._create_function(table, lambda_zip)
        self._create_api(function)
        CfnOutput(self, "TableName", value=table.table_name)
        CfnOutput(self, "FunctionName", value=function.function_name)

    def _create_table(self) -> dynamodb.TableV2:
        def string_key(name: str) -> dynamodb.Attribute:
            return dynamodb.Attribute(name=name, type=dynamodb.AttributeType.STRING)

        return dynamodb.TableV2(
            self,
            "LocationTable",
            partition_key=string_key("PK"),
            sort_key=string_key("SK"),
            billing=dynamodb.Billing.on_demand(),
            point_in_time_recovery_specification=(
                dynamodb.PointInTimeRecoverySpecification(
                    point_in_time_recovery_enabled=True
                )
            ),
            # Location IDs are promises to callers, so deleting the stack must
            # not delete them. Cleanup is a deliberate manual step.
            removal_policy=RemovalPolicy.RETAIN,
            global_secondary_indexes=[
                dynamodb.GlobalSecondaryIndexPropsV2(
                    index_name=INDEX_NAME,
                    partition_key=string_key("GSI1PK"),
                    sort_key=string_key("GSI1SK"),
                    # Only what candidate ranking reads. The caller's original
                    # submission is not copied into the index.
                    projection_type=dynamodb.ProjectionType.INCLUDE,
                    non_key_attributes=["location_id", "standardized_address"],
                )
            ],
        )

    def _create_function(
        self, table: dynamodb.TableV2, lambda_zip: Path
    ) -> lambda_.Function:
        log_group = logs.LogGroup(
            self,
            "ResolverLogs",
            retention=logs.RetentionDays.TWO_WEEKS,
            removal_policy=RemovalPolicy.DESTROY,
        )
        # An explicit role replaces the default AWS managed policy, which
        # allows logging to every log group in the account.
        role = iam.Role(
            self,
            "ResolverRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            description="Execution role of the LaaS location resolver",
        )
        role.add_to_principal_policy(
            iam.PolicyStatement(
                sid="ReadAndMintLocations",
                # TransactWriteItems has no permission of its own here: each
                # Put inside it is authorized as dynamodb:PutItem.
                actions=["dynamodb:GetItem", "dynamodb:PutItem"],
                resources=[table.table_arn],
            )
        )
        role.add_to_principal_policy(
            iam.PolicyStatement(
                sid="FindCandidatesByZip",
                actions=["dynamodb:Query"],
                resources=[f"{table.table_arn}/index/{INDEX_NAME}"],
            )
        )
        log_group.grant_write(role)

        return lambda_.Function(
            self,
            "LocationResolver",
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="location_resolver.lambda_handler",
            code=lambda_.Code.from_asset(str(lambda_zip)),
            role=role,
            # Starting points to measure against, not proven minimums.
            memory_size=256,
            timeout=Duration.seconds(10),
            log_group=log_group,
            environment={"TABLE_NAME": table.table_name, "GSI1_NAME": INDEX_NAME},
        )

    def _create_api(self, function: lambda_.Function) -> None:
        api = apigw.HttpApi(self, "LocationApi", create_default_stage=False)
        stage = apigw.HttpStage(
            self,
            "DefaultStage",
            http_api=api,
            stage_name="$default",
            auto_deploy=True,
            # A low ceiling, so a runaway client cannot run up a bill.
            throttle=apigw.ThrottleSettings(rate_limit=5, burst_limit=10),
        )
        api.add_routes(
            path=ROUTE_PATH,
            methods=[apigw.HttpMethod.POST],
            integration=HttpLambdaIntegration("ResolverIntegration", function),
            authorizer=HttpIamAuthorizer(),
        )
        CfnOutput(self, "ResolveUrl", value=f"{api.api_endpoint}{ROUTE_PATH}")
        # Callers need execute-api:Invoke on exactly this resource. The stack
        # only reports it; granting it to someone is a separate decision.
        CfnOutput(
            self,
            "ResolveInvokeArn",
            value=self.format_arn(
                service="execute-api",
                resource=api.api_id,
                resource_name=f"{stage.stage_name}/POST{ROUTE_PATH}",
            ),
        )


def main() -> None:
    if not LAMBDA_ZIP.is_file():
        raise SystemExit(f"{LAMBDA_ZIP} is missing; run scripts/build.ps1 first")
    app = App()
    LocationServiceStack(
        app,
        "LaasLocationService",
        lambda_zip=LAMBDA_ZIP,
        env=Environment(region=REGION),
        description="LaaS: exact US address identity (learning project)",
    )
    app.synth()


if __name__ == "__main__":
    main()
