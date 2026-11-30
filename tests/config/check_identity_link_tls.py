"""Check the two independent empty TLS stores for private identity linkage."""

import json
from pathlib import Path
import sys

ACCOUNT = "573693340100"
PEERS = {
    "IdentityLink": "foodtech/identity-link-dev/tls",
    "CustomerCoreIdentityLink": "foodtech/customer-core-identity-link-dev/tls",
}


def check(template):
    resources = {
        name: item for name, item in template["Resources"].items() if item["Type"] != "AWS::CDK::Metadata"
    }
    assert set(resources) == {prefix + kind for prefix in PEERS for kind in ("TlsKey", "TlsBundle")}
    assert set(template["Outputs"]) == {name + "Arn" for name in resources}
    for peer, name in PEERS.items():
        secret_name, key_name = f"{peer}TlsBundle", f"{peer}TlsKey"
        secret, key = resources[secret_name], resources[key_name]
        assert secret["Type"] == "AWS::SecretsManager::Secret"
        assert secret["Properties"]["Name"] == name
        assert not {"SecretString", "GenerateSecretString"}.intersection(secret["Properties"])
        key_arn = {"Fn::GetAtt": [key_name, "Arn"]}
        assert secret["Properties"]["KmsKeyId"] == key_arn
        assert template["Outputs"][secret_name + "Arn"]["Value"] == {"Ref": secret_name}
        assert template["Outputs"][key_name + "Arn"]["Value"] == key_arn
        assert all(resource[directive] == "Retain" for resource in (secret, key)
                   for directive in ("DeletionPolicy", "UpdateReplacePolicy"))
        assert key["Properties"]["MultiRegion"] is False
        assert key["Properties"]["EnableKeyRotation"] is True
        statements = key["Properties"]["KeyPolicy"]["Statement"]
        assert {statement["Sid"] for statement in statements} == {
            "AccountAdministration", "CryptographyThroughOwnSecretNamespace",
        }
        assert all(statement["Principal"] == {"AWS": f"arn:aws:iam::{ACCOUNT}:root"} for statement in statements)
        crypto, = (statement for statement in statements if statement["Sid"] == "CryptographyThroughOwnSecretNamespace")
        assert set(crypto["Action"]) == {"kms:Decrypt", "kms:GenerateDataKey"}
        arn = f"arn:aws:secretsmanager:ap-southeast-2:{ACCOUNT}:secret:{name}-"
        assert crypto["Condition"] == {
            "StringEquals": {"kms:ViaService": "secretsmanager.ap-southeast-2.amazonaws.com",
                             "kms:CallerAccount": ACCOUNT},
            "StringLike": {"kms:EncryptionContext:SecretARN": arn + "*"},
            "StringNotLike": {"kms:EncryptionContext:SecretARN": arn + "???????*"},
        }


if __name__ == "__main__":
    check(json.loads(Path(sys.argv[1]).read_text()))
