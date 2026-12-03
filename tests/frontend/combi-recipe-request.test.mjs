import assert from "node:assert/strict";
import { test } from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { CombiRequestPanel } from "../../apps/customer-web/src/CombiRequestPanel.tsx";
import { confirmCombi, loadCombiComparison, previewCombi, requestCombi } from "../../apps/customer-web/src/combiRecipeRequest.ts";

const id = n => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
const current = { mealId: id(1), jobId: id(2), version: 12, equipmentSize: "MEDIUM_FIXED_RACK_10" };
const prior = { mealId: id(3), jobId: id(4), version: 9, equipmentSize: current.equipmentSize };
const parent = id(5), child = id(6), quote = id(7);
const now = Date.parse("2026-12-04T01:00:00Z");
const expected = menu => ({ menu, meal_id: current.mealId, meal_version: current.version,
  prior_meal_id: prior.mealId, prior_meal_version: prior.version });
const bound = menu => ({
  combi_binding: { schema_version: "combi-execution-binding-v1", menu, current_meal_id: current.mealId,
    current_meal_version: current.version, current_job_id: current.jobId, prior_meal_id: prior.mealId,
    prior_meal_version: prior.version, prior_job_id: prior.jobId, auth_epoch: 7 },
  job_id: current.jobId, job_version: current.version, prior_job_id: prior.jobId, prior_job_version: prior.version, execution_available: false,
});
const requestRecord = menu => ({ ...bound(menu), execution_id: parent, state: "BLOCKED", reason: "TIER1_MODEL_NOT_CONFIGURED" });
const quoteRecord = menu => ({ ...bound(menu), execution_id: child, parent_execution_id: parent, quote_id: quote,
  expires_at: "2026-12-04T01:05:00Z", model_id: "llama3.1:8b", notice_version: "local-recipe-downgrade-v1",
  transmission_location: "LOCAL", estimated_cost_usd: "0", quality_warning: true, quality_notice: "합성 품질 안내" });
const statusRecord = { execution_id: child, state: "PENDING", execution_available: false };

for (const menu of ["RICE", "MACKEREL"]) {
  test(`${menu} compares a specific owned batch and records the confirmed child without invoking a model`, async () => {
    const calls = [];
    const responses = [{ meal: { meal_batch_id: prior.mealId, version: prior.version, equipment_size: prior.equipmentSize },
      rice: { job_id: menu === "RICE" ? prior.jobId : id(8) },
      mackerel: { job_id: menu === "MACKEREL" ? prior.jobId : id(9) } },
      requestRecord(menu), quoteRecord(menu), statusRecord];
    const call = async (path, body) => { calls.push({ path, body }); return responses.shift(); };
    const scope = { menu, current, prior: await loadCombiComparison(prior.mealId, menu, call) };
    const draft = await requestCombi(scope, call);
    const notice = await previewCombi(scope, draft, call, now);
    await assert.rejects(() => confirmCombi(scope, notice, false, call, now), /동의/);
    assert.equal(calls.length, 3);
    assert.equal(await confirmCombi(scope, notice, true, call, now), child);
    const root = "/api/customer/ai/combi";
    assert.deepEqual(calls, [
      { path: `/api/customer/combi-meals/${prior.mealId}`, body: undefined },
      { path: `${root}/recipe-requests`, body: expected(menu) },
      { path: `${root}/recipe-requests/${parent}/local-preview`, body: expected(menu) },
      { path: `${root}/recipe-quotes/${quote}/confirm`, body: { ...expected(menu),
        notice_version: "local-recipe-downgrade-v1", quality_warning_acknowledged: true } },
    ]);
  });
}

test("fails closed on changed version or different prior identity, and cannot confirm unknown or expired notices", async () => {
  const scope = { menu: "RICE", current, prior };
  const request = await requestCombi(scope, async () => requestRecord("RICE"));
  const valid = quoteRecord("RICE");
  for (const bad of [
    { ...valid, job_version: current.version + 1 },
    { ...valid, combi_binding: { ...valid.combi_binding, prior_meal_id: id(10) } },
    { ...valid, execution_available: true },
    { ...valid, transmission_location: "EXTERNAL" },
    { ...valid, parent_execution_id: id(10) },
    { ...valid, expires_at: "2026-12-04T01:00:00Z" },
  ]) await assert.rejects(() => previewCombi(scope, request, async () => bad, now));
  const notice = await previewCombi(scope, request, async () => valid, now);
  await assert.rejects(() => confirmCombi(scope, notice, true, async () => assert.fail("expired request"), now + 300_000));
  await assert.rejects(() => confirmCombi(scope, notice, true, async () => ({ ...statusRecord, execution_id: id(10) }), now));
  await assert.rejects(() => requestCombi({ ...scope, prior: current }, async () => assert.fail("same batch")));
  await assert.rejects(() => loadCombiComparison(prior.mealId, "RICE", async () =>
    ({ meal: { meal_batch_id: id(10), version: 1, equipment_size: prior.equipmentSize }, rice: { job_id: prior.jobId } })));
});

test("requires recognized downgrade reason and shows only owned earlier options", async () => {
  const scope = { menu: "RICE", current, prior };
  const request = await requestCombi(scope, async () =>
    ({ ...requestRecord("RICE"), reason: "RECOMMENDATION_EVIDENCE_UNVERIFIED" }));
  await assert.rejects(() => previewCombi(scope, request, async () => assert.fail("unapproved reason"), now));
  const ui = renderToStaticMarkup(createElement(CombiRequestPanel, { menu: "RICE", csrf: "synthetic",
    onExecution() {}, context: { current, priorOptions: [current.mealId, prior.mealId], hasMore: true,
      loadingMore: false, loadMore() {} } }));
  assert.match(ui, /밥 비교 식사배치/);
  assert.match(ui, /콤비 권고 요청/);
  assert.match(ui, /비교 배치 더 보기/);
  assert(!ui.includes(current.mealId));
  assert(ui.includes(prior.mealId));
  assert(!ui.includes("동의하고 요청 저장"));
});

test("after remount an unresolved child remains recoverable and a new request is disabled", () => {
  const ui = renderToStaticMarkup(createElement(CombiRequestPanel, { menu: "MACKEREL", csrf: "synthetic",
    onExecution: async () => "UNAVAILABLE", context: { current, priorOptions: [prior.mealId], hasMore: false,
      loadingMore: false, loadMore() {}, pending: { id: child, expiresAt: "2026-12-04T01:05:00Z", saved: false } } }));
  assert.match(ui, /저장 여부가 확인되지 않은 요청 조회/);
  assert.match(ui, /<button type="button" disabled="">콤비 권고 요청<\/button>/);
  assert(!ui.includes("동의하고 요청 저장"));
});
