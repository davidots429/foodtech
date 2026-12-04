import { useCallback, useEffect, useRef, useState } from "react";
import { isRefreshRequired, SESSION_REFRESH_PENDING } from "./useSessionRefresh";

type Application = { application_id: string; business_name: string; business_number_last4: string;
  status: "REQUESTED" | "APPROVED_FOR_DEMO" | "REJECTED"; tier: "FREE" | "DEMO_PAID" };
const notice = "실제 과금이 발생하지 않으며 사업자 진위 조회를 수행하지 않는 비영리 시연 기능입니다.";

type ApplicationInput = { business_name: string; business_registration_number: string; notice_accepted: boolean };

export function TierConversion({ csrf, onTierChanged, onSessionEnded }: {
  csrf: string; onTierChanged: (csrf: string, tier: Application["tier"]) => void; onSessionEnded: (csrf: string) => void;
}) {
  const [application, setApplication] = useState<Application | null>(null);
  const [name, setName] = useState("");
  const [number, setNumber] = useState("");
  const [accepted, setAccepted] = useState(false);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");

  const active = useRef<AbortController | null>(null);

  const request = useCallback(async (input?: ApplicationInput) => {
    if (active.current) return;
    const controller = new AbortController();
    const { signal } = controller;
    active.current = controller;
    setBusy(true);
    setMessage("");
    try {
      const path = input ? "/api/customer/tier-requests" : "/api/customer/tier-requests/current";
      const response = await fetch(path, {
        credentials: "same-origin", cache: "no-store", signal,
        ...(input ? { method: "POST", headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
          body: JSON.stringify(input) } : {}),
      });
      if (signal.aborted) return;
      if (isRefreshRequired(response)) { setMessage(SESSION_REFRESH_PENDING); return; }
      if (response.status === 401) { onSessionEnded(csrf); return; }
      if (!response.ok) {
        setMessage(input ? response.status === 409 ? "이미 처리 중이거나 승인된 신청이 있습니다." : "신청 내용을 확인해 주세요."
          : "전환 상태를 조회하지 못했습니다.");
        return;
      }
      const result: { application: Application | null } = await response.json();
      if (signal.aborted) return;
      setApplication(result.application);
      onTierChanged(csrf, result.application?.tier ?? "FREE");
      if (input) {
        setNumber("");
        setAccepted(false);
        setMessage(`시연용 전환 신청이 접수되었습니다 · 00원. ${notice} 관리자 검토 후 상태를 새로고침해 주세요.`);
      }
    } catch {
      if (!signal.aborted) setMessage(input ? "신청을 전송하지 못했습니다." : "전환 상태를 조회하지 못했습니다.");
    } finally {
      if (active.current === controller) {
        active.current = null;
        if (!signal.aborted) setBusy(false);
      }
    }
  }, [csrf, onSessionEnded, onTierChanged]);

  useEffect(() => {
    void request();
    return () => { active.current?.abort(); active.current = null; };
  }, [request]);

  function submit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void request({ business_name: name, business_registration_number: number, notice_accepted: accepted });
  }

  return <section><h2>시연용 유료 티어 전환</h2><p className="price">00원</p><p>{notice}</p>
    {application && <div className="card">
      <p>현재 상태: {application.status === "REQUESTED" ? "관리자 검토 대기" : application.status === "APPROVED_FOR_DEMO" ? "시연용 유료 티어 승인" : "거절"} · {application.business_name} · 사업자등록번호 끝 {application.business_number_last4}자리</p>
      <p>시연용 전환 · 00원. {notice}</p>
    </div>}
    <button type="button" disabled={busy} onClick={() => void request()}>전환 상태 새로고침</button>
    {(!application || application.status === "REJECTED") && <form onSubmit={submit}>
      <p>시험용 사업자등록번호를 입력해 주세요. 실제 사업자 진위 조회는 하지 않습니다.</p>
      <label>사업자명<input value={name} onChange={event => setName(event.target.value)} minLength={2} maxLength={80} required /></label>
      <label>사업자등록번호<input value={number} onChange={event => setNumber(event.target.value)}
        inputMode="numeric" pattern="[0-9]{3}-?[0-9]{2}-?[0-9]{5}" placeholder="000-00-00000" required /></label>
      <label><input type="checkbox" checked={accepted} onChange={event => setAccepted(event.target.checked)} required /> {notice}</label>
      <button disabled={busy}>{busy ? "신청 중" : "시연용 전환 신청 · 00원"}</button>
    </form>}
    {message && <p role="status">{message}</p>}
  </section>;
}
