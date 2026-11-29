"""Local browser harness with real HTTP/mTLS and synthetic-only backends.

No AWS API or paid provider is called. Auth, storage, KMS and provider behavior
are explicit in-memory test doubles. The customer UI and three HTTP services
are the production applications.
"""

import asyncio
import argparse
import base64
import ipaddress
import json
import os
import signal
import socket
import threading
import time
import ssl
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from queue import Empty, SimpleQueue
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import patch

import httpx
import uvicorn
import boto3
from aws_cryptographic_material_providers.mpl import AwsCryptographicMaterialProviders
from aws_cryptographic_material_providers.mpl.config import MaterialProvidersConfig
from aws_cryptographic_material_providers.mpl.models import AesWrappingAlg, CreateRawAesKeyringInput
from botocore.exceptions import ClientError
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "apps" / "ai-gateway" / "tests"))
from test_registry import AtomicClient, MemoryResource  # noqa: E402

from foodtech_ai_gateway import serve as gateway_serve  # noqa: E402
from foodtech_ai_gateway.claim_check import ClaimCipher  # noqa: E402
from foodtech_ai_gateway.claim_check_queue import ClaimCheckQueue, DynamoClaimStore  # noqa: E402
from foodtech_ai_gateway.external_claim_intake import ExternalClaimIntake  # noqa: E402
from foodtech_ai_gateway.external_claim_worker import ExternalClaimWorker  # noqa: E402
from foodtech_ai_gateway.external_flow import FIXTURE_PROMPT  # noqa: E402
from foodtech_ai_gateway.main import app as gateway_app  # noqa: E402
from foodtech_ai_gateway.policy import Credential, Model, Tier  # noqa: E402
from foodtech_ai_gateway.provider import ProviderResult  # noqa: E402
from foodtech_ai_gateway.registry import DynamoRegistry  # noqa: E402
from foodtech_ai_gateway.service import GatewayService  # noqa: E402
from foodtech_ai_gateway.vault import DynamoCredentialVault  # noqa: E402
from foodtech_business_api import ai as business_ai  # noqa: E402
from foodtech_business_api import auth as business_auth  # noqa: E402
from foodtech_business_api import credentials as business_credentials  # noqa: E402
from foodtech_business_api.main import app as business_app  # noqa: E402
from foodtech_business_api.serve_claim_business_api import app as claim_business_app  # noqa: E402
from foodtech_credential_registration.main import app as registration_app  # noqa: E402
from foodtech_credential_registration.registration import (  # noqa: E402
    CredentialRegistrar, TenantPseudonymizer, TransferKey,
)
from foodtech_credential_registration.storage import CredentialWriter  # noqa: E402


TENANT = "synthetic-browser-customer"
CSRF = "synthetic-browser-csrf"
DUMMY_KEY = "synthetic-browser-key"
MODEL = "gpt-4o-mini"
REGION = "ap-southeast-2"
ACCOUNT = "573693340100"
REGISTRY_TABLE = "foodtech-ai-execution-registry-dev"
VAULT_TABLE = "foodtech-ai-credential-vault-dev"
VAULT_STACK = "FoodtechCredentialVault-dev"


def free_listener() -> socket.socket:
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(16)
    return listener


def certificates(directory: Path) -> tuple[str, str, str, str, str, str, str]:
    now = datetime.now(timezone.utc)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Foodtech synthetic CA")])
    ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name)
          .public_key(ca_key.public_key()).serial_number(x509.random_serial_number())
          .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(hours=1))
          .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
          .sign(ca_key, hashes.SHA256()))
    ca_path = directory / "ca.pem"
    ca_path.write_bytes(ca.public_bytes(serialization.Encoding.PEM))

    def issue(name: str, usage: ExtendedKeyUsageOID, *, server: bool) -> tuple[str, str]:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        builder = (x509.CertificateBuilder().subject_name(x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, name)]))
            .issuer_name(ca_name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(hours=1))
            .add_extension(x509.ExtendedKeyUsage([usage]), critical=False))
        if server:
            builder = builder.add_extension(x509.SubjectAlternativeName([
                x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
        certificate = builder.sign(ca_key, hashes.SHA256())
        cert_path, key_path = directory / f"{name}.pem", directory / f"{name}.key"
        cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
        key_path.write_bytes(key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()))
        key_path.chmod(0o600)
        return str(cert_path), str(key_path)

    gateway_cert, gateway_key = issue("gateway", ExtendedKeyUsageOID.SERVER_AUTH, server=True)
    registration_cert, registration_key = issue(
        "registration", ExtendedKeyUsageOID.SERVER_AUTH, server=True)
    client_cert, client_key = issue("business", ExtendedKeyUsageOID.CLIENT_AUTH, server=False)
    return str(ca_path), gateway_cert, gateway_key, registration_cert, registration_key, client_cert, client_key


class SyntheticRegistrar:
    def __init__(self, registry: DynamoRegistry, secrets: dict[str, bytes]):
        self.registry = registry
        self.secrets = secrets
        self.private = rsa.generate_private_key(public_exponent=65537, key_size=4096)
        self.transfer = self

    def public_descriptor(self) -> dict:
        public = self.private.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        return {"key_version": "synthetic-v1", "algorithm": "RSA-OAEP-SHA-256",
                "public_key_spki_base64": base64.b64encode(public).decode(),
                "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()}

    def register(self, tenant_id: str, provider: str, key_version: str,
                 ciphertext_base64: str, expected_epoch: int) -> str:
        if expected_epoch != 0:
            raise ValueError("synthetic epoch rejected")
        if tenant_id != TENANT or provider != "openai" or key_version != "synthetic-v1":
            raise ValueError("synthetic registration contract rejected")
        plaintext = self.private.decrypt(base64.b64decode(ciphertext_base64, validate=True),
                                         padding.OAEP(mgf=padding.MGF1(hashes.SHA256()),
                                                      algorithm=hashes.SHA256(), label=None))
        if plaintext != DUMMY_KEY.encode():
            raise ValueError("only the published synthetic key is accepted")
        credential_id = str(uuid4())
        self.secrets[credential_id] = plaintext
        self.registry.create_credential(Credential(
            credential_id, tenant_id, provider, "ACTIVE", None, "synthetic-pseudonym"),
            vault_ref=f"vault:{credential_id}")
        return credential_id


class SyntheticVault:
    def __init__(self, secrets: dict[str, bytes]):
        self.secrets = secrets

    def read(self, credential: Credential) -> str:
        if credential.vault_ref != f"vault:{credential.credential_id}":
            raise ValueError("vault reference mismatch")
        return credential.credential_id

    def decrypt(self, credential_id: str) -> bytearray:
        return bytearray(self.secrets[credential_id])


class SyntheticProvider:
    def __init__(self):
        self.calls = 0

    async def generate(self, provider: str, model_id: str, prompt: str,
                       api_key: bytearray) -> ProviderResult:
        if provider != "openai" or model_id != MODEL or \
                bytes(api_key) != DUMMY_KEY.encode() or "synthetic" not in prompt:
            raise ValueError("synthetic provider contract rejected")
        self.calls += 1
        return ProviderResult("합성 공급자 응답: 권장 조리조건은 운영자가 검토한 뒤 활용합니다.",
                              Decimal("0.0002"), 24, 30)


class SyntheticClaimClient(AtomicClient):
    """Provide the low-level claim item API on the real transaction fixture."""

    def get_item(self, *, TableName, Key, ConsistentRead, **_projection):
        assert TableName in {"synthetic-browser-registry", "synthetic-claims"}
        row = self.table.get_item(Key=self._decode(Key), ConsistentRead=ConsistentRead).get("Item")
        return {"Item": self.registry._av(row)} if row else {}

    def delete_item(self, *, TableName, Key, ExpressionAttributeValues, **kwargs):
        assert TableName == "synthetic-claims"
        assert kwargs["ReturnValues"] == kwargs["ReturnValuesOnConditionCheckFailure"] == "NONE"
        key, expected = self._decode(Key), self._decode(ExpressionAttributeValues)
        locator = (key["pk"], key["sk"])
        row = self.table.items.get(locator)
        if row is None:
            return {}
        if (row["attempt_id"], row["tenant_pseudonym"], row["expires_at"]) != (
            expected[":attempt"], expected[":tenant"], expected[":expires"],
        ):
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "DeleteItem")
        del self.table.items[locator]
        return {}


class SyntheticClaimQueue:
    def __init__(self):
        self.pending: SimpleQueue = SimpleQueue()
        self.sent: list[dict] = []
        self.deleted: list[str] = []

    def send_message(self, *, QueueUrl, MessageBody):
        assert QueueUrl == "synthetic-claims"
        assert set(json.loads(MessageBody)) == {"job_id", "attempt_id", "tenant_pseudonym", "expires_at"}
        message = {"Body": MessageBody, "ReceiptHandle": str(uuid4()),
                   "Attributes": {"ApproximateReceiveCount": "1"}}
        self.sent.append(message)
        self.pending.put(message)
        return {"MessageId": message["ReceiptHandle"]}

    def receive_message(self, *, QueueUrl, MaxNumberOfMessages, **_options):
        assert QueueUrl == "synthetic-claims" and MaxNumberOfMessages == 1
        try:
            return {"Messages": [self.pending.get_nowait()]}
        except Empty:
            return {"Messages": []}

    def delete_message(self, *, QueueUrl, ReceiptHandle):
        assert QueueUrl == "synthetic-claims"
        self.deleted.append(ReceiptHandle)


def synthetic_claim_cipher():
    providers = AwsCryptographicMaterialProviders(config=MaterialProvidersConfig())
    keyring = providers.create_raw_aes_keyring(input=CreateRawAesKeyringInput(
        key_namespace="synthetic-browser", key_name="synthetic-claims", wrapping_key=os.urandom(32),
        wrapping_alg=AesWrappingAlg.ALG_AES256_GCM_IV12_TAG16,
    ))
    return ClaimCipher(kms_client=object(), key_arn=f"arn:aws:kms:{REGION}:000000000000:key/synthetic",
                       environment="dev", providers=SimpleNamespace(create_aws_kms_keyring=lambda **_: keyring))


async def run_synthetic_claim_worker(queue, worker, ready):
    while not ready.is_set():
        await asyncio.sleep(0.05)
    while True:
        messages = queue.receive(wait_seconds=0)
        if messages:
            outcome = await asyncio.to_thread(worker.process, messages[0])
            if outcome != "SETTLED":
                raise RuntimeError("synthetic queued execution did not settle")
        else:
            await asyncio.sleep(0.05)


async def start_server(app, listener: socket.socket, *, cert: str | None = None,
                       key: str | None = None, ca: str | None = None):
    config = uvicorn.Config(app, host="127.0.0.1", port=listener.getsockname()[1],
                            ssl_certfile=cert, ssl_keyfile=key, ssl_ca_certs=ca,
                            ssl_cert_reqs=ssl.CERT_REQUIRED if cert else ssl.CERT_NONE,
                            proxy_headers=False, access_log=False, log_level="error",
                            lifespan="off")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve(sockets=[listener]))
    for _ in range(100):
        if server.started:
            return server, task
        await asyncio.sleep(0.05)
    raise TimeoutError("test service did not start")


async def wait_for_web(web_url: str) -> None:
    async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
        for _ in range(100):
            try:
                response = await client.get(f"{web_url}/")
                if response.status_code == 200:
                    return
            except httpx.TransportError:
                pass
            await asyncio.sleep(0.1)
    raise TimeoutError("customer web did not start")


async def smoke_test(created: dict[str, str], web_url: str, release_claim=None) -> dict:
    async with httpx.AsyncClient(base_url=web_url, timeout=90,
                                 trust_env=False) as client:
        account = await client.get("/api/customer/me")
        assert account.status_code == 200 and account.json()["csrf"] == CSRF, f"customer account HTTP {account.status_code}"
        descriptor_response = await client.get("/api/customer/credentials/transfer-key")
        assert descriptor_response.status_code == 200
        descriptor = descriptor_response.json()
        public = serialization.load_der_public_key(base64.b64decode(
            descriptor["public_key_spki_base64"]))
        ciphertext = public.encrypt(DUMMY_KEY.encode(), padding.OAEP(
            mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
        headers = {"X-CSRF-Token": CSRF}
        registered = await client.post("/api/customer/credentials", headers=headers,
                                       json={"provider": "openai", "key_version": descriptor["key_version"],
                                             "ciphertext_base64": base64.b64encode(ciphertext).decode()})
        assert registered.status_code == 201, registered.text
        credential_id = registered.json()["credential_id"]
        created["credential_id"] = credential_id
        preview = await client.post("/api/customer/ai/external/preview", headers=headers,
                                    json={"model_id": MODEL, "credential_id": credential_id})
        assert preview.status_code == 201, preview.text
        quote = preview.json()
        created["quote_id"] = quote["quote_id"]
        created["execution_id"] = quote["execution_id"]
        confirmed = await client.post(
            f"/api/customer/ai/external/quotes/{quote['quote_id']}/confirm",
            headers=headers, json={"notice_version": quote["notice_version"]})
        if release_claim is None:
            assert confirmed.status_code == 200 and confirmed.json()["state"] == "SUCCEEDED", confirmed.text
        else:
            assert confirmed.status_code == 202 and confirmed.json()["state"] == "PENDING", confirmed.text
            states = []
            stream = f"/api/customer/ai/executions/{quote['execution_id']}/events"
            async with client.stream("GET", stream) as events:
                assert events.status_code == 200
                async for line in events.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    data = json.loads(line[6:])
                    if "state" in data:
                        assert data["execution_id"] == quote["execution_id"]
                        states.append(data["state"])
                        if data["state"] == "PENDING":
                            release_claim(quote["execution_id"])
            assert states[0] == "PENDING" and states[-1] == "SUCCEEDED", states
        status = await client.get(f"/api/customer/ai/executions/{quote['execution_id']}/status")
        assert status.status_code == 200 and status.json()["actual_cost_usd"] == "0.0002"
        return {"registration": True, "preview": True, "consent": True,
                "synthetic_execution": True, "settlement": True, "mtls": True}


def aws_backends():
    session = boto3.Session(profile_name="foodtech", region_name=REGION)
    if session.client("sts").get_caller_identity()["Account"] != ACCOUNT:
        raise RuntimeError("unexpected AWS account")
    resource = session.resource("dynamodb")
    if resource.Table(REGISTRY_TABLE).scan(Select="COUNT")["Count"] != 0 or \
            resource.Table(VAULT_TABLE).scan(Select="COUNT")["Count"] != 0:
        raise RuntimeError("development credential tables must be empty for this test")
    outputs = session.client("cloudformation").describe_stacks(StackName=VAULT_STACK)
    keys = {entry["OutputKey"]: entry["OutputValue"]
            for entry in outputs["Stacks"][0]["Outputs"]}
    kms = session.client("kms")
    period = datetime.now(timezone.utc).strftime("%Y-%m")
    registry = DynamoRegistry(REGISTRY_TABLE, period, resource=resource,
                              client=session.client("dynamodb"), auth_table="foodtech-auth-sessions-dev")
    registrar = CredentialRegistrar(
        CredentialWriter(VAULT_TABLE, "dev", keys["CredentialStorageKeyArn"],
                         resource=resource, kms_client=kms), REGISTRY_TABLE,
        TransferKey(keys["CredentialTransferKeyArn"], period, kms_client=kms),
        TenantPseudonymizer(keys["CredentialPseudonymKeyArn"], "v1", kms_client=kms),
        auth_table="foodtech-auth-sessions-dev", dynamodb_client=session.client("dynamodb"))
    vault = DynamoCredentialVault(VAULT_TABLE, "dev", {keys["CredentialStorageKeyArn"]},
                                  resource=resource, kms_client=kms)
    return registry, registrar, vault, resource


def cleanup_aws(resource, period: str, created: dict[str, str]) -> None:
    registry_table, vault_table = resource.Table(REGISTRY_TABLE), resource.Table(VAULT_TABLE)
    execution_id = created.get("execution_id")
    if execution_id:
        registry_table.delete_item(Key={"pk": f"ACTIVE#{TENANT}", "sk": f"EXEC#{execution_id}"})
    credential_id = created.get("credential_id")
    if credential_id:
        key = {"pk": f"CREDENTIAL#{credential_id}", "sk": "META"}
        vault_table.delete_item(Key=key)
        registry_table.delete_item(Key=key)
    for kind, identifier, sort in (
        ("EXEC", created.get("execution_id"), "RESULT"),
        ("EXEC", created.get("execution_id"), "META"),
        ("CONSENT", created.get("quote_id"), "META"),
        ("QUOTE", created.get("quote_id"), "META"),
        ("MODEL", MODEL, "META"),
        ("LIMIT", f"{period}#TENANT#{TENANT}", "META"),
        ("LIMIT", f"{period}#PROVIDER#openai", "META"),
        ("LIMIT", f"{period}#PROJECT#GLOBAL", "META"),
    ):
        if identifier:
            registry_table.delete_item(Key={"pk": f"{kind}#{identifier}", "sk": sort})


async def queued_business_proxy(scope, receive, send):
    path = scope.get("path", "")
    claim_path = path.startswith(("/api/customer/ai/external/", "/api/customer/ai/executions/"))
    target = claim_business_app if claim_path else business_app
    await target(scope, receive, send)


async def main(*, smoke_only: bool, aws: bool, queued: bool = False) -> None:
    period = datetime.now(timezone.utc).strftime("%Y-%m")
    resource = None
    if aws and queued:
        raise ValueError("queued browser harness uses synthetic resources only")
    if aws:
        registry, registrar, vault, resource = aws_backends()
    else:
        registry_resource = MemoryResource()
        factory = SyntheticClaimClient if queued else AtomicClient
        registry = DynamoRegistry("synthetic-browser-registry", period,
                                  resource=registry_resource,
                                  client=factory(registry_resource.table), auth_table="auth-test")
        if queued:
            registry.client.registry = registry
            registry.client.auth_states[f"USER#{TENANT}"] = {"epoch": 0}
        secrets: dict[str, bytes] = {}
        registrar = SyntheticRegistrar(registry, secrets)
        vault = SyntheticVault(secrets)
    created: dict[str, str] = {}
    temp = tempfile.TemporaryDirectory(prefix="foodtech-synthetic-browser-")
    servers = []
    listeners = []
    vite = None
    worker_task = None
    try:
        now = datetime.now(timezone.utc)
        registry.create_model(Model(MODEL, "openai", Tier.TIER_3, "ACTIVE", False,
                                    True, now, now,
                                    input_cost_ceiling_usd=Decimal("0.000001"),
                                    output_cost_ceiling_usd=Decimal("0.000001"),
                                    price_version="synthetic-v1"))
        registry.create_limit("TENANT", TENANT, Decimal("1"), calls_remaining=3)
        registry.create_limit("PROVIDER", "openai", Decimal("1"))
        registry.create_limit("PROJECT", "GLOBAL", Decimal("1"))
        ca, gateway_cert, gateway_key, registration_cert, registration_key, \
            client_cert, client_key = certificates(Path(temp.name))
        gateway_listener, registration_listener, business_listener = (
            free_listener(), free_listener(), free_listener())
        listeners = [gateway_listener, registration_listener, business_listener]
        gateway_port = gateway_listener.getsockname()[1]
        registration_port = registration_listener.getsockname()[1]
        business_port = business_listener.getsockname()[1]
        provider = SyntheticProvider()
        gateway = gateway_app
        release_claim = None
        service = GatewayService(registry, vault=vault, provider=provider)
        if queued:
            store = DynamoClaimStore(client=registry.client, table_name="synthetic-claims", registry=registry)
            sqs = SyntheticClaimQueue()
            claim_queue = ClaimCheckQueue(store=store, kms_cipher=synthetic_claim_cipher(),
                                          sqs=sqs, queue_url="synthetic-claims", clock=time.time)
            intake = ExternalClaimIntake(queue=claim_queue, pseudonym=lambda *_: "synthetic.claim.owner",
                                         performance_target_seconds=5, policy_version="synthetic-v1")
            listener_env = {"FOODTECH_GATEWAY_SERVER_CERT": gateway_cert, "FOODTECH_GATEWAY_SERVER_KEY": gateway_key,
                            "FOODTECH_GATEWAY_BUSINESS_CA": ca, "FOODTECH_AI_REGISTRY_TABLE": registry.table_name,
                            "FOODTECH_AUTH_TABLE": registry.auth_table, "FOODTECH_AI_CLAIM_INTAKE_ONLY": "true"}
            with patch.dict(os.environ, listener_env), \
                 patch.object(gateway_serve, "intake_factory", return_value=lambda _: intake), \
                 patch.object(gateway_serve.uvicorn, "run") as run:
                gateway_serve.main()
            gateway = run.call_args.args[0]
            gateway.state.gateway_service = GatewayService(registry)
            ready = threading.Event()

            def release_claim(execution_id):
                row = registry_resource.table.items[(f"CLAIM#{execution_id}", "META")]
                assert FIXTURE_PROMPT.encode("utf-8") not in bytes(row["encrypted_payload"])
                assert bytes(row["encrypted_dek"])
                ready.set()

            worker_task = asyncio.create_task(run_synthetic_claim_worker(
                claim_queue, ExternalClaimWorker(queue=claim_queue, service=service), ready,
            ))
        else:
            gateway.state.mtls_listener = True
            gateway.state.gateway_service = service
        registration_app.state.mtls_listener = True
        registration_app.state.credential_registrar = registrar

        async def synthetic_session(_request, surface):
            if surface != "customer":
                raise ValueError("synthetic harness permits customer only")
            return SimpleNamespace(subject=TENANT, csrf=CSRF, surface="customer",
                                   email="synthetic@example.invalid", epoch=0, refresh_ciphertext=None,
                                   access_expires=None, expires=9999999999)

        config = {"FOODTECH_EXTERNAL_EXECUTION_ENABLED": "true", "FOODTECH_SECURE_COOKIES": "false",
                  "FOODTECH_EXTERNAL_GATEWAY_ENABLED": "false",
                  "FOODTECH_GATEWAY_URL": f"https://127.0.0.1:{gateway_port}",
                  "FOODTECH_GATEWAY_CA": ca,
                  "FOODTECH_REGISTRATION_URL": f"https://127.0.0.1:{registration_port}",
                  "FOODTECH_REGISTRATION_CA": ca,
                  "FOODTECH_BUSINESS_CLIENT_CERT": client_cert,
                  "FOODTECH_BUSINESS_CLIENT_KEY": client_key}
        if queued:
            config.update(FOODTECH_EXTERNAL_GATEWAY_ENABLED="true",
                          FOODTECH_EXTERNAL_GATEWAY_URL=f"https://127.0.0.1:{gateway_port}",
                          FOODTECH_EXTERNAL_GATEWAY_SERVER_CERT=gateway_cert,
                          FOODTECH_EXTERNAL_GATEWAY_CLIENT_CERT=client_cert,
                          FOODTECH_EXTERNAL_GATEWAY_CLIENT_KEY=client_key)
        web_listener = free_listener()
        web_port = web_listener.getsockname()[1]
        web_listener.close()
        web_url = f"http://127.0.0.1:{web_port}"
        with patch.dict(os.environ, config), \
             patch.object(business_auth, "_session", side_effect=synthetic_session), \
             patch.object(business_ai, "_session", side_effect=synthetic_session), \
             patch.object(business_credentials, "_session", side_effect=synthetic_session):
            servers.append(await start_server(gateway, gateway_listener,
                                              cert=gateway_cert, key=gateway_key, ca=ca))
            servers.append(await start_server(registration_app, registration_listener,
                                              cert=registration_cert, key=registration_key, ca=ca))
            servers.append(await start_server(queued_business_proxy if queued else business_app, business_listener))
            with (Path(temp.name) / "vite.log").open("wb") as log:
                vite = subprocess.Popen(
                    ["npm", "run", "dev", "--workspace=@foodtech/customer-web", "--",
                     "--host", "127.0.0.1", "--port", str(web_port), "--strictPort"], cwd=ROOT, stdout=log, stderr=log,
                    env={**os.environ, "FOODTECH_API_PROXY_TARGET":
                         f"http://127.0.0.1:{business_port}"})
                await wait_for_web(web_url)
                # AWS SDK calls are synchronous inside the service handlers. Keep
                # the test client on its own loop so they do not stall its timeout.
                smoke = asyncio.create_task(asyncio.to_thread(
                    lambda: asyncio.run(smoke_test(created, web_url, release_claim))))
                if worker_task is not None:
                    await asyncio.wait((smoke, worker_task), return_when=asyncio.FIRST_COMPLETED)
                    if worker_task.done():
                        smoke.cancel()
                        await worker_task
                result = await smoke
                if queued:
                    for _ in range(20):
                        if sqs.deleted:
                            break
                        await asyncio.sleep(0.05)
                    assert provider.calls == 1 and len(sqs.sent) == 1 and len(sqs.deleted) == 1
                    assert (f"CLAIM#{created['execution_id']}", "META") not in registry_resource.table.items
                    settled_budget = registry.budget(TENANT, "openai")
                    assert settled_budget.calls_remaining == 2
                    assert settled_budget.user_remaining_usd == Decimal("0.9998")
                    original = sqs.sent[0]
                    duplicate = {**original, "ReceiptHandle": str(uuid4()), "Attributes": {"ApproximateReceiveCount": "2"}}
                    sqs.pending.put(duplicate)
                    for _ in range(100):
                        if len(sqs.deleted) == 2:
                            break
                        await asyncio.sleep(0.05)
                    assert len(sqs.deleted) == 2 and provider.calls == 1
                    assert registry.budget(TENANT, "openai") == settled_budget
                    result.update(queue=True, sse=True, encrypted_claim_deleted=True, duplicate_call_prevented=True)
                print(json.dumps({"url": web_url + "/",
                                  "synthetic_key": DUMMY_KEY, "aws_backends": aws,
                                  "smoke": result},
                                 ensure_ascii=False), flush=True)
                if not smoke_only:
                    stop = asyncio.Event()
                    loop = asyncio.get_running_loop()
                    for sig in (signal.SIGINT, signal.SIGTERM):
                        loop.add_signal_handler(sig, stop.set)
                    await stop.wait()
    finally:
        if worker_task is not None:
            worker_task.cancel()
            await asyncio.gather(worker_task, return_exceptions=True)
        if vite and vite.poll() is None:
            vite.terminate()
            await asyncio.to_thread(vite.wait, 10)
        for server, _task in servers:
            server.should_exit = True
        for _server, task in servers:
            await task
        for listener in listeners:
            listener.close()
        for app, names in ((gateway_app, ("mtls_listener", "gateway_service")),
                           (registration_app, ("mtls_listener", "credential_registrar"))):
            for name in names:
                if hasattr(app.state, name):
                    delattr(app.state, name)
        temp.cleanup()
        if resource is not None:
            cleanup_aws(resource, period, created)


def cli() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--smoke-only", action="store_true")
    parser.add_argument("--aws", action="store_true",
                        help="Use existing dev DynamoDB/KMS resources with synthetic auth/provider")
    parser.add_argument("--queued", action="store_true", help="Exercise queued processing and SSE with synthetic backends")
    args = parser.parse_args()
    if args.aws and not args.smoke_only:
        parser.error("--aws requires --smoke-only so all test records can be tracked and removed")
    if args.queued and args.aws:
        parser.error("--queued is supported only with synthetic backends")
    asyncio.run(main(smoke_only=args.smoke_only, aws=args.aws, queued=args.queued))


if __name__ == "__main__":
    cli()
