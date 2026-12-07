"use client";

import { PlayCircle, RefreshCw, ServerCrash } from "lucide-react";
import { Button } from "@/components/forge/primitives";
import { DEMO_VIDEO_URL, TYPICAL_COLD_START_S, useBackendStatus } from "@/lib/backend-status";

/**
 * Renders the workspace only once the backend has answered. Until then it says what is happening;
 * it never renders cached, sample or placeholder operational data in place of the real thing.
 */
export function BackendGate({ children }: { children: React.ReactNode }) {
  const { phase, elapsedS, retry } = useBackendStatus();
  if (phase === "ready") return <>{children}</>;

  if (phase === "unavailable") {
    return (
      <Panel>
        <ServerCrash className="h-8 w-8 text-failure" aria-hidden />
        <h1 className="text-lg font-semibold text-ink-hi">The backend is not responding</h1>
        <p className="max-w-md text-sm text-ink-mut">
          No answer after {elapsedS} s. The hosted backend may be redeploying or out of free-tier hours. Nothing
          is shown here until it responds: no cached or sample data.
        </p>
        <div className="flex flex-wrap items-center justify-center gap-2">
          <Button variant="outline" size="sm" onClick={retry}>
            <RefreshCw className="h-3.5 w-3.5" /> Try again
          </Button>
          <a
            href={DEMO_VIDEO_URL}
            className="inline-flex items-center gap-1.5 rounded-md border border-brand/40 bg-brand-soft px-3 py-1.5 text-sm font-medium text-brand hover:bg-brand/20"
          >
            <PlayCircle className="h-4 w-4" aria-hidden /> Watch the recorded demo
          </a>
        </div>
      </Panel>
    );
  }

  const waking = phase === "waking";
  return (
    <Panel>
      <div className="flex gap-1.5" aria-hidden>
        {[0, 1, 2].map((i) => (
          <span key={i} className="h-2 w-2 rounded-full bg-agent animate-pulse-soft" style={{ animationDelay: `${i * 0.18}s` }} />
        ))}
      </div>
      <h1 className="text-lg font-semibold text-ink-hi">
        {waking ? "The backend is waking up" : "Connecting to the backend"}
      </h1>
      {waking && (
        <p className="max-w-md text-sm text-ink-mut">
          A free-tier deployment sleeps when idle. The first request usually takes about{" "}
          {TYPICAL_COLD_START_S} s. Retrying automatically.
        </p>
      )}
      <p className="mono text-xs text-ink-faint" aria-live="off">
        {elapsedS} s elapsed
      </p>
      {waking && elapsedS >= 20 && (
        <a href={DEMO_VIDEO_URL} className="text-xs text-brand underline-offset-2 hover:underline">
          Or watch the recorded demo while you wait
        </a>
      )}
    </Panel>
  );
}

function Panel({ children }: { children: React.ReactNode }) {
  return (
    <div className="flex min-h-[60vh] items-center justify-center p-6">
      <div
        role="status"
        aria-live="polite"
        className="flex max-w-lg flex-col items-center gap-3 rounded-2xl border border-line-strong bg-surface-1/80 px-8 py-10 text-center backdrop-blur"
      >
        {children}
      </div>
    </div>
  );
}
