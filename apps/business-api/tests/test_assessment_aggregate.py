import asyncio
import os
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import httpx
from boto3.dynamodb.types import TypeSerializer

from foodtech_business_api import cooking
from foodtech_business_api.auth_store import Session
from foodtech_business_api.cooking_store import Conflict, DynamoCookingStore, MemoryCookingStore
from foodtech_business_api.main import app


class AggregateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.subject = "customer-1"
        self.store = MemoryCookingStore()
        self.first_id, self.second_id = str(uuid4()), str(uuid4())
        self.now = datetime.now(timezone.utc)

        async def session(_request, surface):
            self.assertEqual(surface, "customer")
            return Session("customer", self.subject, None, "test-csrf", 9999999999, 0)

        async def inline_thread(function, *args, **kwargs):
            return function(*args, **kwargs)

        self.patches = [patch.dict(os.environ, {"FOODTECH_SECURE_COOKIES": "false"}),
                        patch.object(cooking, "_session", side_effect=session),
                        patch.object(cooking, "get_cooking_store", return_value=self.store),
                        patch.object(asyncio, "to_thread", side_effect=inline_thread)]
        for item in self.patches:
            item.start()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        self._job(self.first_id, 4)
        self._job(self.second_id, 3, safety="FAILED")

    async def asyncTearDown(self):
        await self.client.aclose()
        for item in reversed(self.patches):
            item.stop()

    def _job(self, job_id: str, score: int, *, safety="PASSED", completed_at=None):
        pk = cooking._pk(self.subject, job_id)
        sk = "ASSESSMENT#REV#000000000001"
        self.store.items[(pk, "META")] = {
            "job_id": job_id, "version": 3, "safety_version": 1, "status": "COMPLETED",
            "safety_status": safety, "evaluation_blocked": safety != "PASSED",
            "menu": "TONKATSU", "equipment_profile": "synthetic-fryer", "recipe_version": "recipe-v1",
        }
        self.store.items[(pk, "ASSESSMENT#CURRENT")] = {
            "version": 1, "usable": safety == "PASSED", "safety_version": 1,
            "assessment_sk": sk,
        }
        self.store.items[(pk, sk)] = {
            "sk": sk, "status": "COMPLETED", "menu": "TONKATSU",
            "equipment_profile": "synthetic-fryer", "scale_version": "tonkatsu-common-v1",
            "load_band": "PARTIAL", "completed_at": (completed_at or self.now).isoformat(),
            "scores": {name: score for name in cooking.SCORE_ITEMS},
            "score_percent": "80.00" if score == 4 else "60.00",
            "quality_passed": True, "quality_target": score == 4,
        }
        return pk

    def _body(self):
        return {"job_ids": [self.first_id, self.second_id],
                "period_start": (self.now - timedelta(days=1)).isoformat(),
                "period_end": (self.now + timedelta(days=1)).isoformat(),
                "recipe_version": "recipe-v1", "load_band": "PARTIAL"}

    async def test_approved_and_legacy_fryer_profiles_are_separate(self):
        first = cooking._pk(self.subject, self.first_id)
        self.store.items[(first, "META")]["equipment_profile"] = "synthetic-fryer-approved-v2"
        self.store.items[(first, "ASSESSMENT#REV#000000000001")]["equipment_profile"] = "synthetic-fryer-approved-v2"
        response = await self.client.post("/api/customer/assessment-aggregates",
            headers={"X-CSRF-Token": "test-csrf"},
            json={**self._body(), "equipment_profile": "synthetic-fryer-approved-v2"})
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["sample_count"], 1)
        self.assertEqual(response.json()["excluded"][0]["reason"], "DIMENSION_MISMATCH")

    async def test_exclusion_recalculation_and_immutable_history(self):
        body = self._body()
        self.assertEqual((await self.client.post("/api/customer/assessment-aggregates", json=body)).status_code, 403)
        first = await self.client.post("/api/customer/assessment-aggregates", json=body,
                                       headers={"X-CSRF-Token": "test-csrf"})
        self.assertEqual(first.status_code, 201, first.text)
        original = first.json()
        current_path = f"/api/customer/assessment-aggregates/{original['group_id']}/current"
        self.assertEqual((await self.client.get(current_path)).json()["result_id"], original["result_id"])
        first_pk = cooking._pk(self.subject, self.first_id)
        dependency = self.store.items[(first_pk, f"AGGREGATE#DEP#{original['group_id']}")]
        self.assertEqual(dependency["aggregate_pk"],
                         f"SCOPE#USER#{self.subject}#AGGREGATE#{original['group_id']}")
        self.assertEqual(original["sample_count"], 1)
        self.assertEqual(original["excluded_count"], 1)
        self.assertEqual(original["excluded"][0]["reason"], "SAFETY_NOT_PASSED")
        self.assertEqual(original["mean_quality_score_percent"], "80.00")
        self.assertEqual(original["quality_pass_rate_percent"], "100.00")
        self.assertEqual(original["recipe_improvement_status"], "NOT_EVALUATED")
        self.assertEqual(original["representativeness_status"], "NOT_EVALUATED")
        repeated = await self.client.post("/api/customer/assessment-aggregates", json=body,
                                          headers={"X-CSRF-Token": "test-csrf"})
        self.assertEqual(repeated.json()["result_id"], original["result_id"])
        second_pk = cooking._pk(self.subject, self.second_id)
        self.store.items[(second_pk, "META")].update(version=4, safety_status="PASSED", evaluation_blocked=False)
        self.store.items[(second_pk, "ASSESSMENT#CURRENT")]["usable"] = True
        revised = (await self.client.post("/api/customer/assessment-aggregates", json=body,
                                          headers={"X-CSRF-Token": "test-csrf"})).json()
        self.assertEqual(revised["group_id"], original["group_id"])
        self.assertNotEqual(revised["result_id"], original["result_id"])
        self.assertEqual(revised["sample_count"], 2)
        self.assertEqual(revised["mean_quality_score_percent"], "70.00")
        self.assertEqual((await self.client.get(current_path)).json()["result_id"], revised["result_id"])
        path = f"/api/customer/assessment-aggregates/{original['group_id']}/results/{original['result_id']}"
        self.assertEqual((await self.client.get(path)).json()["sample_count"], 1)
        self.subject = "another-customer"
        self.assertEqual((await self.client.get(path)).status_code, 404)
        self.assertEqual((await self.client.get(current_path)).status_code, 404)

    async def test_related_groups_are_scoped_and_paginated(self):
        body = self._body()
        first = (await self.client.post("/api/customer/assessment-aggregates", json=body,
                                        headers={"X-CSRF-Token": "test-csrf"})).json()
        second = (await self.client.post("/api/customer/assessment-aggregates",
                                         json={**body, "load_band": "REFERENCE"},
                                         headers={"X-CSRF-Token": "test-csrf"})).json()
        path = f"/api/customer/assessment-aggregates/jobs/{self.first_id}/groups"
        first_page = (await self.client.get(path, params={"limit": 1})).json()
        self.assertEqual(len(first_page["items"]), 1)
        self.assertTrue(first_page["next_cursor"])
        second_page = (await self.client.get(path, params={"limit": 1,
                                                           "cursor": first_page["next_cursor"]})).json()
        self.assertEqual(len(second_page["items"]), 1)
        self.assertIsNone(second_page["next_cursor"])
        self.assertEqual({item["group_id"] for item in first_page["items"] + second_page["items"]},
                         {first["group_id"], second["group_id"]})
        self.assertEqual({item["result_id"] for item in first_page["items"] + second_page["items"]},
                         {first["result_id"], second["result_id"]})
        self.assertEqual((await self.client.get(path, params={"cursor": "bad"})).status_code, 400)
        self.subject = "another-customer"
        self.assertEqual((await self.client.get(path)).status_code, 404)

    async def test_group_result_history_is_scoped_and_paginated(self):
        body = self._body()
        first = (await self.client.post("/api/customer/assessment-aggregates", json=body,
                                       headers={"X-CSRF-Token": "test-csrf"})).json()
        second_pk = cooking._pk(self.subject, self.second_id)
        self.store.items[(second_pk, "META")].update(version=4, safety_status="PASSED",
                                                      evaluation_blocked=False)
        self.store.items[(second_pk, "ASSESSMENT#CURRENT")]["usable"] = True
        second = (await self.client.post("/api/customer/assessment-aggregates", json=body,
                                        headers={"X-CSRF-Token": "test-csrf"})).json()
        path = f"/api/customer/assessment-aggregates/{first['group_id']}/results"
        first_page = (await self.client.get(path, params={"limit": 1})).json()
        self.assertEqual(len(first_page["items"]), 1)
        self.assertTrue(first_page["next_cursor"])
        self.assertEqual(first_page["current_result_id"], second["result_id"])
        second_page = (await self.client.get(path, params={"limit": 1,
                                                           "cursor": first_page["next_cursor"]})).json()
        self.assertEqual(len(second_page["items"]), 1)
        self.assertIsNone(second_page["next_cursor"])
        self.assertEqual({item["result_id"] for item in first_page["items"] + second_page["items"]},
                         {first["result_id"], second["result_id"]})
        self.assertEqual((await self.client.get(path, params={"cursor": "bad"})).status_code, 400)
        self.subject = "another-customer"
        self.assertEqual((await self.client.get(path)).status_code, 404)

    async def test_empty_denominator_is_not_zero(self):
        first_pk = cooking._pk(self.subject, self.first_id)
        self.store.items[(first_pk, "META")]["safety_status"] = "FAILED"
        result = (await self.client.post("/api/customer/assessment-aggregates", json=self._body(),
                                         headers={"X-CSRF-Token": "test-csrf"})).json()
        self.assertEqual(result["sample_count"], 0)
        self.assertIsNone(result["mean_quality_score_percent"])
        self.assertIsNone(result["quality_pass_rate_percent"])
        self.assertIsNone(result["item_score_means"])

    async def test_jeyuk_group_uses_menu_scale_and_over_recommended_band(self):
        for job_id in (self.first_id, self.second_id):
            pk = cooking._pk(self.subject, job_id)
            self.store.items[(pk, "META")].update(
                menu="JEYUK", equipment_profile="jeyuk-small", jeyuk_feed_safety_aligned=True)
            self.store.items[(pk, "ASSESSMENT#REV#000000000001")].update(
                menu="JEYUK", equipment_profile="jeyuk-small",
                scale_version="jeyuk-common-v1", load_band="OVER_RECOMMENDED")
        body = {**self._body(), "menu": "JEYUK", "load_band": "OVER_RECOMMENDED"}
        created = await self.client.post("/api/customer/assessment-aggregates", json=body,
                                         headers={"X-CSRF-Token": "test-csrf"})
        self.assertEqual(created.status_code, 201, created.text)
        result = created.json()
        self.assertEqual(result["sample_count"], 1)
        self.assertEqual(result["selection"]["scale_version"], "jeyuk-common-v1")
        self.assertEqual(result["formula_version"], "jeyuk-selected-sample-v1")
        group_path = f"/api/customer/assessment-aggregates/{result['group_id']}"
        listed = (await self.client.get(f"/api/customer/assessment-aggregates/jobs/{self.first_id}/groups")).json()
        self.assertEqual(listed["items"][0]["menu"], "JEYUK")
        refreshed = await self.client.post(group_path + f"/results/{result['result_id']}/refresh",
                                            headers={"X-CSRF-Token": "test-csrf"})
        self.assertEqual(refreshed.status_code, 201, refreshed.text)
        self.assertEqual(refreshed.json()["result_id"], result["result_id"])

        first_pk = cooking._pk(self.subject, self.first_id)
        self.store.items[(first_pk, "META")].pop("jeyuk_feed_safety_aligned")
        status = await self.client.get(group_path + f"/results/{result['result_id']}/status")
        self.assertEqual(status.json()["status"], "STALE")
        excluded = await self.client.post("/api/customer/assessment-aggregates", json=body,
                                          headers={"X-CSRF-Token": "test-csrf"})
        self.assertEqual(excluded.json()["sample_count"], 0)
        self.assertIn("JEYUK_FEED_SAFETY_UNVERIFIED", [row["reason"] for row in excluded.json()["excluded"]])
        self.store.items[(first_pk, "META")]["jeyuk_feed_safety_aligned"] = True

        second_pk = cooking._pk(self.subject, self.second_id)
        self.store.items[(second_pk, "META")].update(version=4, safety_status="PASSED",
                                                      evaluation_blocked=False)
        self.store.items[(second_pk, "ASSESSMENT#CURRENT")]["usable"] = True
        recalculated = await self.client.post(group_path + f"/results/{result['result_id']}/refresh",
                                               headers={"X-CSRF-Token": "test-csrf"})
        self.assertEqual(recalculated.status_code, 201, recalculated.text)
        self.assertEqual(recalculated.json()["sample_count"], 2)
        self.assertNotEqual(recalculated.json()["result_id"], result["result_id"])
        self.assertEqual((await self.client.get(group_path + f"/results/{result['result_id']}/status"))
                         .json()["status"], "STALE")

    async def test_jeyuk_aggregate_keeps_equipment_sizes_separate(self):
        first_pk = cooking._pk(self.subject, self.first_id)
        second_pk = cooking._pk(self.subject, self.second_id)
        for pk, size in ((first_pk, "medium"), (second_pk, "large")):
            self.store.items[(pk, "META")].update(menu="JEYUK", equipment_profile=f"jeyuk-{size}", jeyuk_feed_safety_aligned=True)
            self.store.items[(pk, "ASSESSMENT#REV#000000000001")].update(
                menu="JEYUK", equipment_profile=f"jeyuk-{size}", scale_version="jeyuk-common-v1")
        body = {**self._body(), "menu": "JEYUK", "equipment_profile": "jeyuk-medium"}
        response = await self.client.post("/api/customer/assessment-aggregates", json=body,
                                          headers={"X-CSRF-Token": "test-csrf"})
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["sample_count"], 1)
        self.assertEqual(response.json()["selection"]["equipment_profile"], "jeyuk-medium")

    async def test_tonkatsu_over_recommended_band_is_rejected(self):
        response = await self.client.post("/api/customer/assessment-aggregates",
                                          json={**self._body(), "load_band": "OVER_RECOMMENDED"},
                                          headers={"X-CSRF-Token": "test-csrf"})
        self.assertEqual(response.status_code, 422)

    async def test_refresh_backfills_legacy_dependency_and_current_pointer(self):
        original = (await self.client.post("/api/customer/assessment-aggregates", json=self._body(),
                    headers={"X-CSRF-Token": "test-csrf"})).json()
        aggregate_pk = f"SCOPE#USER#{self.subject}#AGGREGATE#{original['group_id']}"
        self.store.items.pop((aggregate_pk, "CURRENT"))
        for job_id in (self.first_id, self.second_id):
            self.store.items.pop((cooking._pk(self.subject, job_id),
                                  f"AGGREGATE#DEP#{original['group_id']}"))
        current_path = f"/api/customer/assessment-aggregates/{original['group_id']}/current"
        self.assertEqual((await self.client.get(current_path)).status_code, 404)
        old_path = (f"/api/customer/assessment-aggregates/{original['group_id']}"
                    f"/results/{original['result_id']}")
        repaired = await self.client.post(old_path + "/refresh", headers={"X-CSRF-Token": "test-csrf"})
        self.assertEqual(repaired.status_code, 201, repaired.text)
        self.assertEqual(repaired.json()["result_id"], original["result_id"])
        self.assertEqual((await self.client.get(current_path)).json()["result_id"], original["result_id"])
        for job_id in (self.first_id, self.second_id):
            self.assertIn((cooking._pk(self.subject, job_id),
                           f"AGGREGATE#DEP#{original['group_id']}"), self.store.items)

    async def test_period_and_duplicate_inputs_are_rejected(self):
        body = self._body()
        duplicate = await self.client.post("/api/customer/assessment-aggregates",
                                           json={**body, "job_ids": [self.first_id, self.first_id]},
                                           headers={"X-CSRF-Token": "test-csrf"})
        self.assertEqual(duplicate.status_code, 422)
        old_period = await self.client.post("/api/customer/assessment-aggregates",
                                            json={**body, "period_end": body["period_start"]},
                                            headers={"X-CSRF-Token": "test-csrf"})
        self.assertEqual(old_period.status_code, 422)

    async def test_outside_period_is_reported_as_excluded(self):
        first_pk = cooking._pk(self.subject, self.first_id)
        self.store.items[(first_pk, "ASSESSMENT#REV#000000000001")]["completed_at"] = \
            (self.now - timedelta(days=30)).isoformat()
        result = (await self.client.post("/api/customer/assessment-aggregates", json=self._body(),
                                         headers={"X-CSRF-Token": "test-csrf"})).json()
        self.assertEqual(result["sample_count"], 0)
        self.assertCountEqual([item["reason"] for item in result["excluded"]],
                              ["OUTSIDE_PERIOD", "SAFETY_NOT_PASSED"])

    async def test_safety_change_during_write_rejects_snapshot(self):
        first_pk = cooking._pk(self.subject, self.first_id)
        original_save = self.store.save_aggregate

        def safety_changes(*args):
            self.store.items[(first_pk, "META")]["safety_status"] = "FAILED"
            return original_save(*args)

        with patch.object(self.store, "save_aggregate", side_effect=safety_changes):
            response = await self.client.post("/api/customer/assessment-aggregates", json=self._body(),
                                              headers={"X-CSRF-Token": "test-csrf"})
        self.assertEqual(response.status_code, 409)
        self.assertFalse(any(key[1].startswith("RESULT#") for key in self.store.items))

    async def test_status_and_explicit_refresh_preserve_old_result(self):
        created = await self.client.post("/api/customer/assessment-aggregates", json=self._body(),
                                         headers={"X-CSRF-Token": "test-csrf"})
        self.assertEqual(created.status_code, 201, created.text)
        original = created.json()
        path = f"/api/customer/assessment-aggregates/{original['group_id']}/results/{original['result_id']}"
        current = await self.client.get(path + "/status")
        self.assertEqual(current.json()["status"], "CURRENT")
        self.assertEqual(current.json()["changed_job_ids"], [])
        self.assertEqual((await self.client.post(path + "/refresh")).status_code, 403)
        unchanged = await self.client.post(path + "/refresh", headers={"X-CSRF-Token": "test-csrf"})
        self.assertEqual(unchanged.status_code, 201, unchanged.text)
        self.assertEqual(unchanged.json()["result_id"], original["result_id"])

        second_pk = cooking._pk(self.subject, self.second_id)
        self.store.items[(second_pk, "META")].update(version=4, safety_status="PASSED", evaluation_blocked=False)
        self.store.items[(second_pk, "ASSESSMENT#CURRENT")]["usable"] = True
        stale = await self.client.get(path + "/status")
        self.assertEqual(stale.json()["status"], "STALE")
        self.assertEqual(stale.json()["changed_job_ids"], [self.second_id])
        refreshed = await self.client.post(path + "/refresh", headers={"X-CSRF-Token": "test-csrf"})
        self.assertEqual(refreshed.status_code, 201, refreshed.text)
        revised = refreshed.json()
        self.assertEqual(revised["group_id"], original["group_id"])
        self.assertNotEqual(revised["result_id"], original["result_id"])
        self.assertEqual(revised["sample_count"], 2)
        self.assertEqual((await self.client.get(path)).json()["sample_count"], 1)
        self.assertEqual((await self.client.get(
            f"/api/customer/assessment-aggregates/{revised['group_id']}/current"
        )).json()["result_id"], revised["result_id"])
        revised_path = f"/api/customer/assessment-aggregates/{revised['group_id']}/results/{revised['result_id']}"
        self.assertEqual((await self.client.get(revised_path + "/status")).json()["status"], "CURRENT")
        self.assertEqual((await self.client.post(revised_path + "/refresh",
                         headers={"X-CSRF-Token": "test-csrf"})).json()["result_id"], revised["result_id"])
        self.subject = "another-customer"
        self.assertEqual((await self.client.get(path + "/status")).status_code, 404)
        self.assertEqual((await self.client.post(path + "/refresh",
                         headers={"X-CSRF-Token": "test-csrf"})).status_code, 404)

    async def test_status_checks_pointer_usability_without_version_change(self):
        original = (await self.client.post("/api/customer/assessment-aggregates", json=self._body(),
                    headers={"X-CSRF-Token": "test-csrf"})).json()
        first_pk = cooking._pk(self.subject, self.first_id)
        self.store.items[(first_pk, "ASSESSMENT#CURRENT")]["usable"] = False
        path = f"/api/customer/assessment-aggregates/{original['group_id']}/results/{original['result_id']}"
        status = await self.client.get(path + "/status")
        self.assertEqual(status.json()["status"], "STALE")
        self.assertEqual(status.json()["changed_job_ids"], [self.first_id])

    async def test_process_restatement_changes_lineage_and_refreshes_immutable_result(self):
        original = (await self.client.post("/api/customer/assessment-aggregates", json=self._body(),
                    headers={"X-CSRF-Token": "test-csrf"})).json()
        first_pk = cooking._pk(self.subject, self.first_id)
        path = f"/api/customer/assessment-aggregates/{original['group_id']}/results/{original['result_id']}"
        self.store.items[(first_pk, "PROCESS#LATEST_RESTATED")] = {
            "pk": first_pk, "sk": "PROCESS#LATEST_RESTATED", "version": 1,
            "result_sk": "RESTATEMENT#RESULT#synthetic"}
        stale = await self.client.get(path + "/status")
        self.assertEqual(stale.json()["status"], "STALE")
        self.assertEqual(stale.json()["changed_job_ids"], [self.first_id])
        refreshed = await self.client.post(path + "/refresh", headers={"X-CSRF-Token": "test-csrf"})
        self.assertEqual(refreshed.status_code, 201, refreshed.text)
        updated = refreshed.json()
        self.assertNotEqual(updated["result_id"], original["result_id"])
        self.assertEqual(updated["mean_quality_score_percent"], original["mean_quality_score_percent"])
        first_reference = next(ref for ref in updated["references"] if ref["job_id"] == self.first_id)
        self.assertEqual(first_reference["process_restatement_version"], 1)
        self.assertEqual((await self.client.get(path)).json()["result_id"], original["result_id"])

    async def test_process_restatement_race_rejects_aggregate_write(self):
        first_pk = cooking._pk(self.subject, self.first_id)
        original_save = self.store.save_aggregate

        def process_changes(*args):
            self.store.items[(first_pk, "PROCESS#LATEST_RESTATED")] = {
                "version": 1, "result_sk": "RESTATEMENT#RESULT#synthetic"}
            return original_save(*args)

        with patch.object(self.store, "save_aggregate", side_effect=process_changes):
            response = await self.client.post("/api/customer/assessment-aggregates",
                                              json=self._body(), headers={"X-CSRF-Token": "test-csrf"})
        self.assertEqual(response.status_code, 409)


class AggregateTransactionContractTests(unittest.TestCase):
    def test_dynamo_result_history_query_uses_group_partition_and_cursor(self):
        store = object.__new__(DynamoCookingStore)
        store.table = MagicMock()
        group_pk = "SCOPE#USER#owner#AGGREGATE#" + "a" * 64
        result_id = "b" * 64
        result = {"pk": group_pk, "sk": f"RESULT#{result_id}", "result_id": result_id,
                  "created_at": "2026-11-15T00:00:00Z", "sample_count": 2,
                  "excluded_count": 0, "mean_quality_score_percent": "80.00"}
        store.table.query.return_value = {
            "Items": [result, {**result, "sk": "RESULT#" + "c" * 64, "result_id": "c" * 64}],
        }
        page = store.list_aggregate_results(group_pk, 1, result_id)
        self.assertEqual(page["items"][0]["result_id"], result_id)
        self.assertEqual(page["next_cursor"], result_id)
        args = store.table.query.call_args.kwargs
        self.assertEqual(args["ExclusiveStartKey"], {"pk": group_pk, "sk": f"RESULT#{result_id}"})
        self.assertEqual(args["Limit"], 2)
        self.assertTrue(args["ConsistentRead"])
        store.table.query.return_value = {"Items": [result],
                                          "LastEvaluatedKey": {"pk": group_pk,
                                                               "sk": f"RESULT#{result_id}"}}
        self.assertEqual(store.list_aggregate_results(group_pk, 1, None)["next_cursor"], result_id)
        store.table.query.return_value = {"Items": [result]}
        self.assertIsNone(store.list_aggregate_results(group_pk, 1, None)["next_cursor"])

    def test_dynamo_related_group_query_uses_job_partition_and_cursor(self):
        store = object.__new__(DynamoCookingStore)
        store.table = MagicMock()
        job_pk = "SCOPE#USER#owner#JOB#job"
        group_id = "a" * 64
        dependency = {"pk": job_pk, "sk": f"AGGREGATE#DEP#{group_id}",
                      "aggregate_pk": f"SCOPE#USER#owner#AGGREGATE#{group_id}",
                      "selection": {"job_ids": ["job"]}}
        store.table.query.return_value = {
            "Items": [dependency],
            "LastEvaluatedKey": {"pk": job_pk, "sk": f"AGGREGATE#DEP#{group_id}"},
        }
        page = store.list_aggregate_dependencies(job_pk, 1, group_id)
        self.assertEqual(page["items"], [dependency])
        self.assertEqual(page["next_cursor"], group_id)
        args = store.table.query.call_args.kwargs
        self.assertEqual(args["ExclusiveStartKey"],
                         {"pk": job_pk, "sk": f"AGGREGATE#DEP#{group_id}"})
        self.assertEqual(args["Limit"], 1)
        self.assertTrue(args["ConsistentRead"])

    def test_dynamo_write_checks_all_selected_job_snapshots(self):
        store = object.__new__(DynamoCookingStore)
        store.table = SimpleNamespace(name="test-cooking")
        store.auth_table_name = "auth-table"
        store.client = MagicMock()
        store.serializer = TypeSerializer()
        meta = {"version": 3, "safety_version": 1, "status": "COMPLETED",
                "safety_status": "PASSED", "evaluation_blocked": False}
        pointer = {"version": 1, "usable": True, "safety_version": 1}
        store.save_aggregate("SCOPE#USER#owner#AGGREGATE#group", [("SCOPE#USER#owner#JOB#job-1", meta, pointer, None), ("SCOPE#USER#owner#JOB#job-2", meta, None, None)],
                             {"group_id": "g" * 64, "selection": {},
                              "result_id": "a" * 64, "sample_count": 1, "created_at": "2026-11-14T00:00:00Z"}, 7)
        operations = store.client.transact_write_items.call_args.kwargs["TransactItems"]
        self.assertEqual(operations[0]["ConditionCheck"]["ExpressionAttributeValues"][":expected"], {"N": "7"})
        self.assertEqual(len(operations), 11)
        self.assertEqual(sum("ConditionCheck" in operation for operation in operations), 7)
        self.assertEqual(sum("Put" in operation for operation in operations), 4)
        self.assertIn("attribute_not_exists(pk)", operations[6]["ConditionCheck"]["ConditionExpression"])
        self.assertEqual(operations[4]["Put"]["Item"]["sk"]["S"], "AGGREGATE#DEP#" + "g" * 64)

    def test_dynamo_write_checks_process_result_pointer_version_and_key(self):
        store = object.__new__(DynamoCookingStore)
        store.table = SimpleNamespace(name="test-cooking")
        store.auth_table_name = "auth-table"
        store.client = MagicMock()
        store.serializer = TypeSerializer()
        meta = {"version": 3, "safety_version": 1, "status": "COMPLETED",
                "safety_status": "PASSED", "evaluation_blocked": False}
        process = {"version": 2, "result_sk": "RESTATEMENT#RESULT#synthetic"}
        store.save_aggregate("SCOPE#USER#owner#AGGREGATE#group", [("SCOPE#USER#owner#JOB#job-1", meta, None, process)],
                             {"group_id": "g" * 64, "selection": {},
                              "result_id": "a" * 64, "sample_count": 0, "created_at": "2026-11-14T00:00:00Z"})
        check = store.client.transact_write_items.call_args.kwargs["TransactItems"][3]["ConditionCheck"]
        self.assertEqual(check["ConditionExpression"], "#v = :v AND result_sk = :result")
        self.assertEqual(check["ExpressionAttributeValues"][":v"]["N"], "2")
        self.assertEqual(check["ExpressionAttributeValues"][":result"]["S"], process["result_sk"])

    def test_existing_result_does_not_hide_stale_input(self):
        class Canceled(Exception):
            def __init__(self, codes):
                self.response = {"CancellationReasons": [{"Code": code} for code in codes]}

        store = object.__new__(DynamoCookingStore)
        store.table = SimpleNamespace(name="test-cooking")
        store.auth_table_name = "auth-table"
        store.client = MagicMock()
        store.client.exceptions.TransactionCanceledException = Canceled
        store.serializer = TypeSerializer()
        meta = {"version": 3, "safety_version": 1, "status": "COMPLETED",
                "safety_status": "PASSED", "evaluation_blocked": False}
        pointer = {"version": 1, "usable": True, "safety_version": 1}
        record = {"group_id": "g" * 64, "selection": {}, "result_id": "a" * 64,
                  "created_at": "2026-11-14T00:00:00Z"}
        snapshots = [("SCOPE#USER#owner#JOB#job-1", meta, pointer, None)]
        with patch.object(store, "aggregate", return_value=record):
            initial_cancellation = Canceled(
                ["None", "None", "None", "None", "None", "None", "ConditionalCheckFailed"])
            store.client.transact_write_items.side_effect = [initial_cancellation, None]
            self.assertEqual(store.save_aggregate("SCOPE#USER#owner#AGGREGATE#group", snapshots, record), record)
            self.assertEqual(store.client.transact_write_items.call_count, 2)
            repair = store.client.transact_write_items.call_args.kwargs["TransactItems"]
            self.assertEqual(len(repair), 7)
            self.assertEqual(repair[-2]["ConditionCheck"]["Key"]["sk"]["S"], "RESULT#" + "a" * 64)
            self.assertIn("if_not_exists", repair[-1]["Update"]["UpdateExpression"])
            store.client.transact_write_items.side_effect = Canceled(
                ["ConditionalCheckFailed", "None", "None", "None", "None", "None", "ConditionalCheckFailed"])
            with self.assertRaises(Conflict):
                store.save_aggregate("SCOPE#USER#owner#AGGREGATE#group", snapshots, record)
            store.client.transact_write_items.side_effect = [initial_cancellation,
                Canceled(["ConditionalCheckFailed", "None", "None", "None", "None", "None", "None"])]
            with self.assertRaises(Conflict):
                store.save_aggregate("SCOPE#USER#owner#AGGREGATE#group", snapshots, record)
