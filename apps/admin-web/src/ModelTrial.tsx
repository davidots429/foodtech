import { useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";

type Receipt = { model_id: string; revision: number; state: "TRIAL" };

export function ModelTrial({ csrf, onSessionEnded }: { csrf: string; onSessionEnded: () => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [receipt, setReceipt] = useState<Receipt | null>(null);
  const request = useRef<AbortController | null>(null);
  const submission = useRef<{ key: string; payload: string } | null>(null);
  useEffect(() => () => request.current?.abort(), []);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (request.current) return;
    const form = event.currentTarget;
    const fields = new FormData(form);
    const controller = new AbortController();
    request.current = controller;
    setBusy(true); setError(""); setReceipt(null);
    try {
      const payload = JSON.stringify({
        provider: fields.get("provider"), provider_model_id: fields.get("provider_model_id"),
        artifact_sha256: fields.get("artifact_sha256"), requested_tier: fields.get("requested_tier"),
      });
      if (submission.current?.payload !== payload) submission.current = { key: crypto.randomUUID(), payload };
      const response = await fetch("/api/admin/model-reviews/trial", {
        method: "POST", credentials: "same-origin", signal: controller.signal,
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf, "Idempotency-Key": submission.current.key },
        body: payload,
      });
      if (controller.signal.aborted) return;
      if (response.status === 401 || response.status === 403) { onSessionEnded(); return; }
      if (response.status === 409) {
        const result: { detail?: { model_id?: string } } = await response.json();
        if (controller.signal.aborted) return;
        const modelId = result.detail?.model_id;
        setError(modelId ? `이미 사용한 등록 요청입니다. 후보 식별자 ${modelId}` : "모델 시험 등록이 충돌했습니다.");
        return;
      }
      if (!response.ok) {
        setError(response.status === 422 ? "공급자 모델 ID와 SHA-256 해시를 확인해 주세요."
          : "시험 등록 결과를 확인하지 못했습니다.");
        return;
      }
      const result: Receipt = await response.json();
      if (controller.signal.aborted) return;
      submission.current = null;
      form.reset();
      setReceipt(result);
    } catch {
      if (!controller.signal.aborted) setError("시험 등록 결과를 확인하지 못했습니다.");
    } finally {
      request.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  return <section>
    <h2>커스텀 모델 시험 등록</h2>
    <p>입력한 모델은 검토 대기 상태로 등록되며 실행에는 사용할 수 없습니다.</p>
    <form onSubmit={submit}>
      <label htmlFor="trial-provider">공급자</label>
      <select id="trial-provider" name="provider" defaultValue="ollama" disabled={busy}>
        <option value="ollama">Ollama</option><option value="openai">OpenAI</option>
        <option value="google">Google</option><option value="anthropic">Anthropic</option>
      </select>
      <label htmlFor="trial-provider-model">공급자 모델 ID</label>
      <input id="trial-provider-model" name="provider_model_id" maxLength={128} spellCheck={false}
        autoComplete="off" required disabled={busy} />
      <label htmlFor="trial-artifact">모델 아티팩트 SHA-256</label>
      <input id="trial-artifact" name="artifact_sha256" maxLength={64} pattern="[a-f0-9]{64}"
        spellCheck={false} autoComplete="off" required disabled={busy} />
      <label htmlFor="trial-tier">검토를 요청할 Tier</label>
      <select id="trial-tier" name="requested_tier" defaultValue="TIER_3" disabled={busy}>
        <option value="TIER_1">Tier 1</option><option value="TIER_2">Tier 2</option><option value="TIER_3">Tier 3</option>
      </select>
      <button disabled={busy}>{busy ? "등록 중" : "시험 등록"}</button>
    </form>
    {error && <p role="alert" className="error">{error}</p>}
    {receipt && <p role="status">검토 대기 · {receipt.model_id} · 버전 {receipt.revision}</p>}
  </section>;
}
