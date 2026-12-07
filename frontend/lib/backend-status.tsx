"use client";

import { useQueryClient } from "@tanstack/react-query";
import { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";

/**
 * Backend availability, checked before the workspace renders any operational data.
 *
 * A backend deployed on a free tier sleeps when idle. A request to a sleeping backend
 * is held open by the frontend's proxy until the backend boots (measured at about 50 s), so without this
 * the workspace showed an empty, "Live"-badged fleet for most of a minute. Here the UI says what is
 * happening, retries with backoff, and after a bounded wait offers the recorded demo instead.
 */
export type BackendPhase = "connecting" | "waking" | "ready" | "unavailable";

/** After this long with no answer the UI says the backend is waking up rather than just "connecting". */
export const WAKING_AFTER_MS = 3_000;
/** Total time to keep retrying before showing the unavailable state. */
export const GIVE_UP_AFTER_MS = 150_000;
/** Per-probe timeout. Long enough for one cold start held open by the proxy. */
export const PROBE_TIMEOUT_MS = 90_000;
/** Measured cold start of the hosted backend; shown to the user as an expectation, not a promise. */
export const TYPICAL_COLD_START_S = 50;

export const DEMO_VIDEO_URL =
  process.env.NEXT_PUBLIC_DEMO_VIDEO_URL ||
  "https://github.com/ghantapavan93/verified-recovery-agent/releases/download/demo-v1/vra-demo.mp4";

/** Backoff between failed probes: 2 s, 4 s, 8 s, then 15 s. */
export function retryDelayMs(attempt: number): number {
  return Math.min(2_000 * 2 ** attempt, 15_000);
}

/** One health probe. True only when the backend answers and reports its database as reachable. */
export async function probeBackend(signal?: AbortSignal): Promise<boolean> {
  try {
    const res = await fetch("/health", { cache: "no-store", signal });
    if (!res.ok) return false;
    const body = (await res.json().catch(() => null)) as { status?: string } | null;
    return body?.status === "ok";
  } catch {
    return false;
  }
}

interface BackendStatus {
  phase: BackendPhase;
  elapsedS: number;
  retry: () => void;
}

const Ctx = createContext<BackendStatus>({ phase: "ready", elapsedS: 0, retry: () => {} });

export function useBackendStatus(): BackendStatus {
  return useContext(Ctx);
}

export function BackendStatusProvider({ children }: { children: React.ReactNode }) {
  const queryClient = useQueryClient();
  const [phase, setPhase] = useState<BackendPhase>("connecting");
  const [elapsedS, setElapsedS] = useState(0);
  const [run, setRun] = useState(0);
  const phaseRef = useRef(phase);
  phaseRef.current = phase;

  useEffect(() => {
    let cancelled = false;
    let inFlight: AbortController | null = null;
    const started = Date.now();
    setPhase("connecting");
    setElapsedS(0);

    const tick = setInterval(() => {
      const ms = Date.now() - started;
      setElapsedS(Math.round(ms / 1000));
      if (ms >= WAKING_AFTER_MS && phaseRef.current === "connecting") setPhase("waking");
    }, 1_000);

    (async () => {
      for (let attempt = 0; !cancelled; attempt++) {
        inFlight = new AbortController();
        const timeout = setTimeout(() => inFlight?.abort(), PROBE_TIMEOUT_MS);
        const ok = await probeBackend(inFlight.signal);
        clearTimeout(timeout);
        if (cancelled) return;
        if (ok) {
          setPhase("ready");
          // Anything that failed while the backend was asleep is refetched now that it answers.
          queryClient.invalidateQueries();
          return;
        }
        if (Date.now() - started >= GIVE_UP_AFTER_MS) {
          setPhase("unavailable");
          return;
        }
        await new Promise((r) => setTimeout(r, retryDelayMs(attempt)));
      }
    })();

    return () => {
      cancelled = true;
      inFlight?.abort();
      clearInterval(tick);
    };
  }, [run, queryClient]);

  const retry = useCallback(() => setRun((n) => n + 1), []);
  return <Ctx.Provider value={{ phase, elapsedS, retry }}>{children}</Ctx.Provider>;
}
