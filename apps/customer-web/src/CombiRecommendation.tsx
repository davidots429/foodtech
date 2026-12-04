import { useEffect, useRef, useState } from "react";
import { CombiRequestPanel } from "./CombiRequestPanel";
import type { CombiLookupOutcome, CombiRequestContext } from "./CombiRequestPanel";
import { CombiProposalDetails } from "./CombiProposalDetails";
import { CombiProposalReview } from "./CombiProposalReview";
import { ApiError, api, postWithoutBody } from "./cookingApi";
import { invokeCombiOnce, readCombiRecord } from "./combiRecipeResult";
import type { CombiMenu, CombiResult, CombiStatus } from "./combiRecipeResult";

export { CombiProposalDetails } from "./CombiProposalDetails";

const stateLabel = { PENDING: "실행 대기", RESERVED: "실행 중", SUCCEEDED: "실행 완료", FAILED: "실행 실패" };

export function CombiRecommendation({ mealId, jobId, menu, csrf, attemptedInvocations, requestContext, onCreated }: { mealId: string; jobId: string; menu: CombiMenu; csrf: string; attemptedInvocations: Set<string>; requestContext?: CombiRequestContext; onCreated?: (id: string) => Promise<void> }) {
  const [executionId, setExecutionId] = useState("");
  const [status, setStatus] = useState<CombiStatus | null>(null);
  const [result, setResult] = useState<CombiResult | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const inFlight = useRef(false);
  const [invoking, setInvoking] = useState(false);
  const [invocationNotice, setInvocationNotice] = useState("");
  const generation = useRef(0);
  useEffect(() => {
    const current = ++generation.current;
    setStatus(null); setResult(null); setExecutionId(""); setError(""); setBusy(false); setInvoking(false); setInvocationNotice(""); inFlight.current = false;
    return () => { if (generation.current === current) ++generation.current; };
  }, [mealId, jobId, menu, csrf]);

  async function lookup(id = executionId): Promise<CombiLookupOutcome> {
    if (inFlight.current) return "UNAVAILABLE";
    const current = generation.current;
    const scope = { executionId: id.trim(), mealId, jobId, menu };
    inFlight.current = true; setBusy(true); setError(""); setStatus(null); setResult(null);
    const observed: { status: CombiStatus | null } = { status: null };
    try {
      const saved = await readCombiRecord(scope, path => api<unknown>(path), () => generation.current === current,
        status => { observed.status = status; });
      if (saved === null || generation.current !== current) return "UNAVAILABLE";
      setStatus(saved.status); setResult(saved.result); return "FOUND";
    } catch (cause) {
      if (generation.current !== current) return "UNAVAILABLE";
      setStatus(observed.status); setResult(null);
      if (observed.status) {
        setError("저장된 실행은 확인했지만 권고 결과를 불러오지 못했습니다. 결과를 다시 조회해 주세요.");
        return "FOUND";
      }
      setError(cause instanceof Error ? cause.message : "콤비 권고 기록을 조회하지 못했습니다.");
      return cause instanceof ApiError && cause.status === 404 ? "NOT_FOUND" : "UNAVAILABLE";
    } finally {
      if (generation.current === current) { inFlight.current = false; setBusy(false); }
    }
  }
  async function invoke() {
    if (!status || inFlight.current) return;
    const current = generation.current;
    const scope = { executionId: executionId.trim(), mealId, jobId, menu };
    inFlight.current = true; setBusy(true); setInvoking(true); setInvocationNotice("");
    try {
      const sent = await invokeCombiOnce(status, scope, csrf, attemptedInvocations, postWithoutBody);
      if (generation.current !== current || sent === "BLOCKED") return;
      inFlight.current = false;
      const refreshed = await lookup(scope.executionId);
      if (generation.current === current && (sent === "UNCERTAIN" || refreshed !== "FOUND")) {
        setInvocationNotice("실행 요청의 결과를 확인하지 못했습니다. 같은 실행 ID의 저장 상태를 다시 조회해 주세요.");
      }
    } finally {
      if (generation.current === current) { setInvoking(false); inFlight.current = false; setBusy(false); }
    }
  }

  return <section><h3>{menu === "RICE" ? "밥" : "고등어"} AI 권고 기록</h3>
    {requestContext && <CombiRequestPanel context={requestContext} menu={menu} csrf={csrf} onExecution={id => {
      // Supersede an older lookup response when the reviewed request is selected.
      ++generation.current; inFlight.current = false;
      setInvoking(false); setInvocationNotice(""); setExecutionId(id); return lookup(id);
    }} />}
    <p>이 식사배치의 권고 실행 ID로 상태와 저장된 내용을 조회합니다. 조회로 모델을 실행하거나 장비에 값을 전송하지 않습니다.</p>
    <div className="lookup-row"><label>권고 실행 ID<input maxLength={36} value={executionId} disabled={busy} onChange={event => {
      setExecutionId(event.target.value); setStatus(null); setResult(null); setError(""); setInvocationNotice("");
    }} /></label>
    <button type="button" disabled={busy || !executionId.trim()} onClick={() => void lookup()}>
      {invoking ? "실행 확인 중…" : busy ? "조회 중…" : "상태·저장 권고 조회"}</button></div>
    {error && <p role="alert">{error}</p>}
    {invocationNotice && <p role="status">{invocationNotice}</p>}
    {status && <div aria-live="polite"><p>실행 상태: {stateLabel[status.state]}</p>
      {status.manual_invocation_enabled && csrf && !attemptedInvocations.has(status.execution_id) &&
        <button type="button" disabled={busy} onClick={() => void invoke()}>로컬 모델로 권고 실행</button>}
      {status.job_changed && <p role="status">이 권고 이후 식사배치가 변경되었습니다. 과거 기록이며 현재 작업에 적용하지 마세요.</p>}
      {result?.proposal && <><CombiProposalDetails proposal={result.proposal} />
        <CombiProposalReview key={`${result.execution_id}-${result.job_version}`} csrf={csrf}
          scope={{ executionId: result.execution_id, mealId, jobId, menu }} version={result.job_version} proposal={result.proposal} onCreated={onCreated} /></>}
      {result?.projection_status === "UNAVAILABLE" && <p>저장된 결과의 형식을 확인할 수 없어 권고를 표시하지 않습니다.</p>}
      {result?.projection_status === "FAILED" && <p>실행이 실패하여 표시할 권고가 없습니다.</p>}
    </div>}
    <p>AI 권고는 안전 확인이나 사용 승인이 아닙니다. 권고를 사용하기 전에 운영자의 검토·승인과 현재 작업의 안전 확인이 필요합니다.</p>
  </section>;
}
