import os
import unittest
from unittest.mock import Mock, patch

from foodtech_business_api import auth_store, runtime_tables
from foodtech_business_api import serve_customer_core_api as core


DEMO = {
    "FOODTECH_RUNTIME_DATA_PROFILE": "isolated-demo",
    "FOODTECH_RUNTIME_DEMO_NAME": "public48",
    "FOODTECH_AUTH_TABLE": "foodtech-auth-sessions-demo-public48",
    "FOODTECH_TIER_TABLE": "foodtech-tier-requests-demo-public48",
    runtime_tables.COOKING_SETTING: "foodtech-cooking-jobs-demo-public48",
}


class IsolatedDemoRuntimeTableTests(unittest.TestCase):
    def tearDown(self):
        auth_store._surface_store.cache_clear()

    def test_dev_defaults_are_unchanged(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(runtime_tables.runtime_tables(), runtime_tables.DEV_TABLES)

    def test_no_development_or_cross_demo_table_is_accepted(self):
        for key, value in (
            ("FOODTECH_AUTH_TABLE", runtime_tables.DEV_TABLES.auth),
            ("FOODTECH_TIER_TABLE", "foodtech-tier-requests-demo-other"),
            (runtime_tables.COOKING_SETTING, runtime_tables.DEV_TABLES.cooking),
            ("FOODTECH_RUNTIME_DEMO_NAME", "bad/name"),
            ("FOODTECH_RUNTIME_DATA_PROFILE", "typo"),
            ("FOODTECH_AUTH_TABLE", ""),
        ):
            with self.subTest(key=key, value=value), patch.dict(os.environ, DEMO | {key: value}, clear=True):
                with self.assertRaises(ValueError):
                    runtime_tables.runtime_tables()

    def test_customer_admin_and_cooking_bind_to_isolated_tables(self):
        route = Mock(name="route")
        route.name = "list_jobs"
        req = Mock()
        req.scope = {"route": route}
        req.path_params = {}
        with patch.dict(os.environ, DEMO, clear=True), \
             patch.object(auth_store, "DynamoAuthStore") as store, \
             patch.object(core, "get_cooking_store") as cooking:
            auth_store.get_customer_store()
            store.assert_called_with(DEMO["FOODTECH_AUTH_TABLE"], customer_namespace=True, admin_namespace=False)
            auth_store.get_admin_store()
            store.assert_called_with(DEMO["FOODTECH_AUTH_TABLE"], customer_namespace=False, admin_namespace=True)
            self.assertEqual(core._cooking_source_mode(), "PREBOUND")
            core._cooking_store(req)
            cooking.assert_called_once_with(table_name=DEMO[runtime_tables.COOKING_SETTING])

    def test_shared_private_services_cannot_be_activated_in_demo(self):
        for flag in ("FOODTECH_CUSTOMER_CHAT_ENABLED", "FOODTECH_CUSTOMER_IDENTITY_LINK_ENABLED",
                     "FOODTECH_ACCOUNT_WITHDRAWAL_ENABLED", "FOODTECH_PRIVATE_REGISTRATION_ENABLED",
                     "FOODTECH_ADMIN_MODEL_TRIAL_ENABLED", "FOODTECH_EXTERNAL_GATEWAY_ENABLED",
                     "FOODTECH_EXTERNAL_EXECUTION_ENABLED"):
            with self.subTest(flag=flag), patch.dict(os.environ, DEMO | {flag: "true"}, clear=True):
                with self.assertRaises(ValueError):
                    runtime_tables.check_isolated_services()
