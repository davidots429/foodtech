"""Check the four independent stores for the two private chat TLS connections."""

import json
from pathlib import Path
import sys

from check_ai_claim_intake_tls import verify


if __name__ == "__main__":
    template = json.loads(Path(sys.argv[1]).read_text())
    names = {
        "Core": "foodtech/customer-core-chat-dev/tls",
        "Gateway": "foodtech/customer-chat-gateway-dev/tls",
        "GatewayInference": "foodtech/customer-chat-gateway-inference-dev/tls",
        "Inference": "foodtech/customer-chat-inference-dev/tls",
    }
    verify(template, sys.argv[2], set(names.values()))
    resources = {name: value for name, value in template["Resources"].items() if value["Type"] != "AWS::CDK::Metadata"}
    assert set(resources) == {prefix + kind for prefix in names for kind in ("TlsKey", "TlsBundle")}
    for prefix, name in names.items():
        secret, key = f"{prefix}TlsBundle", f"{prefix}TlsKey"
        assert resources[secret]["Properties"]["Name"] == name
        assert resources[secret]["Properties"]["KmsKeyId"] == {"Fn::GetAtt": [key, "Arn"]}
        assert template["Outputs"][secret + "Arn"]["Value"] == {"Ref": secret}
        assert template["Outputs"][key + "Arn"]["Value"] == {"Fn::GetAtt": [key, "Arn"]}
        assert resources[secret]["UpdateReplacePolicy"] == resources[key]["UpdateReplacePolicy"] == "Retain"
