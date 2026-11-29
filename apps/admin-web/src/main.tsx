import { useCallback, useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { loadSession, useSessionRefresh } from "./useSessionRefresh";
import { TierReview } from "./TierReview";
import { ModelTrial } from "./ModelTrial";
import "./style.css";

type Session = { email: string | null; surface: "admin"; csrf: string; refresh_available: boolean; expires_in: number;
  model_trial_enabled?: boolean };

function App() {
  const [session, setSession] = useState<Session | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [code, setCode] = useState("");
  const [challenge, setChallenge] = useState(false);
  const [busy, setBusy] = useState(false);
  const requestActive = useRef(false);
  const [signingOut, setSigningOut] = useState(false);
  const logoutRequest = useRef<AbortController | null>(null);

  const endSession = useCallback(() => {
    logoutRequest.current?.abort();
    logoutRequest.current = null;
    setSigningOut(false);
    setSession(null);
    setChallenge(false);
    setError("관리자 세션이 종료되었습니다. 다시 로그인해 주세요.");
  }, []);
  useSessionRefresh("admin", session, setError, endSession);

  useEffect(() => {
    loadSession("admin")
      .then(async (response) => response.ok ? setSession(await response.json()) : null)
      .catch(() => setError("인증 서버에 연결할 수 없습니다."))
      .finally(() => setLoading(false));
    return () => logoutRequest.current?.abort();
  }, []);

  async function logout() {
    if (!session || logoutRequest.current) return;
    const controller = new AbortController();
    logoutRequest.current = controller;
    setSigningOut(true);
    try {
      const response = await fetch("/api/admin/logout", {
        method: "POST", credentials: "same-origin", signal: controller.signal,
        headers: { "X-CSRF-Token": session.csrf },
      });
      if (controller.signal.aborted) return;
      if (response.status === 401 || response.status === 403) { endSession(); return; }
      if (!response.ok) { setError("로그아웃에 실패했습니다."); return; }
      const result: { logoutUrl: string } = await response.json();
      if (controller.signal.aborted) return;
      setSession(null);
      window.location.assign(result.logoutUrl);
    } catch {
      if (!controller.signal.aborted) setError("로그아웃에 실패했습니다.");
    } finally {
      if (logoutRequest.current === controller) {
        logoutRequest.current = null;
        setSigningOut(false);
      }
    }
  }

  async function authenticate(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (requestActive.current) return;
    requestActive.current = true;
    setBusy(true); setError("");
    const next = challenge;
    try {
      const response = await fetch(next ? "/api/auth/admin/totp" : "/api/auth/admin/password", {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(next ? { code } : { username, password }),
      });
      setPassword(""); setCode("");
      if (!response.ok) {
        setError(next ? "인증 코드를 확인하지 못했습니다. 다시 로그인해 주세요." : "로그인 정보를 확인하지 못했습니다.");
        if (next) setChallenge(false);
        return;
      }
      if (next) {
        const me = await fetch("/api/admin/me", { credentials: "same-origin" });
        if (!me.ok) throw new Error("session");
        setSession(await me.json()); setChallenge(false);
      } else setChallenge(true);
    } catch { setError("인증 서버에 연결할 수 없습니다."); }
    finally { requestActive.current = false; setBusy(false); }
  }

  return <main className="shell"><header><p className="eyebrow">Foodtech · 프로젝트 관리자</p>
    <h1>관리자 작업 공간</h1><p>고객 서비스와 분리된 인증·권한 경계입니다.</p></header>
    {error && <p role="alert" className="error">{error}</p>}
    {loading ? <p>로그인 상태를 확인하는 중입니다.</p> : session ? <section>
      <h2>관리자 인증됨</h2><p>{session.email ?? "관리자"}</p>
      <button disabled={signingOut} onClick={logout}>로그아웃</button><TierReview key={session.csrf} csrf={session.csrf} onSessionEnded={endSession} />
      {session.model_trial_enabled && <ModelTrial key={`model-trial-${session.csrf}`} csrf={session.csrf} onSessionEnded={endSession} />}
    </section> : <section><h2>관리자 로그인</h2><p>관리자 권한은 공개 가입으로 부여되지 않습니다.</p>
      <form onSubmit={authenticate}>
        {challenge ? <><label htmlFor="totp">인증 앱의 6자리 코드</label><input id="totp" value={code} onChange={e => setCode(e.target.value)} inputMode="numeric" autoComplete="one-time-code" maxLength={6} required /></>
          : <><label htmlFor="username">이메일</label><input id="username" type="email" value={username} onChange={e => setUsername(e.target.value)} autoComplete="username" required />
            <label htmlFor="password">비밀번호</label><input id="password" type="password" value={password} onChange={e => setPassword(e.target.value)} autoComplete="current-password" required /></>}
        <button disabled={busy}>{busy ? "확인 중" : challenge ? "추가 인증" : "로그인"}</button>
      </form></section>}
  </main>;
}

createRoot(document.getElementById("root")!).render(<App />);

