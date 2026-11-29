"""Private administrator registration of a non-executable custom model trial."""

import asyncio
from datetime import datetime, timezone
import os
from typing import Annotated, Literal
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import boto3
from boto3.dynamodb.types import TypeSerializer
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, StringConstraints, UUID4

from foodtech_contracts.model_review import ADMIN_TRIAL_MODEL_PREFIX, model_review_writes, trial_model_record
from .auth import _csrf, _session
from .subject_identity import valid_subject


TRIAL_ROUTE = "/api/admin/model-reviews/trial"
REGISTRY_TABLE = "foodtech-ai-execution-registry-dev"
AUTH_TABLE = "foodtech-auth-sessions-dev"
router = APIRouter()


class ModelTrial(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: Literal["ollama", "openai", "google", "anthropic"]
    provider_model_id: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}$",
                                                       strict=True)]
    artifact_sha256: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$", strict=True)]
    requested_tier: Literal["TIER_1", "TIER_2", "TIER_3"]


class ModelTrialConflict(Exception):
    def __init__(self, existing_candidate: str | None = None):
        self.existing_candidate = existing_candidate


class ModelTrialAuthorizationChanged(Exception):
    pass


class DynamoModelTrialStore:
    def __init__(self, client):
        self.client = client
        self.serializer = TypeSerializer()

    @classmethod
    def from_env(cls):
        if (os.getenv("FOODTECH_AI_REGISTRY_TABLE") != REGISTRY_TABLE or os.getenv("FOODTECH_AUTH_TABLE") != AUTH_TABLE
                or os.getenv("FOODTECH_PRINCIPAL_PROVISIONING_ENABLED") != "true"):
            raise ValueError("model trial registration requires the strict development tables")
        return cls(boto3.client("dynamodb", region_name="ap-southeast-2", config=Config(
            connect_timeout=3, read_timeout=5, retries={"total_max_attempts": 2})))

    def _encode(self, values):
        return {name: self.serializer.serialize(value) for name, value in values.items()}

    def register(self, trial: ModelTrial, *, subject: str, epoch: int, submission: UUID) -> dict:
        if not valid_subject(subject) or type(epoch) is not int or not 0 <= epoch < 2**63:
            raise ModelTrialAuthorizationChanged()
        identity = f"foodtech:model-trial:{subject}:{submission}"
        model_id = f"{ADMIN_TRIAL_MODEL_PREFIX}{uuid5(NAMESPACE_URL, identity)}"
        record = trial_model_record(model_id, trial.provider, trial.requested_tier, trial.artifact_sha256,
                                    provider_model_id=trial.provider_model_id)
        check = {"ConditionCheck": {"TableName": AUTH_TABLE, "Key": self._encode({"pk": f"USER#{subject}"}),
            "ConditionExpression": "attribute_exists(pk) AND #epoch = :epoch AND attribute_not_exists(deletion_lock_request) "
                                   "AND (attribute_not_exists(suspended) OR suspended = :false) "
                                   "AND (attribute_not_exists(admin_blocked) OR admin_blocked = :false)",
            "ExpressionAttributeNames": {"#epoch": "epoch"},
            "ExpressionAttributeValues": self._encode({":epoch": epoch, ":false": False}),
            "ReturnValuesOnConditionCheckFailure": "NONE"}}
        writes = model_review_writes(REGISTRY_TABLE, self._encode, record, actor=subject,
                                     changed_at=datetime.now(timezone.utc).isoformat())
        try:
            self.client.transact_write_items(TransactItems=[check, *writes], ClientRequestToken=str(uuid4()))
        except self.client.exceptions.TransactionCanceledException as error:
            codes = tuple(reason.get("Code") for reason in (error.response.get("CancellationReasons") or []))
            if codes[:1] == ("ConditionalCheckFailed",):
                raise ModelTrialAuthorizationChanged() from error
            # Both keys exist for this actor and submission. The original body is not read.
            if len(codes) == 3 and codes[0] in {None, "None"} and codes[1:] == ("ConditionalCheckFailed",) * 2:
                raise ModelTrialConflict(model_id) from error
            if "ConditionalCheckFailed" in codes[1:]:
                raise ModelTrialConflict() from error
            raise
        return {"model_id": model_id, "revision": 1, "state": "TRIAL"}


@router.post(TRIAL_ROUTE, status_code=201)
async def register_model_trial(request: Request, body: ModelTrial, response: Response,
                               submission: Annotated[UUID4, Header(alias="Idempotency-Key")]) -> dict:
    store = getattr(request.app.state, "admin_model_trial_store", None)
    if store is None:
        raise HTTPException(404)
    session = await _session(request, "admin")
    _csrf(request, session)
    if "://" in body.provider_model_id:
        raise HTTPException(422, "공급자 모델 ID 형식이 올바르지 않습니다.")
    try:
        receipt = await asyncio.to_thread(store.register, body, subject=session.subject, epoch=session.epoch,
                                          submission=submission)
    except ModelTrialAuthorizationChanged:
        raise HTTPException(401, "관리자 권한이 변경되었습니다.") from None
    except ModelTrialConflict as conflict:
        detail = ({"message": "이 등록 요청은 이미 처리되었습니다.", "model_id": conflict.existing_candidate}
                  if conflict.existing_candidate else "모델 시험 등록이 충돌했습니다.")
        raise HTTPException(409, detail) from None
    except (BotoCoreError, ClientError):
        raise HTTPException(503, "모델 시험 등록 상태를 확인하지 못했습니다.") from None
    response.headers["Cache-Control"] = "no-store"
    return receipt
