import { useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { loadSession, useSessionRefresh } from "./useSessionRefresh";
import { CookingWorkspace } from "./CookingWorkspace";
import { CombiMeal } from "./CombiMeal";
import { CredentialEnrollment } from "./CredentialEnrollment";
import { ExternalAiTrial } from "./ExternalAiTrial";
import { LocalChat } from "./LocalChat";
import { TierConversion } from "./TierConversion";
import { AccountWithdrawal } from "./AccountWithdrawal";
import "./style.css";

type Session = {
  email: string | null; surface: "customer"; csrf: string; refresh_available: boolean; expires_in: number;
  tier: "FREE" | "DEMO_PAID"; combi_source_mode?: "FILE_ONLY" | "DISABLED";
  local_chat_enabled?: boolean; cooking_chat_enabled?: boolean;
};
type Example = {
  source: "SYNTHETIC"; readOnly: true; title: string; message: string; menu?: string;
  observations?: { sequence: number; elapsed_seconds: number; oil_temperature_c: number }[];
  expected_process?: { status: "FAILED"; temperature_status: "HIGH_PROCESS_FAILURE"; failure_sequence: number };
};
const notice = "실제 과금이 발생하지 않으며 사업자 진위 조회를 수행하지 않는 비영리 시연 기능입니다.";

function App() {
  const [session, setSession] = useState<Session | null>(null);
  const [example, setExample] = useState<Example | null>(null);
  const [loading, setLoading] = useState(true);
  const [withdrawalFlow, setWithdrawalFlow] = useState(false);
  const [error, setError] = useState("");
  useSessionRefresh("customer", session, setError);
  const [totpSecret, setTotpSecret] = useState("");
  const [totpCode, setTotpCode] = useState("");
  const [totpStatus, setTotpStatus] = useState("");
  const [totpBusy, setTotpBusy] = useState(false);
  const [totpCompleted, setTotpCompleted] = useState(false);
  const [credentialId, setCredentialId] = useState("");
  const totpRequestActive = useRef(false);

  useEffect(() => {
    loadSession("customer")
      .then(async (response) => response.ok ? setSession(await response.json()) : null)
      .catch(() => setError("인증 서버에 연결할 수 없습니다."))
      .finally(() => setLoading(false));
  }, []);

  useEffect(() => {
    if (!session) return;
    const controller = new AbortController();
    fetch("/api/customer/example", { credentials: "same-origin", cache: "no-store", signal: controller.signal })
      .then(async (response) => {
        if (!response.ok) throw new Error();
        const data = await response.json() as Example;
        if (!controller.signal.aborted) setExample(data);
      })
      .catch(() => { if (!controller.signal.aborted) setError("예시 자료를 읽지 못했습니다."); });
    return () => controller.abort();
  }, [session]);

  async function logout() {
    if (!session) return;
    const response = await fetch("/api/customer/logout", {
      method: "POST", credentials: "same-origin", headers: { "X-CSRF-Token": session.csrf },
    });
    if (!response.ok) { setError("로그아웃에 실패했습니다."); return; }
    const result: { logoutUrl: string } = await response.json();
    window.location.assign(result.logoutUrl);
  }

  async function startTotp() {
    if (!session || totpRequestActive.current || totpCompleted) return;
    totpRequestActive.current = true;
    setTotpBusy(true);
    setTotpStatus("");
    try {
      const response = await fetch("/api/customer/mfa/totp/start", {
        method: "POST", credentials: "same-origin", headers: { "X-CSRF-Token": session.csrf },
      });
      if (!response.ok) { setTotpStatus("인증 앱 등록을 시작하지 못했습니다. 다시 로그인해 보세요."); return; }
      const result: { secret: string } = await response.json();
      setTotpSecret(result.secret);
    } catch {
      setTotpStatus("인증 서버에 연결할 수 없습니다.");
    } finally {
      totpRequestActive.current = false;
      setTotpBusy(false);
    }
  }

  async function verifyTotp() {
    if (!session || !/^\d{6}$/.test(totpCode) || totpRequestActive.current || totpCompleted) return;
    totpRequestActive.current = true;
    setTotpBusy(true);
    try {
      const response = await fetch("/api/customer/mfa/totp/verify", {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": session.csrf },
        body: JSON.stringify({ code: totpCode }),
      });
      if (!response.ok) { setTotpStatus("코드를 확인하지 못했습니다. 인증 앱의 새 코드를 입력해 주세요."); return; }
      setTotpSecret("");
      setTotpCode("");
      setTotpCompleted(true);
      setTotpStatus("인증 앱 등록이 완료되었습니다. 다음 로그인부터 TOTP 인증을 사용합니다.");
    } catch {
      setTotpStatus("인증 서버에 연결할 수 없습니다.");
    } finally {
      totpRequestActive.current = false;
      setTotpBusy(false);
    }
  }

  return <main className="shell">
    <header><p className="eyebrow">Foodtech · 고객</p><h1>스마트키친 의사결정 지원</h1>
      <p>조리 데이터와 AI 권고를 운영자가 검토하는 서비스입니다.</p></header>
    {error && <p role="alert" className="error">{error}</p>}
    {!loading && <AccountWithdrawal csrf={session?.csrf} onAccountFlow={setWithdrawalFlow} onRequested={() => {
      setSession(null); setExample(null); setCredentialId(""); setTotpSecret(""); setTotpCode("");
    }} />}
    {loading ? <p>로그인 상태를 확인하는 중입니다.</p> : session ? <>
      <section className="account-summary"><div><h2>계정</h2><p>{session.email ?? "고객"}님 · {session.tier === "DEMO_PAID" ? "시연용 유료 티어 · 00원" : "무료 티어"}</p>{session.tier === "DEMO_PAID" && <p>{notice}</p>}</div>
        <button onClick={logout}>로그아웃</button>
        {example && <div className="card">
          <h3>{example.title}{example.menu && ` · ${example.menu}`}</h3><p>{example.message}</p><small>합성 예시 · 읽기 전용</small>
          {!!example.observations?.length && <table className="example-observations" aria-label="합성 기름 온도 관측값">
            <thead><tr><th scope="col">관측 순서</th><th scope="col">경과 시간 (초)</th><th scope="col">기름 온도 (°C)</th></tr></thead>
            <tbody>{example.observations.map(value => <tr key={value.sequence}>
              <td>{value.sequence}</td><td>{value.elapsed_seconds}</td><td>{value.oil_temperature_c}</td>
            </tr>)}</tbody>
          </table>}
          {example.expected_process?.status === "FAILED" && example.expected_process.temperature_status === "HIGH_PROCESS_FAILURE" &&
            <p><strong>예상 공정 판정</strong> · {example.expected_process.failure_sequence}번째 관측에서 고온으로 공정 실패</p>}
        </div>}
        {session.local_chat_enabled !== false && <p className="small">조리 상담은 로컬 AI로 실행되며 결과는 검토 후 활용합니다.</p>}
      </section>
      {session.local_chat_enabled === false ? <section><h2>AI 조리 상담</h2>
        <p>현재 이 시연 환경에서는 채팅을 사용할 수 없습니다.</p>
      </section> : <LocalChat csrf={session.csrf} />}
      <CookingWorkspace csrf={session.csrf} cookingChatEnabled={session.cooking_chat_enabled} />
      {session.combi_source_mode !== "DISABLED" && <CombiMeal csrf={session.csrf} fileOnly={session.combi_source_mode === "FILE_ONLY"} />}
      <CredentialEnrollment csrf={session.csrf} onRegistered={setCredentialId} />
      <ExternalAiTrial csrf={session.csrf} credentialId={credentialId}
        onCredentialIdChange={setCredentialId} />
      <TierConversion csrf={session.csrf} onTierChanged={tier => setSession(previous => previous ? { ...previous, tier } : previous)} />
      <section><h2>계정 보안</h2><p>관리자 추가 인증에 사용할 인증 앱을 등록할 수 있습니다.</p>
        {totpCompleted ? null : !totpSecret ? <button type="button" onClick={startTotp} disabled={totpBusy}>인증 앱 등록 시작</button> : <>
          <p>인증 앱에서 수동 설정을 선택하고 아래 등록 키를 입력하세요. 키와 인증 코드를 다른 사람에게 공유하지 마세요.</p>
          <code className="totp-secret">{totpSecret}</code>
          <label className="totp-label">인증 앱의 6자리 코드
            <input value={totpCode} onChange={(event) => setTotpCode(event.target.value.replace(/\D/g, "").slice(0, 6))}
              inputMode="numeric" autoComplete="one-time-code" maxLength={6} />
          </label>
          <button type="button" onClick={verifyTotp} disabled={totpCode.length !== 6 || totpBusy}>등록 확인</button>
        </>}
        {totpStatus && <p role="status">{totpStatus}</p>}
      </section>
    </> : !withdrawalFlow ? <section><h2>시작하기</h2><p>가입할 때 사업자등록번호나 AI API 키가 필요하지 않습니다.</p>
      <div className="actions"><a className="button" href="/api/auth/customer/signup">무료 가입</a>
        <a className="button secondary" href="/api/auth/customer/login">로그인</a></div></section> : null}
  </main>;
}

createRoot(document.getElementById("root")!).render(<App />);

