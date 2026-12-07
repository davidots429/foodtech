"""Private invocation for the two demo-only Cognito HTTP operations."""

from functools import lru_cache
import json
import os
import re

import boto3
import jwt
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

SETTING = "FOODTECH_DEMO_COGNITO_RELAY_ARN"
MAX_RESPONSE = 65_536


def relay_arn(surface: str | None = None) -> str | None:
    from .runtime_tables import isolated_demo

    value = os.getenv(SETTING, "")
    if not isolated_demo():
        if value:
            raise ValueError("Cognito relay is isolated-demo only")
        return None
    demo = os.getenv("FOODTECH_RUNTIME_DEMO_NAME", "")
    match = re.fullmatch(
        r"arn:aws:lambda:ap-southeast-2:[0-9]{12}:function:foodtech-([a-z0-9-]+)-(customer|admin)-cognito-relay",
        value,
    )
    if not match or match[1] != demo or (surface and match[2] != surface):
        raise ValueError("Missing isolated-demo Cognito relay for this surface")
    return value


@lru_cache(maxsize=1)
def _lambda_client():
    # A timeout can follow a successful authorization-code exchange. Do not
    # let the SDK replay it. Normal SDK credentials come from the task role.
    return boto3.client("lambda", region_name="ap-southeast-2", config=Config(
        connect_timeout=2, read_timeout=11, retries={"total_max_attempts": 1, "mode": "standard"},
    ))


def invoke(arn: str, operation: str, **fields: str) -> dict:
    try:
        response = _lambda_client().invoke(
            FunctionName=arn, InvocationType="RequestResponse", LogType="None",
            Payload=json.dumps({"operation": operation, **fields}, separators=(",", ":")).encode(),
        )
        with response["Payload"] as stream:
            data = stream.read(MAX_RESPONSE + 1)
        if response.get("StatusCode") != 200 or response.get("FunctionError") or len(data) > MAX_RESPONSE:
            raise ValueError
        reply = json.loads(data)
        if not isinstance(reply, dict) or reply.get("ok") is not True or not isinstance(reply.get("data"), dict):
            raise ValueError
        return reply["data"]
    except (BotoCoreError, ClientError, OSError, KeyError, ValueError, TypeError):
        # Never surface invocation payload, remote response, credentials or
        # AWS error details in application logs or API errors.
        raise ValueError("Cognito relay request failed") from None


class _RelayJwkClient(jwt.PyJWKClient):
    def __init__(self, arn: str, issuer: str):
        super().__init__(f"{issuer}/.well-known/jwks.json")
        self.arn = arn

    def fetch_data(self) -> dict:
        data = invoke(self.arn, "jwks")
        if self.jwk_set_cache is not None:
            self.jwk_set_cache.put(data)
        return data


@lru_cache(maxsize=4)
def jwk_client(arn: str, issuer: str) -> jwt.PyJWKClient:
    return _RelayJwkClient(arn, issuer)
