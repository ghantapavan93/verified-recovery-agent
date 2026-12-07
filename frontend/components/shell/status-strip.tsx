"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useMissions } from "@/lib/hooks";
import { AgentActivityIndicator } from "@/components/forge/badges";
import { ProgressBar } from "@/components/forge/primitives";
import { stateMeta } from "@/lib/state-meta";

const ACTIVE = new Set([
  "RECOVERY_CONTRACT_DRAFTED",
  "RECOVERY_CONTRACT_REVIEWED",
  "AWAITING_REQUIRED_EVIDENCE",
  "READY_FOR_MONITORING",
  "MONITORING_RECOVERY",
  "CONTINGENCY_AWAITING_APPROVAL",
  "CONTINGENCY_IN_PROGRESS",
]);

export function StatusStrip() {
  const { data } = useMissions(2500);
  const pathname = usePathname();
  // On a mission page the strip follows that mission, so it never names a different incident than the
  // header above it; elsewhere it shows the first mission with work in flight.
  const viewed = pathname?.match(/^\/missions\/([^/]+)/)?.[1];
  const mission = viewed
    ? data?.missions.find((m) => m.id === decodeURIComponent(viewed))
    : data?.missions.find((m) => ACTIVE.has(m.state));
  if (!mission) return null;
  // Same label as the mission header's state badge (lib/state-meta.ts), same next step as the spine.
  const label = stateMeta(mission.state, mission.missing_evidence).label;

  return (
    // One line, fixed height: a long next step is truncated (full text in the tooltip and on the mission
    // page) rather than wrapping and pushing the page up mid-flow.
    <div className="glass flex h-9 shrink-0 items-center gap-4 border-t border-line px-4 py-1 text-xs">
      <span className="shrink-0 whitespace-nowrap">
        <AgentActivityIndicator label={label} />
      </span>
      <Link href={`/missions/${mission.id}`} className="mono shrink-0 whitespace-nowrap text-ink-mut hover:text-ink">
        {mission.id}
      </Link>
      <span className="text-ink-faint">·</span>
      <span className="min-w-0 truncate text-ink-mut" title={mission.next_action}>{mission.next_action}</span>
      <div className="ml-auto flex min-w-48 shrink-0 items-center gap-2">
        <span
          className="whitespace-nowrap text-ink-mut"
          title={
            mission.reopened_count > 0 && mission.state !== "VERIFIED_RECOVERY"
              ? "Progress restarted at the verification stage when the incident reopened; the new window counts from zero."
              : "Stage progress, not a probability."
          }
        >
          {mission.reopened_count > 0 && mission.state !== "VERIFIED_RECOVERY" ? "progress · reset on reopen" : "progress"}
        </span>
        <div className="w-28 shrink-0">
          <ProgressBar value={mission.recovery_progress} tone={mission.state === "VERIFIED_RECOVERY" ? "verified" : "agent"} />
        </div>
        <span className="mono text-ink-mut">{mission.recovery_progress}%</span>
      </div>
    </div>
  );
}
