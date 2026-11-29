"""Shared model review records and conditional transaction writes."""

import re

from .subject_identity import valid_subject

ADMIN_TRIAL_MODEL_PREFIX = "admin-trial-"


def is_admin_trial_model_id(value: str) -> bool:
    return isinstance(value, str) and value.startswith(ADMIN_TRIAL_MODEL_PREFIX)


def model_review_key(model_id: str, revision: int) -> dict[str, str]:
    if type(revision) is not int or not 1 <= revision < 2**63:
        raise ValueError("invalid custom model revision")
    if not model_id or len(model_id) > 256:
        raise ValueError("record identifier must contain 1-256 characters")
    return {"pk": f"MODELREVIEW#{model_id}", "sk": f"REVISION#{revision:019d}"}


def model_review_digest(value: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[a-f0-9]{64}", value) is None:
        raise ValueError("a lowercase SHA-256 digest is required")
    return value


def trial_model_record(model_id, provider, tier, artifact_sha256, *, provider_model_id=None,
                       input_cost_ceiling_usd=None, output_cost_ceiling_usd=None, price_version=None):
    record = {"pk": f"MODEL#{model_id}", "sk": "META", "model_id": model_id,
              "provider": provider, "tier": tier, "local": provider == "ollama", "custom": True,
              "state": "TRIAL", "version": 1, "review_schema": 1,
              "artifact_sha256": model_review_digest(artifact_sha256), "regression_passed": False,
              "approved_at": None, "approved_by": None, "activated_at": None,
              "input_cost_ceiling_usd": input_cost_ceiling_usd,
              "output_cost_ceiling_usd": output_cost_ceiling_usd, "price_version": price_version}
    if provider_model_id is not None:
        record["provider_model_id"] = provider_model_id
    return record


def model_review_writes(table, encode, current, *, actor, changed_at, previous=None):
    if not valid_subject(actor):
        raise ValueError("an opaque review actor identifier is required")
    history = {**current, **model_review_key(current["model_id"], current["version"]),
               "changed_by": actor, "changed_at": changed_at}
    put = {"TableName": table, "Item": encode(current), "ConditionExpression": "attribute_not_exists(pk)",
           "ReturnValuesOnConditionCheckFailure": "NONE"}
    if previous is not None:
        put.update(ConditionExpression="#version = :version AND #state = :state AND "
                       "review_schema = :schema AND artifact_sha256 = :artifact",
                   ExpressionAttributeNames={"#version": "version", "#state": "state"},
                   ExpressionAttributeValues=encode({":version": previous["version"],
                       ":state": previous["state"], ":schema": previous["review_schema"],
                       ":artifact": previous["artifact_sha256"]}))
    return [{"Put": put}, {"Put": {"TableName": table, "Item": encode(history),
        "ConditionExpression": "attribute_not_exists(pk)", "ReturnValuesOnConditionCheckFailure": "NONE"}}]
