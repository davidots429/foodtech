import { useEffect } from "react";

type RefreshSession = { csrf: string; refresh_available: boolean; expires_in: number };

/** Recover a refreshable session after a page reload; the token stays on the server. */
export async function loadSession(surface: "customer" | "admin", signal?: AbortSignal): Promise<Response> {
  const path = `/api/${surface}`;
  const me = await fetch(`${path}/me`, { credentials: "same-origin", signal });
  if (me.status !== 401) return me;
  const context = await fetch(`${path}/session/refresh-context`, { credentials: "same-origin", cache: "no-store", signal });
  if (!context.ok) return me;
  const value: { csrf?: unknown } = await context.json();
  if (typeof value.csrf !== "string" || !value.csrf) return me;
  const refreshed = await fetch(`${path}/session/refresh`, {
    method: "POST", credentials: "same-origin", signal, headers: { "X-CSRF-Token": value.csrf },
  });
  return refreshed.ok ? fetch(`${path}/me`, { credentials: "same-origin", signal }) : me;
}

/** Refresh only when configured; the server retains the refresh token. */
export function useSessionRefresh(surface: "customer" | "admin", session: RefreshSession | null,
                                  report: (csrf: string, message: string) => void, onSessionEnded: (csrf: string) => void) {
  useEffect(() => {
    if (!session?.refresh_available) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    let conflicts = 0;
    const schedule = (seconds: number) => {
      timer = setTimeout(() => { void refresh(); }, Math.max(10, seconds - 300) * 1000);
    };
    const refresh = async () => {
      try {
        const response = await fetch(`/api/${surface}/session/refresh`, {
          method: "POST", credentials: "same-origin", signal: controller.signal,
          headers: { "X-CSRF-Token": session.csrf },
        });
        if (controller.signal.aborted) return;
        if (response.status === 409) {
          if (++conflicts >= 6) { report(session.csrf, "로그인 상태 갱신이 지연되었습니다. 다시 로그인해 주세요."); return; }
          timer = setTimeout(() => { void refresh(); }, 10_000); return;
        }
        if (response.status === 401 || response.status === 403) {
          onSessionEnded(session.csrf);
          return;
        }
        if (!response.ok) throw new Error("refresh unavailable");
        const value: { expires_in: number } = await response.json();
        if (controller.signal.aborted) return;
        if (!Number.isFinite(value.expires_in) || value.expires_in <= 0) throw new Error("invalid expiry");
        conflicts = 0;
        schedule(value.expires_in);
      } catch {
        if (!controller.signal.aborted) {
          report(session.csrf, "로그인 상태 갱신을 다시 시도합니다.");
          timer = setTimeout(() => { void refresh(); }, 60_000);
        }
      }
    };
    schedule(session.expires_in);
    return () => { controller.abort(); if (timer !== undefined) clearTimeout(timer); };
  }, [surface, session?.csrf, session?.refresh_available, report, onSessionEnded]);
}
