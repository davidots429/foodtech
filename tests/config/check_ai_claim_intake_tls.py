"""Check that the ECS peers receive separate empty, key-scoped TLS stores."""
import json
import sys
from pathlib import Path


def verify(template, account, names=None):
    resources = template["Resources"]
    keys = {name: item for name, item in resources.items() if item["Type"] == "AWS::KMS::Key"}
    stores = [item for item in resources.values() if item["Type"] == "AWS::SecretsManager::Secret"]
    if names is None:
        names = {"foodtech/ai-claim-intake-dev/tls", "foodtech/ai-claim-business-api-dev/tls"}
    assert len(keys) == len(stores) == len(names)
    assert {item["Properties"]["Name"] for item in stores} == names
    assert len({item["Properties"]["KmsKeyId"]["Fn::GetAtt"][0] for item in stores}) == len(names)
    for store in stores:
        properties = store["Properties"]
        assert not {"SecretString", "GenerateSecretString"}.intersection(properties)
        assert store["DeletionPolicy"] == "Retain"
        key = keys[properties["KmsKeyId"]["Fn::GetAtt"][0]]
        assert key["DeletionPolicy"] == "Retain"
        assert key["Properties"]["EnableKeyRotation"] is True
        policy = key["Properties"]["KeyPolicy"]["Statement"]
        crypto, = [item for item in policy if item["Sid"] == "CryptographyThroughOwnSecretNamespace"]
        assert crypto["Condition"] == {
            "StringEquals": {"kms:ViaService": "secretsmanager.ap-southeast-2.amazonaws.com",
                             "kms:CallerAccount": account},
            "StringLike": {"kms:EncryptionContext:SecretARN":
                           f"arn:aws:secretsmanager:ap-southeast-2:{account}:secret:{properties['Name']}-??????"},
        }


if __name__ == "__main__":
    verify(json.loads(Path(sys.argv[1]).read_text()), sys.argv[2])
