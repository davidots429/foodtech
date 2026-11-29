"""Authenticate a dedicated Sydney Fargate recovery role before opening the registry."""

import os
import re

import boto3
from botocore.config import Config

from .registry import DynamoRegistry


def registry_factory(*, role_name: str, role_arn: str):
    if os.getenv("AWS_EXECUTION_ENV") != "AWS_ECS_FARGATE":
        raise ValueError("explicit ECS recovery configuration required")
    role = re.fullmatch(rf"arn:aws:iam::([0-9]{{12}}):role/{re.escape(role_name)}", role_arn)
    if role is None:
        raise ValueError("reviewed recovery role required")
    account, region = role[1], "ap-southeast-2"
    session = boto3.Session(region_name=region)
    credentials = session.get_credentials()
    if credentials is None or credentials.method != "container-role":
        raise ValueError("ECS task credentials required")
    config = Config(retries={"mode": "standard", "total_max_attempts": 2}, connect_timeout=5,
                    read_timeout=15, proxies={}, ignore_configured_endpoint_urls=True,
                    account_id_endpoint_mode="disabled")
    identity = session.client("sts", config=config, endpoint_url=f"https://sts.{region}.amazonaws.com").get_caller_identity()
    expected = rf"arn:aws:sts::{account}:assumed-role/{re.escape(role_name)}/[A-Za-z0-9+=,.@_-]{{2,64}}"
    if identity.get("Account") != account or not re.fullmatch(expected, identity.get("Arn", "")):
        raise ValueError("unexpected recovery caller")
    endpoint = f"https://dynamodb.{region}.amazonaws.com"
    client = session.client("dynamodb", config=config, endpoint_url=endpoint)
    resource = session.resource("dynamodb", config=config, endpoint_url=endpoint)

    def factory(period):
        return DynamoRegistry("foodtech-ai-execution-registry-dev", period, resource=resource,
                              client=client, auth_table="foodtech-auth-sessions-dev")

    return factory
