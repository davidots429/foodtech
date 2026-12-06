import { Fragment, useCallback, useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { isRefreshRequired, loadSession, SESSION_REFRESH_PENDING, useSessionRefresh } from "./useSessionRefresh";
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
  chat_mode?: "DEMO"; external_ai_enabled?: boolean; local_chat_enabled?: boolean; cooking_chat_enabled?: boolean; cooking_source_mode?: "PREBOUND" | "DISABLED";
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
  const [signingOut, setSigningOut] = useState(false);
  const [totpSecret, setTotpSecret] = useState("");
  const [totpCode, setTotpCode] = useState("");
  const [totpStatus, setTotpStatus] = useState("");
  const [totpBusy, setTotpBusy] = useState(false);
  const [totpCompleted, setTotpCompleted] = useState(false);
  const [credentialId, setCredentialId] = useState("");
  const totpRequestActive = useRef(false);
  const lifetime = useRef<{ csrf: string; controller: AbortController } | null>(null);
  const logoutRequest = useRef<AbortController | null>(null);

  const endSession = useCallback((csrf: string, message = "고객 세션이 종료되었습니다. 다시 로그인해 주세요.") => {
    const current = lifetime.current;
    if (!current || current.csrf !== csrf || current.controller.signal.aborted) return false;
    current.controller.abort();
    logoutRequest.current?.abort();
    logoutRequest.current = null;
    totpRequestActive.current = false;
    setSession(null);
    setExample(null);
    setCredentialId("");
    setTotpSecret("");
    setTotpCode("");
    setTotpStatus("");
    setTotpCompleted(false);
    setTotpBusy(false);
    setSigningOut(false);
    setError(message);
    return true;
  }, []);
  const reportRefreshError = useCallback((csrf: string, message: string) => {
    const current = lifetime.current;
    if (current?.csrf === csrf && !current.controller.signal.aborted) setError(message);
  }, []);
  useSessionRefresh("customer", session, reportRefreshError, endSession);

  useEffect(() => {
    const controller = new AbortController();
    loadSession("customer", controller.signal)
      .then(async response => {
        if (!response.ok) return;
        const current = await response.json() as Session;
        if (controller.signal.aborted) return;
        lifetime.current?.controller.abort();
        lifetime.current = { csrf: current.csrf, controller: new AbortController() };
        setSession(current);
      })
      .catch((error: unknown) => {
        if (!controller.signal.aborted) setError(error instanceof Error && error.message === SESSION_REFRESH_PENDING
          ? SESSION_REFRESH_PENDING : "인증 서버에 연결할 수 없습니다.");
      })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => {
      controller.abort();
      lifetime.current?.controller.abort();
      lifetime.current = null;
      logoutRequest.current?.abort();
      logoutRequest.current = null;
    };
  }, []);

  const changeTier = useCallback((csrf: string, tier: Session["tier"]) => {
    const current = lifetime.current;
    if (current?.csrf !== csrf || current.controller.signal.aborted) return;
    setSession(previous => previous?.csrf === csrf && previous.tier !== tier ? { ...previous, tier } : previous);
  }, []);

  const sessionCsrf = session?.csrf;
  useEffect(() => {
    const current = lifetime.current;
    if (!current || current.csrf !== sessionCsrf || current.controller.signal.aborted) return;
    const { signal } = current.controller;
    fetch("/api/customer/example", { credentials: "same-origin", cache: "no-store", signal })
      .then(async (response) => {
        if (signal.aborted) return;
        if (isRefreshRequired(response)) { setError(SESSION_REFRESH_PENDING); return; }
        if (response.status === 401 || response.status === 403) { endSession(current.csrf); return; }
        if (!response.ok) throw new Error();
        const data = await response.json() as Example;
        if (!signal.aborted) setExample(data);
      })
      .catch(() => { if (!signal.aborted) setError("예시 자료를 읽지 못했습니다."); });
  }, [sessionCsrf, endSession]);

  async function logout() {
    const current = lifetime.current;
    if (!current || session?.csrf !== current.csrf || current.controller.signal.aborted || logoutRequest.current) return;
    const controller = new AbortController();
    logoutRequest.current = controller;
    setSigningOut(true);
    try {
      const response = await fetch("/api/customer/logout", {
        method: "POST", credentials: "same-origin", signal: controller.signal,
        headers: { "X-CSRF-Token": current.csrf },
      });
      if (controller.signal.aborted || lifetime.current !== current || current.controller.signal.aborted) return;
      if (response.status === 401 || response.status === 403) { endSession(current.csrf); return; }
      if (!response.ok) throw new Error();
      // The session has ended even if reading the Cognito redirect fails.
      logoutRequest.current = null;
      if (!endSession(current.csrf, "")) return;
      const result: { logoutUrl?: string } | null = await response.json().catch(() => null);
      if (lifetime.current === current && result?.logoutUrl) window.location.assign(result.logoutUrl);
    } catch {
      if (!controller.signal.aborted && !current.controller.signal.aborted) setError("로그아웃에 실패했습니다.");
    } finally {
      if (logoutRequest.current === controller) {
        logoutRequest.current = null;
        setSigningOut(false);
      }
    }
  }

  async function updateTotp(operation: "start" | "verify") {
    const current = lifetime.current;
    if (!current || session?.csrf !== current.csrf || current.controller.signal.aborted || totpRequestActive.current || totpCompleted) return;
    const verify = operation === "verify";
    if (verify && !/^\d{6}$/.test(totpCode)) return;
    const { signal } = current.controller;
    totpRequestActive.current = true;
    setTotpBusy(true);
    setTotpStatus("");
    try {
      const response = await fetch(`/api/customer/mfa/totp/${operation}`, {
        method: "POST", credentials: "same-origin", signal,
        headers: { "Content-Type": "application/json", "X-CSRF-Token": current.csrf },
        body: verify ? JSON.stringify({ code: totpCode }) : undefined,
      });
      if (signal.aborted) return;
      if (isRefreshRequired(response)) { setTotpStatus(SESSION_REFRESH_PENDING); return; }
      if (response.status === 401 || response.status === 403) { endSession(current.csrf); return; }
      if (!response.ok) {
        setTotpStatus(verify ? "코드를 확인하지 못했습니다. 인증 앱의 새 코드를 입력해 주세요."
          : "인증 앱 등록을 시작하지 못했습니다. 다시 로그인해 보세요.");
        return;
      }
      if (!verify) {
        const result: { secret: string } = await response.json();
        if (!signal.aborted) setTotpSecret(result.secret);
        return;
      }
      setTotpSecret("");
      setTotpCode("");
      setTotpCompleted(true);
      setTotpStatus("인증 앱 등록이 완료되었습니다. 다음 로그인부터 TOTP 인증을 사용합니다.");
    } catch {
      if (!signal.aborted) setTotpStatus("인증 서버에 연결할 수 없습니다.");
    } finally {
      if (!signal.aborted) {
        totpRequestActive.current = false;
        setTotpBusy(false);
      }
    }
  }

  function changeCredential(id: string) {
    const current = lifetime.current;
    if (current && session?.csrf === current.csrf && !current.controller.signal.aborted) setCredentialId(id);
  }

  return <main className="shell">
    <header><p className="eyebrow">Foodtech · 고객</p><h1>스마트키친 의사결정 지원</h1>
      <p>조리 데이터와 AI 권고를 운영자가 검토하는 서비스입니다.</p></header>
    {error && <p role="alert" className="error">{error}</p>}
    {!loading && <AccountWithdrawal csrf={session?.csrf} onAccountFlow={setWithdrawalFlow} onRequested={() => {
      if (session) endSession(session.csrf, "");
    }} />}
    {loading ? <p>로그인 상태를 확인하는 중입니다.</p> : session ? <Fragment key={session.csrf}>
      <section className="account-summary"><div><h2>계정</h2><p>{session.email ?? "고객"}님 · {session.tier === "DEMO_PAID" ? "시연용 유료 티어 · 00원" : "무료 티어"}</p>{session.tier === "DEMO_PAID" && <p>{notice}</p>}</div>
        <button onClick={logout} disabled={signingOut}>로그아웃</button>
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
        {session.local_chat_enabled !== false && <p className="small">{session.chat_mode === "DEMO"
          ? "조리 상담은 시연용 응답으로 제공하며 실제 모델을 호출하지 않습니다."
          : "조리 상담은 로컬 AI로 실행되며 결과는 검토 후 활용합니다."}</p>}
      </section>
      {session.local_chat_enabled === false ? <section><h2>AI 조리 상담</h2>
        <p>현재 이 시연 환경에서는 채팅을 사용할 수 없습니다.</p>
      </section> : <LocalChat csrf={session.csrf} demoMode={session.chat_mode === "DEMO"} onSessionEnded={endSession} />}
      {session.cooking_source_mode === "DISABLED" ? <section><h2>조리작업</h2>
        <p>현재 이 시연 환경에서는 조리작업 저장소를 사용할 수 없습니다.</p>
      </section> : <CookingWorkspace csrf={session.csrf} cookingChatEnabled={session.cooking_chat_enabled} chatDemoMode={session.chat_mode === "DEMO"}
        preboundSourcesOnly={session.cooking_source_mode === "PREBOUND"} onSessionEnded={endSession} />}
      {session.combi_source_mode !== "DISABLED" && <CombiMeal key={session.csrf} csrf={session.csrf} fileOnly={session.combi_source_mode === "FILE_ONLY"} />}
      {session.external_ai_enabled !== false && <>
        <CredentialEnrollment csrf={session.csrf} onRegistered={changeCredential} />
        <ExternalAiTrial csrf={session.csrf} credentialId={credentialId}
          onCredentialIdChange={changeCredential} />
      </>}
      <TierConversion csrf={session.csrf} onTierChanged={changeTier} onSessionEnded={endSession} />
      <section><h2>계정 보안</h2><p>관리자 추가 인증에 사용할 인증 앱을 등록할 수 있습니다.</p>
        {totpCompleted ? null : !totpSecret ? <button type="button" onClick={() => void updateTotp("start")} disabled={totpBusy}>인증 앱 등록 시작</button> : <>
          <p>인증 앱에서 수동 설정을 선택하고 아래 등록 키를 입력하세요. 키와 인증 코드를 다른 사람에게 공유하지 마세요.</p>
          <code className="totp-secret">{totpSecret}</code>
          <label className="totp-label">인증 앱의 6자리 코드
            <input value={totpCode} onChange={(event) => setTotpCode(event.target.value.replace(/\D/g, "").slice(0, 6))}
              inputMode="numeric" autoComplete="one-time-code" maxLength={6} />
          </label>
          <button type="button" onClick={() => void updateTotp("verify")} disabled={totpCode.length !== 6 || totpBusy}>등록 확인</button>
        </>}
        {totpStatus && <p role="status">{totpStatus}</p>}
      </section>
    </Fragment> : !withdrawalFlow ? <section><h2>시작하기</h2><p>가입할 때 사업자등록번호나 AI API 키가 필요하지 않습니다.</p>
      <div className="actions"><a className="button" href="/api/auth/customer/signup">무료 가입</a>
        <a className="button secondary" href="/api/auth/customer/login">로그인</a></div></section> : null}
  </main>;
}

createRoot(document.getElementById("root")!).render(<App />);

