"""Explicit, fail-closed storage contract for the private API launchers."""

from dataclasses import dataclass
import os
import re


@dataclass(frozen=True)
class RuntimeTables:
    auth: str
    tier: str
    cooking: str


DEV_TABLES = RuntimeTables(
    "foodtech-auth-sessions-dev", "foodtech-tier-requests-dev", "foodtech-cooking-jobs-dev",
)
PROFILE = "FOODTECH_RUNTIME_DATA_PROFILE"
DEMO_NAME = "FOODTECH_RUNTIME_DEMO_NAME"
COOKING_SETTING = "FOODTECH_CUSTOMER_CORE_COOKING_TABLE"


def isolated_demo() -> bool:
    return os.getenv(PROFILE, "dev") == "isolated-demo"


def runtime_tables() -> RuntimeTables:
    profile = os.getenv(PROFILE, "dev")
    if profile == "dev":
        return DEV_TABLES
    if profile != "isolated-demo":
        raise ValueError("Unknown Business API data profile")
    name = os.getenv(DEMO_NAME, "")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,23}[a-z0-9]", name):
        raise ValueError("Invalid isolated demonstration name")
    tables = RuntimeTables(
        f"foodtech-auth-sessions-demo-{name}", f"foodtech-tier-requests-demo-{name}",
        f"foodtech-cooking-jobs-demo-{name}",
    )
    if (os.getenv("FOODTECH_AUTH_TABLE") != tables.auth
            or os.getenv("FOODTECH_TIER_TABLE") != tables.tier
            or os.getenv(COOKING_SETTING, "") not in ("", tables.cooking)):
        raise ValueError("Demonstration requires its own explicitly bound tables")
    return tables


def check_isolated_services() -> None:
    # Do not route this narrower profile into existing development jobs,
    # registries, TLS peers or identities outside the three-table boundary.
    if isolated_demo() and any(
        os.getenv(key, "false") != "false" for key in (
            "FOODTECH_CUSTOMER_CHAT_ENABLED", "FOODTECH_CUSTOMER_IDENTITY_LINK_ENABLED",
            "FOODTECH_ACCOUNT_WITHDRAWAL_ENABLED", "FOODTECH_PRIVATE_REGISTRATION_ENABLED",
            "FOODTECH_ADMIN_MODEL_TRIAL_ENABLED", "FOODTECH_EXTERNAL_GATEWAY_ENABLED",
            "FOODTECH_EXTERNAL_EXECUTION_ENABLED",
        )
    ):
        raise ValueError("Unisolated service integration is not supported in demo data profile")
