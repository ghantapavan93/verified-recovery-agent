import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { BackendGate } from "@/components/shell/backend-gate";
import { BackendStatusProvider, probeBackend, retryDelayMs } from "@/lib/backend-status";

function renderGate() {
  const client = new QueryClient();
  return render(
    <QueryClientProvider client={client}>
      <BackendStatusProvider>
        <BackendGate>
          <div>fleet data</div>
        </BackendGate>
      </BackendStatusProvider>
    </QueryClientProvider>,
  );
}

describe("backend availability gate", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("backs off between probes and caps the delay", () => {
    expect([0, 1, 2, 3, 6].map(retryDelayMs)).toEqual([2000, 4000, 8000, 15000, 15000]);
  });

  it("treats a degraded health answer as not ready", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: true, json: async () => ({ status: "degraded" }) }));
    await expect(probeBackend()).resolves.toBe(false);
  });

  it("says the backend is waking up instead of rendering data while the first request is pending", async () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {}))); // a cold start: the request just hangs
    renderGate();
    expect(screen.getByText("Connecting to the backend")).toBeInTheDocument();
    await act(async () => {
      vi.advanceTimersByTime(4_000);
    });
    expect(screen.getByText("The backend is waking up")).toBeInTheDocument();
    expect(screen.queryByText("fleet data")).not.toBeInTheDocument();
  });

  it("renders the workspace once health answers ok", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: true, json: async () => ({ status: "ok" }) }));
    renderGate();
    await act(async () => {
      await vi.runOnlyPendingTimersAsync();
    });
    expect(screen.getByText("fleet data")).toBeInTheDocument();
  });

  it("gives up after the retry budget and links to the recorded demo", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: false, json: async () => ({}) }));
    renderGate();
    for (let i = 0; i < 20; i++) {
      await act(async () => {
        vi.advanceTimersByTime(15_000);
        await Promise.resolve();
      });
    }
    expect(screen.getByText("The backend is not responding")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /recorded demo/i })).toHaveAttribute("href", expect.stringContaining("demo-v1"));
    expect(screen.queryByText("fleet data")).not.toBeInTheDocument();
  });
});
