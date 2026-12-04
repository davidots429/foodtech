import { useCallback, useEffect, useRef, useState } from "react";

type Application = { subject: string; application_id: string; business_name: string;
  business_number_last4: string; submitted_at: string };
const notice = "실제 과금이 발생하지 않으며 사업자 진위 조회를 수행하지 않는 비영리 시연 기능입니다.";

export function TierReview({ csrf, onSessionEnded }: { csrf: string; onSessionEnded: () => void }) {
  const [items, setItems] = useState<Application[]>([]);
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);

  const requests = useRef<AbortController | null>(null);

  const refresh = useCallback(async (signal: AbortSignal) => {
    try {
      const response = await fetch("/api/admin/tier-requests/pending", { credentials: "same-origin", signal });
      if (signal.aborted) return;
      if (response.status === 401 || response.status === 403) { onSessionEnded(); return; }
      if (!response.ok) throw new Error();
      const result: { applications: Application[] } = await response.json();
      if (!signal.aborted) setItems(result.applications);
    } catch {
      if (!signal.aborted) setMessage("검토 대기 목록을 읽지 못했습니다.");
    }
  }, [onSessionEnded]);

  useEffect(() => {
    const controller = new AbortController();
    requests.current = controller;
    void refresh(controller.signal);
    return () => { controller.abort(); requests.current = null; };
  }, [refresh]);

  async function decide(item: Application, decision: "APPROVED_FOR_DEMO" | "REJECTED") {
    const signal = requests.current?.signal;
    if (busy || !signal || signal.aborted) return;
    setBusy(true); setMessage("");
    try {
      const response = await fetch(`/api/admin/tier-requests/${encodeURIComponent(item.subject)}/${encodeURIComponent(item.application_id)}/decision`, {
        method: "POST", credentials: "same-origin", signal,
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
        body: JSON.stringify({ decision }),
      });
      if (signal.aborted) return;
      if (response.status === 401 || response.status === 403) { onSessionEnded(); return; }
      if (!response.ok) throw new Error();
      setMessage(decision === "APPROVED_FOR_DEMO" ? `시연용 전환을 승인했습니다 · 00원. ${notice}` : "신청을 거절했습니다.");
      await refresh(signal);
    } catch {
      if (signal.aborted) return;
      setMessage("상태가 변경되었거나 처리하지 못했습니다. 목록을 다시 확인해 주세요.");
      await refresh(signal);
    } finally {
      if (!signal.aborted) setBusy(false);
    }
  }

  return <section><h2>시연용 유료 티어 신청 검토</h2><p className="price">00원</p><p>{notice}</p>
    <p>승인은 시연용 티어 상태만 변경하며, 사업자 확인이나 결제를 의미하지 않습니다.</p>
    <button type="button" onClick={() => { if (requests.current) void refresh(requests.current.signal); }}>대기 목록 새로고침</button>
    {items.length === 0 ? <p>검토 대기 신청이 없습니다.</p> : items.map(item =>
      <article className="card" key={item.application_id}><h3>{item.business_name}</h3>
        <p>사업자등록번호 끝 {item.business_number_last4}자리 · 신청 {item.submitted_at}</p>
        <p id={`tier-review-notice-${item.application_id}`}>{notice}</p>
        <button type="button" disabled={busy} aria-describedby={`tier-review-notice-${item.application_id}`}
          onClick={() => void decide(item, "APPROVED_FOR_DEMO")}>시연용 승인 · 00원</button>
        <button type="button" disabled={busy} onClick={() => void decide(item, "REJECTED")}>거절</button>
      </article>)}
    {message && <p role="status">{message}</p>}
  </section>;
}
