"use client";

import { useEffect, useState } from "react";
import { useBackendStatus } from "@/lib/backend-status";
import { useMissions } from "@/lib/hooks";
import { Badge } from "@/components/forge/primitives";

/**
 * Connection/freshness indicator (gap M7). The UI polls, so a dropped backend would otherwise serve the
 * last cache indefinitely with confident, frozen numbers. This reflects the *real* state: Connected when
 * the last poll succeeded recently, Stale when it's aged or erroring, Offline when the browser has no
 * network, so a viewer never mistakes a frozen screen for a current one.
 *
 * It says "Connected", not "Live": it describes the link to the backend, not the data source. In demo
 * mode the data is synthetic (the SYNTHETIC badge beside it), and a "Live" badge next to it read as a
 * claim that the readings were real.
 */
export function ConnectionStatus() {
  const { dataUpdatedAt, isError, isPlaceholderData } = useMissions(8000);
  const { phase } = useBackendStatus();
  const [online, setOnline] = useState(true);

  useEffect(() => {
    const sync = () => setOnline(navigator.onLine);
    sync();
    window.addEventListener("online", sync);
    window.addEventListener("offline", sync);
    return () => {
      window.removeEventListener("online", sync);
      window.removeEventListener("offline", sync);
    };
  }, []);

  if (!online) return <Badge tone="failure" dot>Offline · last known</Badge>;
  if (phase === "unavailable") return <Badge tone="failure" dot>Backend unavailable</Badge>;
  // "Connected" is earned by a successful response, never assumed while the first request is still pending.
  // A role switch refetches under the new identity while showing the previous answer; that is not a
  // lost connection, so it does not downgrade the badge.
  if (phase !== "ready" || (!dataUpdatedAt && !isPlaceholderData)) {
    return <Badge tone="warning" dot>{phase === "waking" ? "Waking backend" : "Connecting"}</Badge>;
  }

  const ageS = dataUpdatedAt ? Math.round((Date.now() - dataUpdatedAt) / 1000) : null;
  if (isError || (ageS != null && ageS > 25)) {
    return <Badge tone="warning" dot>Stale{ageS != null ? ` · ${ageS}s` : ""}</Badge>;
  }
  return (
    <span title={`Backend reachable${ageS != null ? `; updated ${ageS}s ago` : ""}. Says nothing about whether the data is real or synthetic.`}>
      <Badge tone="verified" dot>Connected</Badge>
    </span>
  );
}
