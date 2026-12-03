import { useEffect, useRef, useState } from "react";
import { ApiError, api } from "./cookingApi";
import { confirmCombi, loadCombiComparison, previewCombi, requestCombi } from "./combiRecipeRequest";
import type { CombiLocalNotice, CombiRequestMeal, CombiRequestResult, CombiRequestScope } from "./combiRecipeRequest";
import type { CombiMenu } from "./combiRecipeResult";

export type CombiPendingConfirmation = { id: string; saved: boolean; expiresAt: string };
export type CombiLookupOutcome = "FOUND" | "NOT_FOUND" | "UNAVAILABLE";

export type CombiRequestContext = { current: CombiRequestMeal; priorOptions: string[];
  hasMore: boolean; loadingMore: boolean; loadMore: () => void;
  pending?: CombiPendingConfirmation;
  trackConfirmation?: (id: string, expiresAt: string, state: "CHECK" | "SAVED" | "DECLINED") => void };

export function CombiRequestPanel({ context, menu, csrf, onExecution }: {
  context: CombiRequestContext; menu: CombiMenu; csrf: string; onExecution: (id: string) => Promise<CombiLookupOutcome>;
}) {
  const pending = context.pending;
  const awaitingConfirmation = !!pending && !pending.saved;
  const options = context.priorOptions.filter(id => id !== context.current.mealId);
  const [priorId, setPriorId] = useState("");
  const [scope, setScope] = useState<CombiRequestScope | null>(null);
  const [request, setRequest] = useState<CombiRequestResult | null>(null);
  const [notice, setNotice] = useState<CombiLocalNotice | null>(null);
  const [ack, setAck] = useState(false);
  const [saved, setSaved] = useState("");
  const [uncertain, setUncertain] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const active = useRef<AbortController | null>(null);

  function reset() {
    setScope(null); setRequest(null); setNotice(null); setAck(false);
    setSaved(""); setUncertain(false); setError("");
  }
  useEffect(() => {
    setPriorId(""); reset(); setBusy(false);
    return () => { active.current?.abort(); active.current = null; };
  }, [context.current.mealId, context.current.version, context.current.jobId, context.current.equipmentSize, menu, csrf]);

  async function action(fn: (controller: AbortController) => Promise<void>, fallback: string) {
    if (active.current) return;
    const controller = new AbortController();
    active.current = controller; setBusy(true); setError("");
    try { await fn(controller); }
    catch (cause) {
      if (!controller.signal.aborted) setError(cause instanceof Error ? cause.message : fallback);
    } finally {
      if (active.current === controller) { active.current = null; setBusy(false); }
    }
  }

  const call = (c: AbortController) => (path: string, body?: unknown) => {
    if (c.signal.aborted) throw new Error("식사배치가 변경되었습니다.");
    return api<unknown>(path, csrf, body, c.signal);
  };

  return <div className="binding-box">
    <h4>이 식사배치의 권고 요청</h4>
    <p>같은 규모의 식사배치를 하나 골라 이전 배치 후보로 제출합니다. 이 선택만으로 직전 배치 검증이나 조리 근거 확인이 끝난 것은 아닙니다.</p>
    <label>{menu === "RICE" ? "밥" : "고등어"} 비교 식사배치<select value={priorId} disabled={busy} onChange={event => {
      setPriorId(event.target.value); reset();
    }}><option value="">비교 식사배치 선택</option>
      {options.map(id => <option key={id} value={id}>{id}</option>)}</select></label>
    {context.hasMore && <button type="button" disabled={busy || context.loadingMore} onClick={context.loadMore}>비교 배치 더 보기</button>}
    {!options.length && <p>목록에 비교할 다른 식사배치가 없습니다.</p>}
    <button type="button" disabled={busy || awaitingConfirmation || !options.includes(priorId) || !!request} onClick={() =>
      void action(async controller => {
        const prior = await loadCombiComparison(priorId, menu, call(controller));
        if (controller.signal.aborted) return;
        if (prior.equipmentSize !== context.current.equipmentSize) throw new Error("현재 배치와 같은 장비 규모의 이전 배치를 선택해 주세요.");
        const next = { menu, current: context.current, prior };
        const opened = await requestCombi(next, call(controller));
        if (!controller.signal.aborted) { setScope(next); setRequest(opened); }
      }, "권고를 요청하지 못했습니다.")}>콤비 권고 요청</button>
    {request && <p role="status">현재 조건에서는 Tier 1 모델을 실행하지 않습니다.</p>}
    {request?.canPreview && scope && !saved && !uncertain && !awaitingConfirmation && <button type="button" disabled={busy} onClick={() =>
      void action(async controller => {
        setNotice(null); setAck(false);
        const shown = await previewCombi(scope, request, call(controller));
        if (!controller.signal.aborted) setNotice(shown);
      }, "로컬 모델 고지를 확인하지 못했습니다.")}>{notice ? "로컬 모델 고지 갱신" : "로컬 모델 고지 확인"}</button>}
    {notice && !saved && !uncertain && !awaitingConfirmation && <div>
      <p>모델 {notice.modelId} · 내부 로컬 처리 · 00원 / 00달러 · 실제 과금 없음, 비영리 시연</p>
      <p>{notice.warning}</p>
      <p>고지 유효 시각 {new Date(notice.expiresAt).toLocaleTimeString("ko-KR")}</p>
      <label><input type="checkbox" checked={ack} disabled={busy} onChange={event => setAck(event.target.checked)} />
        품질 경고를 확인했고 이 조건으로 권고 요청을 저장하는 데 동의합니다.</label>
      <button type="button" disabled={busy || !ack || !scope} onClick={() =>
        void action(async controller => {
          if (!scope || Date.parse(notice.expiresAt) <= Date.now()) throw new Error("고지가 만료되었습니다. 고지를 갱신해 주세요.");
          context.trackConfirmation?.(notice.executionId, notice.expiresAt, "CHECK");
          try {
            const execution = await confirmCombi(scope, notice, ack, call(controller));
            if (!controller.signal.aborted) {
              context.trackConfirmation?.(execution, notice.expiresAt, "SAVED");
              setSaved(execution); void onExecution(execution);
            }
          } catch (cause) {
            if (!controller.signal.aborted) {
              if (cause instanceof ApiError && [403, 404, 409, 422].includes(cause.status)) {
                context.trackConfirmation?.(notice.executionId, notice.expiresAt, "DECLINED");
                setNotice(null); setAck(false);
              } else setUncertain(true);
            }
            throw cause;
          }
        }, "권고 요청의 저장 결과를 확인하지 못했습니다.")}>동의하고 요청 저장</button>
    </div>}
    {saved && <p role="status">권고 요청을 저장했습니다. 아직 모델을 실행하지 않았습니다.</p>}
    {uncertain && <p>저장 성공 여부를 확인하지 못했습니다. 다시 요청하기 전에 상태를 조회해 주세요.</p>}
    {pending && <button type="button" disabled={busy}
      onClick={() => void action(async controller => {
        const releaseEligible = Date.parse(pending.expiresAt) <= Date.now();
        const outcome = await onExecution(pending.id);
        if (controller.signal.aborted) return;
        if (outcome === "FOUND") {
          context.trackConfirmation?.(pending.id, pending.expiresAt, "SAVED");
          setSaved(pending.id); setNotice(null); setAck(false); setUncertain(false);
        } else if (outcome === "NOT_FOUND" && !pending.saved) {
          if (!releaseEligible) {
            setError("아직 저장 기록이 없습니다. 기존 고지가 만료된 뒤 다시 상태를 확인해 주세요.");
          } else {
            context.trackConfirmation?.(pending.id, pending.expiresAt, "DECLINED");
            reset();
            setError("고지 만료 후에도 저장된 기록이 없습니다. 필요한 경우 새 권고를 요청해 주세요.");
          }
        }
      }, "요청 상태를 확인하지 못했습니다.")}>{pending.saved ? "저장한 요청 상태 다시 확인" : "저장 여부가 확인되지 않은 요청 조회"}</button>}
    {request && <button type="button" disabled={busy} onClick={() => { setPriorId(""); reset(); }}>비교 배치 다시 선택</button>}
    {busy && <p role="status">권고 요청을 확인하는 중…</p>}
    {error && <p role="alert">{error}</p>}
  </div>;
}
