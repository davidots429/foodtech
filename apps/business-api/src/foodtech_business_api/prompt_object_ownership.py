"""Exact, bounded ownership lookup for opaque prompt objects."""

import base64
import re
from dataclasses import dataclass, field
from uuid import uuid4

from .capsule_metadata import valid_entry_purpose
from .prompt_object_purge import (
    PromptObjectPurgePlan,
    prepare_prompt_object_purge,
    prompt_object_key,
    purge_prompt_objects,
)


@dataclass(frozen=True)
class PromptOwnerScope:
    purpose: str
    epoch: str
    pseudonym_digest: str = field(repr=False)

    def partition(self, approved_purpose: str) -> str:
        digest = self.pseudonym_digest
        if (not valid_entry_purpose(self.purpose) or self.purpose != approved_purpose
                or not isinstance(self.epoch, str)
                or not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", self.epoch)
                or self.epoch.startswith("0000") or not isinstance(digest, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{43}", digest)
                or base64.urlsafe_b64encode(base64.urlsafe_b64decode(digest + "=")).decode()[:-1] != digest):
            raise ValueError("invalid prompt ownership scope")
        return f"PROMPT_OWNER#{self.purpose}#{self.epoch}#{digest}"


@dataclass(frozen=True, repr=False)
class OwnedPromptPurgePlan:
    objects: PromptObjectPurgePlan
    owners: tuple[tuple[str, PromptOwnerScope], ...]


def _key(pk: str, sk: str) -> dict:
    return {"pk": {"S": pk}, "sk": {"S": sk}}


class PromptWritesInFlight(ValueError):
    """At least one owned object still has an unsettled upload."""


class PromptObjectOwnership:
    """Bind an object ID once. Only trusted, server-resolved scopes enter this boundary."""

    def __init__(self, client, *, account: str, purpose: str):
        if (not isinstance(account, str) or not re.fullmatch(r"[0-9]{12}", account)
                or not valid_entry_purpose(purpose)):
            raise ValueError("explicit development account and approved prompt purpose required")
        prefix = f"arn:aws:dynamodb:ap-southeast-2:{account}:table/foodtech-"
        self.table = prefix + "prompt-object-index-dev"
        self.auth = prefix + "auth-sessions-dev"
        self.client, self.account, self.purpose = client, account, purpose

    def reserve(self, *, scope: PromptOwnerScope, object_id: str, subject: str, auth_epoch: int) -> None:
        """Record a pending upload before issuing any S3 request.

        The caller resolves scope from a durable Capsule entry belonging to
        the same authenticated subject. A failed or ambiguous upload remains
        pending until a trusted process proves it can no longer commit.
        """
        prompt_object_key(object_id)
        if (not isinstance(scope, PromptOwnerScope) or not isinstance(subject, str) or not subject or len(subject.encode()) > 256
                or type(auth_epoch) is not int or not 0 <= auth_epoch < 2**63):
            raise ValueError("valid authenticated prompt writer required")
        partition = scope.partition(self.purpose)
        sort_key = f"OBJECT#{object_id}"
        self.client.transact_write_items(TransactItems=[
            {"ConditionCheck": {
                "TableName": self.auth,
                "Key": {"pk": {"S": f"USER#{subject}"}},
                "ConditionExpression": ("#epoch = :epoch AND attribute_not_exists(deletion_lock_request) "
                                        "AND (attribute_not_exists(suspended) OR suspended = :false)"),
                "ExpressionAttributeNames": {"#epoch": "epoch"},
                "ExpressionAttributeValues": {":epoch": {"N": str(auth_epoch)}, ":false": {"BOOL": False}},
                "ReturnValuesOnConditionCheckFailure": "NONE",
            }},
            {"Update": {
                "TableName": self.table,
                "Key": _key(sort_key, "OWNER"),
                "UpdateExpression": "SET owner_scope = :owner, write_pending = :pending",
                "ConditionExpression": "attribute_not_exists(pk)",
                "ExpressionAttributeValues": {":owner": {"S": partition}, ":pending": {"BOOL": True}},
                "ReturnValuesOnConditionCheckFailure": "NONE",
            }},
            {"Put": {"TableName": self.table, "Item": _key(partition, sort_key)}},
        ])

    def write(self, s3, *, scope: PromptOwnerScope, subject: str, auth_epoch: int,
              payload: bytes, max_bytes: int, key_arn: str) -> str:
        """Write once under a recorded reservation after upstream policy approval."""
        if (not isinstance(key_arn, str) or not re.fullmatch(
                rf"arn:aws:kms:ap-southeast-2:{self.account}:key/[A-Za-z0-9-]+", key_arn)
                or type(max_bytes) is not int or not isinstance(payload, bytes)
                or not 1 <= len(payload) <= max_bytes):
            raise ValueError("bounded prompt payload and dedicated key required")
        retries = s3.meta.config.retries
        if (not isinstance(retries, dict) or retries.get("total_max_attempts") != 1
                or s3.meta.region_name != "ap-southeast-2"):
            raise ValueError("prompt uploads require a single-attempt S3 client")
        object_id = str(uuid4())
        self.reserve(scope=scope, object_id=object_id, subject=subject, auth_epoch=auth_epoch)
        response = s3.put_object(
            Bucket=f"foodtech-prompts-{self.account}-dev",
            Key=prompt_object_key(object_id),
            Body=payload,
            IfNoneMatch="*",
            ExpectedBucketOwner=self.account,
            ServerSideEncryption="aws:kms",
            SSEKMSKeyId=key_arn,
        )
        version = response.get("VersionId")
        if (not isinstance(version, str) or not version or version == "null"
                or response.get("ResponseMetadata", {}).get("RetryAttempts") != 0):
            raise ValueError("prompt upload version could not be verified")
        self.client.update_item(
            TableName=self.table, Key=_key(f"OBJECT#{object_id}", "OWNER"),
            UpdateExpression="REMOVE write_pending",
            ConditionExpression="owner_scope = :owner AND write_pending = :pending",
            ExpressionAttributeValues={":owner": {"S": scope.partition(self.purpose)}, ":pending": {"BOOL": True}},
            ReturnValuesOnConditionCheckFailure="NONE",
        )
        return object_id

    def prepare_purge(self, s3, *, scopes: tuple[PromptOwnerScope, ...], max_pages: int,
                      max_objects: int, max_versions: int) -> OwnedPromptPurgePlan:
        """Resolve exact objects under a held writer fence and complete locked Capsule inventory."""
        if (not isinstance(scopes, tuple) or any(not isinstance(scope, PromptOwnerScope) for scope in scopes)
                or any(type(limit) is not int or limit <= 0 for limit in (max_pages, max_objects, max_versions))
                or len(scopes) > max_pages):
            raise ValueError("bounded prompt ownership query required")
        partitions = tuple(scope.partition(self.purpose) for scope in scopes)
        if len(set(partitions)) != len(partitions):
            raise ValueError("duplicate prompt ownership scopes")
        paginator = self.client.get_paginator("query")
        owners = {}
        remaining_pages = max_pages
        for scope, partition in zip(scopes, partitions, strict=True):
            pages = paginator.paginate(
                TableName=self.table, ConsistentRead=True,
                KeyConditionExpression="pk = :owner",
                ExpressionAttributeValues={":owner": {"S": partition}},
                PaginationConfig={"PageSize": min(max_objects + 1, 100)},
            )
            for page in pages:
                remaining_pages -= 1
                if remaining_pages < 0 or (remaining_pages == 0 and page.get("LastEvaluatedKey")):
                    raise ValueError("prompt ownership page limit exceeded")
                for row in page["Items"]:
                    sort_key = row["sk"]["S"]
                    if (not sort_key.startswith("OBJECT#") or row != _key(partition, sort_key)
                            or len(owners) >= max_objects):
                        raise ValueError("invalid or oversized prompt ownership inventory")
                    object_id = sort_key.removeprefix("OBJECT#")
                    prompt_object_key(object_id)
                    reverse_key = _key(sort_key, "OWNER")
                    binding = self.client.get_item(TableName=self.table, Key=reverse_key, ConsistentRead=True)
                    if object_id in owners:
                        raise ValueError("inconsistent prompt ownership inventory")
                    self._check_binding(binding.get("Item"), reverse_key, partition)
                    owners[object_id] = scope
            if remaining_pages == 0 and partition != partitions[-1]:
                raise ValueError("prompt ownership page limit exceeded")
        objects = prepare_prompt_object_purge(s3, owner=self.account, object_ids=tuple(sorted(owners)),
                                              max_objects=max_objects, max_versions=max_versions)
        return OwnedPromptPurgePlan(objects, tuple(sorted(owners.items())))

    def purge(self, s3, plan: OwnedPromptPurgePlan) -> int:
        """Apply a persisted plan under the writer fence, then erase each ownership pair.

        On retry the worker must reload the original plan. An inventory taken
        after any successful pair deletion cannot replace that baseline.
        """
        if (not isinstance(plan, OwnedPromptPurgePlan) or not isinstance(plan.objects, PromptObjectPurgePlan)
                or plan.objects.owner != self.account or not isinstance(plan.owners, tuple)
                or type(plan.objects.max_objects) is not int or not 0 < plan.objects.max_objects
                or len(plan.owners) > plan.objects.max_objects
                or any(not isinstance(row, tuple) or len(row) != 2 or not isinstance(row[1], PromptOwnerScope)
                       for row in plan.owners)
                or tuple(object_id for object_id, _ in plan.owners) != plan.objects.object_ids):
            raise ValueError("frozen prompt ownership purge plan required")
        pairs = []
        missing = []
        for object_id, scope in plan.owners:
            prompt_object_key(object_id)
            partition = scope.partition(self.purpose)
            sort_key = f"OBJECT#{object_id}"
            forward = _key(partition, sort_key)
            reverse = _key(sort_key, "OWNER")
            if self._pair_absent(forward, reverse, partition):
                missing.append(object_id)
            else:
                pairs.append((forward, reverse, partition))

        if missing:
            retry_check = prepare_prompt_object_purge(
                s3, owner=self.account, object_ids=tuple(missing),
                max_objects=plan.objects.max_objects, max_versions=plan.objects.max_versions,
            )
            if retry_check.observed:
                raise ValueError("prompt object remains after ownership removal")

        versions_removed = purge_prompt_objects(s3, plan.objects)
        for forward, reverse, partition in pairs:
            self.client.transact_write_items(TransactItems=[
                {"Delete": {"TableName": self.table, "Key": forward}},
                {"Delete": {
                    "TableName": self.table,
                    "Key": reverse,
                    "ConditionExpression": "attribute_not_exists(pk) OR owner_scope = :owner",
                    "ExpressionAttributeValues": {":owner": {"S": partition}},
                    "ReturnValuesOnConditionCheckFailure": "NONE",
                }},
            ])
            if not self._pair_absent(forward, reverse, partition):
                raise ValueError("prompt ownership remains after purge")
        return versions_removed

    def _pair_absent(self, forward: dict, reverse: dict, partition: str) -> bool:
        rows = self.client.transact_get_items(TransactItems=[
            {"Get": {"TableName": self.table, "Key": key}} for key in (forward, reverse)
        ])["Responses"]
        first, second = (row.get("Item") for row in rows)
        if first is None and second is None:
            return True
        if first != forward:
            raise ValueError("inconsistent prompt ownership inventory")
        self._check_binding(second, reverse, partition)
        return False

    @staticmethod
    def _check_binding(actual, key, partition):
        settled = key | {"owner_scope": {"S": partition}}
        if actual == (settled | {"write_pending": {"BOOL": True}}):
            raise PromptWritesInFlight("prompt upload still pending")
        if actual != settled:
            raise ValueError("inconsistent prompt ownership inventory")
