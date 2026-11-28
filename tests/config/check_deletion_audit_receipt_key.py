"""Validate the single dedicated HMAC receipt key in the optional stack."""

import json
import sys
from pathlib import Path


template = json.loads(Path(sys.argv[1]).read_text())
resources = template["Resources"]
key_id, = [name for name, resource in resources.items() if resource["Type"] == "AWS::KMS::Key"]
assert all(resource["Type"] in ("AWS::CDK::Metadata", "AWS::KMS::Key") for resource in resources.values())
key = resources[key_id]
assert key["DeletionPolicy"] == key["UpdateReplacePolicy"] == "Retain"
properties = key["Properties"]
assert properties["KeySpec"] == "HMAC_256" and properties["KeyUsage"] == "GENERATE_VERIFY_MAC"
assert not properties.get("EnableKeyRotation")
assert not properties.get("MultiRegion")
assert template["Outputs"]["DeletionAuditReceiptKeyArn"]["Value"] == {"Fn::GetAtt": [key_id, "Arn"]}
