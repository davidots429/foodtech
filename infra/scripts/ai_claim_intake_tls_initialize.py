"""Inspect or initialize reviewed development AI claim TLS Secrets."""

import paired_tls_initialize as paired
from ai_claim_intake_tls_material import generate, verify_bundles

STACK = "FoodtechAiClaimIntakeTls-dev"
STORES = (
    ("intake", "Intake", "foodtech/ai-claim-intake-dev/tls"),
    ("business-api", "Business", "foodtech/ai-claim-business-api-dev/tls"),
)


def _generate_pair():
    material = generate()
    return material.intake, material.business_api


PAIR = paired.Pair(STACK, STORES, "foodtech-claim-intake-trial-", _generate_pair, verify_bundles)


def main(argv=None):
    return paired.run_cli(PAIR, argv, description=__doc__)


if __name__ == "__main__":
    raise SystemExit(main())
