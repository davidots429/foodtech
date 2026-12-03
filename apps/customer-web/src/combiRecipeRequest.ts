import type { CombiMenu } from "./combiRecipeResult";

const ROOT = "/api/customer/ai/combi";
const MEALS = "/api/customer/combi-meals";
const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const record = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);
const id = (value: unknown): value is string => typeof value === "string" && uuid.test(value);
const validVersion = (value: unknown): value is number =>
  typeof value === "number" && Number.isSafeInteger(value) && value >= 1;
const invalid = (): never => { throw new Error("현재 식사배치와 일치하는 콤비 권고 요청 응답을 확인하지 못했습니다."); };

export type CombiRequestMeal = { mealId: string; version: number; jobId: string; equipmentSize: string };
export type CombiRequestScope = { menu: CombiMenu; current: CombiRequestMeal; prior: CombiRequestMeal };
export type CombiRequestResult = { executionId: string; canPreview: boolean };
export type CombiLocalNotice = { quoteId: string; executionId: string; noticeVersion: string;
  modelId: string; warning: string; expiresAt: string };
type Call = (path: string, body?: unknown) => Promise<unknown>;

const previewReasons = new Set(["TIER1_MODEL_NOT_CONFIGURED", "MODEL_NOT_ACTIVE", "MODEL_CONFIGURATION_INVALID",
  "EXTERNAL_TRANSFER_CONSENT_REQUIRED", "EXTERNAL_TRANSFER_BLOCKED", "CREDENTIAL_NOT_USABLE", "LIMIT_ACTION_REQUIRED"]);

function body(scope: CombiRequestScope) {
  const { current, prior, menu } = scope;
  if (![current.mealId, prior.mealId, current.jobId, prior.jobId].every(id) || current.mealId === prior.mealId
      || current.jobId === prior.jobId || !validVersion(current.version) || !validVersion(prior.version)
      || current.equipmentSize !== prior.equipmentSize || !["RICE", "MACKEREL"].includes(menu)) return invalid();
  return { menu, meal_id: current.mealId, meal_version: current.version,
    prior_meal_id: prior.mealId, prior_meal_version: prior.version };
}

function matching(raw: unknown, scope: CombiRequestScope): Record<string, unknown> {
  if (!record(raw) || raw.execution_available !== false || !record(raw.combi_binding)) return invalid();
  const { current, prior, menu } = scope;
  const ref = raw.combi_binding;
  if (ref.schema_version !== "combi-execution-binding-v1" || ref.menu !== menu
      || ref.current_meal_id !== current.mealId || ref.current_meal_version !== current.version || ref.current_job_id !== current.jobId
      || ref.prior_meal_id !== prior.mealId || ref.prior_meal_version !== prior.version || ref.prior_job_id !== prior.jobId
      || raw.job_id !== current.jobId || raw.job_version !== current.version
      || raw.prior_job_id !== prior.jobId || raw.prior_job_version !== prior.version) return invalid();
  return raw;
}

export async function loadCombiComparison(priorId: string, menu: CombiMenu, call: Call): Promise<CombiRequestMeal> {
  if (!id(priorId)) return invalid();
  const raw = await call(`${MEALS}/${encodeURIComponent(priorId)}`);
  if (!record(raw) || !record(raw.meal)) return invalid();
  const job = raw[menu === "RICE" ? "rice" : "mackerel"];
  if (raw.meal.meal_batch_id !== priorId || !validVersion(raw.meal.version)
      || typeof raw.meal.equipment_size !== "string" || !record(job) || !id(job.job_id)) return invalid();
  return { mealId: priorId, version: raw.meal.version, jobId: job.job_id, equipmentSize: raw.meal.equipment_size };
}

export async function requestCombi(scope: CombiRequestScope, call: Call): Promise<CombiRequestResult> {
  const raw = matching(await call(`${ROOT}/recipe-requests`, body(scope)), scope);
  if (!id(raw.execution_id) || raw.state !== "BLOCKED" || typeof raw.reason !== "string") return invalid();
  return { executionId: raw.execution_id, canPreview: previewReasons.has(raw.reason) };
}

export async function previewCombi(scope: CombiRequestScope, request: CombiRequestResult, call: Call,
                                   now = Date.now()): Promise<CombiLocalNotice> {
  if (!request.canPreview || !id(request.executionId)) return invalid();
  const raw = matching(await call(`${ROOT}/recipe-requests/${request.executionId}/local-preview`, body(scope)), scope);
  if (raw.parent_execution_id !== request.executionId || !id(raw.execution_id) || raw.execution_id === request.executionId
      || !id(raw.quote_id) || raw.transmission_location !== "LOCAL" || raw.estimated_cost_usd !== "0"
      || raw.quality_warning !== true || typeof raw.quality_notice !== "string" || !raw.quality_notice.trim()
      || typeof raw.model_id !== "string" || !raw.model_id.trim() || raw.notice_version !== "local-recipe-downgrade-v1"
      || typeof raw.expires_at !== "string" || !(Date.parse(raw.expires_at) > now)) return invalid();
  return { quoteId: raw.quote_id, executionId: raw.execution_id, noticeVersion: raw.notice_version,
    modelId: raw.model_id, warning: raw.quality_notice, expiresAt: raw.expires_at };
}

export async function confirmCombi(scope: CombiRequestScope, notice: CombiLocalNotice, acknowledged: boolean,
                                   call: Call, now = Date.now()): Promise<string> {
  if (acknowledged !== true || !id(notice.quoteId) || !id(notice.executionId)
      || notice.noticeVersion !== "local-recipe-downgrade-v1" || !(Date.parse(notice.expiresAt) > now)) {
    throw new Error("유효한 로컬 모델 고지와 품질 경고 동의를 확인해 주세요.");
  }
  const raw = await call(`${ROOT}/recipe-quotes/${notice.quoteId}/confirm`,
    { ...body(scope), notice_version: notice.noticeVersion, quality_warning_acknowledged: true });
  if (!record(raw) || raw.execution_id !== notice.executionId || raw.state !== "PENDING" || raw.execution_available !== false) return invalid();
  return notice.executionId;
}
