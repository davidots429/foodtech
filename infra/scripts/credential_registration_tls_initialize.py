"""Inspect or initialize reviewed development registration TLS Secrets."""

import paired_tls_initialize as paired
from credential_registration_tls_material import generate, verify_bundles

STACK = "FoodtechCredentialRegistrationTls-dev"
STORES = (
    ("registration", "Registration", "foodtech/credential-registration-dev/tls"),
    ("customer-core", "CustomerCore", "foodtech/customer-core-registration-dev/tls"),
)


def _generate_pair():
    material = generate()
    return material.server, material.core


PAIR = paired.Pair(STACK, STORES, "foodtech-credential-registration-trial-", _generate_pair, verify_bundles)


def main(argv=None):
    return paired.run_cli(PAIR, argv, description=__doc__)


if __name__ == "__main__":
    raise SystemExit(main())
