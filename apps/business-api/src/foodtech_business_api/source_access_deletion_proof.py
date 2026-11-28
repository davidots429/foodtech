"""Record a source access attestation after the locked catalog residual check."""

import hashlib
import json
import re

from botocore.exceptions import ClientError

from .deletion_completion import _completion_tables, _condition_failed
from .source_read_registrar import SourceGrantConflict


class SourceAccessDeletionProof:
    """Verify source grants while their locked references are still available."""

    def __init__(self, *, account: str, inventory):
        self.registry, self.progress = _completion_tables(account)
        prefix = f"arn:aws:dynamodb:ap-southeast-2:{account}:table/"
        deletion = inventory.deletion
        if (inventory.cipher.source_table_arn != prefix + "foodtech-source-access-dev"
                or deletion.registry_table != "foodtech-deletion-registry-dev"
                or deletion.registrar.auth_table != "foodtech-auth-sessions-dev"
                or inventory.store.progress_table != "foodtech-deletion-progress-dev"
                or inventory.store.client is not deletion.client):
            raise ValueError("source attestation storage boundary mismatch")
        self.inventory, self.deletion, self.client = inventory, deletion, deletion.client
        self.encode = deletion.registrar._encode

    def record_verified(self, *, subject: str, request_id: str, expected_epoch: int, registry_version: int,
                        policy_version: str, writer_fence_digest: str) -> None:
        if (type(registry_version) is not int or not 1 <= registry_version < 2**63
                or not isinstance(policy_version, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", policy_version)
                or not isinstance(writer_fence_digest, str) or not re.fullmatch(r"[a-f0-9]{64}", writer_fence_digest)):
            raise ValueError("valid source attestation versions and writer fence required")

        account_key, registry_key, account, _, grants = self.deletion.verify_empty_scope(
            subject=subject, request_id=request_id, expected_epoch=expected_epoch)
        checks = self.inventory.retirement_conditions(subject=subject, request_id=request_id, grants=grants)
        # The encrypted inventory head is required even for an empty scope.
        if not checks:
            raise SourceGrantConflict("verified source grant inventory required")
        inventory_guards = []
        for action in checks:
            check = action["ConditionCheck"]
            if check["TableName"] != self.inventory.store.progress_table:
                raise SourceGrantConflict("source inventory points to a different storage boundary")
            inventory_guards.append({"ConditionCheck": {**check, "TableName": self.progress,
                "Key": self.encode(check["Key"]),
                "ExpressionAttributeValues": self.encode(check["ExpressionAttributeValues"]),
            }})

        common = {"registry_version": registry_version, "policy_version": policy_version}
        material = json.dumps({"schema": 1, "domain": "SOURCE_ACCESS", "request_id": request_id,
                               "auth_epoch": expected_epoch, **common, "fence": writer_fence_digest,
                               "references": grants}, sort_keys=True, separators=(",", ":")).encode("ascii")
        proof_key = self.encode({"pk": f"DELETION_ATTESTATION#SOURCE_ACCESS#{request_id}", "sk": "VERIFIED"})
        proof_fields = self.encode({
            **common, "state": "VERIFIED", "residual_count": 0, "writer_fence_digest": writer_fence_digest,
            "verification_digest": hashlib.sha256(material).hexdigest(),
        })
        proof_names = {f"#field{index}": field for index, field in enumerate(proof_fields)}
        proof_values = {f":{alias[1:]}": proof_fields[field] for alias, field in proof_names.items()}
        proof_assignments = ", ".join(f"{alias} = :{alias[1:]}" for alias in proof_names)

        grant_guard = " AND attribute_not_exists(#grants)"
        grant_values = {}
        if "source_read_grants" in account:
            grant_guard = " AND #grants = :grants"
            grant_values[":grants"] = grants
        try:
            self.client.transact_write_items(TransactItems=[
                {"ConditionCheck": {
                    "TableName": self.deletion.registrar.auth_table, "Key": account_key,
                    "ConditionExpression": "#epoch = :epoch AND suspended = :yes AND deletion_lock_request = :request "
                                           "AND withdrawal_request_id = :request AND withdrawal_status = :deleting "
                                           "AND withdrawal_requested_at = :requested AND withdrawal_deadline = :deadline "
                                           "AND withdrawal_epoch = :withdrawn" + grant_guard,
                    "ExpressionAttributeNames": {"#epoch": "epoch", "#grants": "source_read_grants"},
                    "ExpressionAttributeValues": self.encode({":epoch": expected_epoch, ":yes": True, ":request": request_id,
                        ":deleting": "DELETING", ":requested": account["withdrawal_requested_at"],
                        ":deadline": account["withdrawal_deadline"], ":withdrawn": account["withdrawal_epoch"],
                        **grant_values}),
                    "ReturnValuesOnConditionCheckFailure": "NONE",
                }},
                {"ConditionCheck": {
                    "TableName": self.registry, "Key": registry_key,
                    "ConditionExpression": "#state = :deleting AND request_id = :request AND #version = :version "
                                           "AND policy_version = :policy AND attribute_not_exists(reconciliation_hold_until)",
                    "ExpressionAttributeNames": {"#state": "status", "#version": "version"},
                    "ExpressionAttributeValues": self.encode({":deleting": "DELETING", ":request": request_id,
                        ":version": registry_version, ":policy": policy_version}),
                    "ReturnValuesOnConditionCheckFailure": "NONE",
                }},
                {"ConditionCheck": {
                    "TableName": self.progress,
                    "Key": self.encode({"pk": f"DELETION_ATTESTATION#WRITER_FENCE#{request_id}", "sk": "VERIFIED"}),
                    "ConditionExpression": "#state = :held AND registry_version = :version "
                                           "AND policy_version = :policy AND verification_digest = :digest",
                    "ExpressionAttributeNames": {"#state": "state"},
                    "ExpressionAttributeValues": self.encode({":held": "HELD", ":version": registry_version,
                        ":policy": policy_version, ":digest": writer_fence_digest}),
                    "ReturnValuesOnConditionCheckFailure": "NONE",
                }},
                *inventory_guards,
                {"Update": {"TableName": self.progress, "Key": proof_key,
                            "ConditionExpression": "attribute_not_exists(pk)",
                            "UpdateExpression": "SET " + proof_assignments,
                            "ExpressionAttributeNames": proof_names, "ExpressionAttributeValues": proof_values,
                            "ReturnValuesOnConditionCheckFailure": "NONE"}},
            ])
        except ClientError as error:
            if not _condition_failed(error):
                raise
            reasons = error.response.get("CancellationReasons", [])
            if (len(reasons) != len(inventory_guards) + 4 or reasons[-1].get("Code") != "ConditionalCheckFailed"
                    or any(reason.get("Code") != "None" for reason in reasons[:-1])):
                raise SourceGrantConflict("source attestation guards changed") from None
            existing = self.client.get_item(TableName=self.progress, Key=proof_key, ConsistentRead=True).get("Item")
            if existing != {**proof_key, **proof_fields}:
                raise SourceGrantConflict("source attestation changed while being recorded") from None
