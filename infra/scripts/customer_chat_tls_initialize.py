"""Inspect or initialize the four reviewed, development-only customer chat TLS Secrets."""

import paired_tls_initialize as paired
from customer_chat_tls_material import generate, verify_bundles

STACK = "FoodtechCustomerChatTls-dev"
STORES = (
    ("customer-core", "Core", "foodtech/customer-core-chat-dev/tls"),
    ("gateway", "Gateway", "foodtech/customer-chat-gateway-dev/tls"),
    ("gateway-inference", "GatewayInference", "foodtech/customer-chat-gateway-inference-dev/tls"),
    ("inference", "Inference", "foodtech/customer-chat-inference-dev/tls"),
)


def _generate_bundles():
    material = generate()
    return material.core, material.gateway, material.gateway_inference, material.inference


PAIR = paired.Pair(STACK, STORES, "foodtech-chat-tls-trial-", _generate_bundles, verify_bundles)


def main(argv=None):
    return paired.run_cli(PAIR, argv, description=__doc__)


if __name__ == "__main__":
    raise SystemExit(main())
