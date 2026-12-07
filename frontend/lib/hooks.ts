"use client";

import { type Query, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, type EvidenceBody } from "./api";
import { useRole } from "./role";

// Queries are keyed by the active username too, so switching role refetches with the new identity.
// While that refetch runs, keep showing the same resource (same key apart from the username) instead
// of blanking the page. Data is never carried across resources: a different incident id gets nothing.
export function keepAcrossRoles(key: readonly unknown[]) {
  return <T,>(previous: T | undefined, previousQuery: Query<T, Error, T, readonly unknown[]> | undefined) => {
    if (previous === undefined || !previousQuery) return undefined;
    const prevKey = previousQuery.queryKey;
    const sameResource =
      prevKey.length === key.length && prevKey.slice(0, -1).every((part, i) => Object.is(part, key[i]));
    return sameResource ? previous : undefined;
  };
}

export function useMe() {
  const { username } = useRole();
  return useQuery({ queryKey: ["me", username], queryFn: api.me });
}

export function useMissions(refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({ queryKey: ["missions", username], placeholderData: keepAcrossRoles(["missions", username]), queryFn: api.missions, refetchInterval });
}

export function useMission(id: string, refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({ queryKey: ["mission", id, username], placeholderData: keepAcrossRoles(["mission", id, username]), queryFn: () => api.mission(id), refetchInterval });
}

export function useContract(id: string, refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({ queryKey: ["contract", id, username], placeholderData: keepAcrossRoles(["contract", id, username]), queryFn: () => api.contract(id), refetchInterval });
}

export function useEvidence(id: string, refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({ queryKey: ["evidence", id, username], placeholderData: keepAcrossRoles(["evidence", id, username]), queryFn: () => api.evidence(id), refetchInterval });
}

export function useTimeline(id: string, refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({ queryKey: ["timeline", id, username], placeholderData: keepAcrossRoles(["timeline", id, username]), queryFn: () => api.timeline(id), refetchInterval });
}

export function useOutcome(id: string) {
  const { username } = useRole();
  return useQuery({ queryKey: ["outcome", id, username], placeholderData: keepAcrossRoles(["outcome", id, username]), queryFn: () => api.outcome(id) });
}

export function useAudit(id: string) {
  const { username } = useRole();
  return useQuery({ queryKey: ["audit", id, username], placeholderData: keepAcrossRoles(["audit", id, username]), queryFn: () => api.audit(id) });
}

export function useReasoning(id: string, refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({
    queryKey: ["reasoning", id, username], placeholderData: keepAcrossRoles(["reasoning", id, username]),
    queryFn: () => api.reasoning(id),
    refetchInterval,
  });
}

export function useTroubleshoot(params: { fault_code?: string; machine_model?: string; q?: string }) {
  const enabled = Boolean(params.fault_code || params.machine_model || params.q);
  return useQuery({
    queryKey: ["troubleshoot", params],
    queryFn: () => api.troubleshoot(params),
    enabled,
  });
}

export function useForecast(id: string, refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({
    queryKey: ["forecast", id, username], placeholderData: keepAcrossRoles(["forecast", id, username]),
    queryFn: () => api.forecast(id),
    refetchInterval,
  });
}

export function useSignature(id: string, refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({
    queryKey: ["signature", id, username], placeholderData: keepAcrossRoles(["signature", id, username]),
    queryFn: () => api.signature(id),
    refetchInterval,
  });
}

export function useCertificate(id: string, refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({
    queryKey: ["certificate", id, username], placeholderData: keepAcrossRoles(["certificate", id, username]),
    queryFn: () => api.certificate(id),
    refetchInterval,
  });
}

export function useClosureRisk(id: string, refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({
    queryKey: ["closure-risk", id, username], placeholderData: keepAcrossRoles(["closure-risk", id, username]),
    queryFn: () => api.closureRisk(id),
    refetchInterval,
  });
}

export function useDisposition(id: string, refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({
    queryKey: ["disposition", id, username], placeholderData: keepAcrossRoles(["disposition", id, username]),
    queryFn: () => api.disposition(id),
    refetchInterval,
  });
}

export function useOeeRestoration(id: string, refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({
    queryKey: ["oee-restoration", id, username], placeholderData: keepAcrossRoles(["oee-restoration", id, username]),
    queryFn: () => api.oeeRestoration(id),
    refetchInterval,
  });
}

export function useMissionSpine(id: string, refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({
    queryKey: ["mission-spine", id, username], placeholderData: keepAcrossRoles(["mission-spine", id, username]),
    queryFn: () => api.missionSpine(id),
    refetchInterval,
  });
}

export function useReleaseMatrix(id: string, refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({
    queryKey: ["release-matrix", id, username], placeholderData: keepAcrossRoles(["release-matrix", id, username]),
    queryFn: () => api.releaseMatrix(id),
    refetchInterval,
  });
}

export function useEvidencePlan(id: string, refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({
    queryKey: ["evidence-plan", id, username], placeholderData: keepAcrossRoles(["evidence-plan", id, username]),
    queryFn: () => api.evidencePlan(id),
    refetchInterval,
  });
}

export function useShadowScorecard(refetchInterval?: number) {
  return useQuery({
    queryKey: ["shadow-scorecard"],
    queryFn: () => api.shadowScorecard(),
    refetchInterval,
  });
}

export function useComparability(id: string, refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({
    queryKey: ["comparability", id, username], placeholderData: keepAcrossRoles(["comparability", id, username]),
    queryFn: () => api.comparability(id),
    refetchInterval,
  });
}

export function useTwin(id: string, refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({ queryKey: ["twin", id, username], placeholderData: keepAcrossRoles(["twin", id, username]), queryFn: () => api.twin(id), refetchInterval });
}

export function useShiftHandoffPreview(refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({ queryKey: ["handoff-preview", username], placeholderData: keepAcrossRoles(["handoff-preview", username]), queryFn: () => api.shiftHandoffPreview(), refetchInterval });
}

export function useShiftHandoffs(refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({ queryKey: ["handoffs", username], placeholderData: keepAcrossRoles(["handoffs", username]), queryFn: () => api.shiftHandoffs(), refetchInterval });
}

export function useAssets(refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({ queryKey: ["assets", username], placeholderData: keepAcrossRoles(["assets", username]), queryFn: () => api.assets(), refetchInterval });
}

export function usePassport(machineId: string | null, refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({
    queryKey: ["passport", machineId, username], placeholderData: keepAcrossRoles(["passport", machineId, username]),
    queryFn: () => api.passport(machineId as string),
    enabled: !!machineId,
    refetchInterval,
  });
}

export function useRecoveryDebt(id: string, refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({
    queryKey: ["recovery-debt", id, username], placeholderData: keepAcrossRoles(["recovery-debt", id, username]),
    queryFn: () => api.recoveryDebt(id),
    refetchInterval,
  });
}

export function useSensorTrust(id: string, refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({ queryKey: ["sensor-trust", id, username], placeholderData: keepAcrossRoles(["sensor-trust", id, username]), queryFn: () => api.sensorTrust(id), refetchInterval });
}

export function useLotAtRisk(id: string, refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({ queryKey: ["lot-at-risk", id, username], placeholderData: keepAcrossRoles(["lot-at-risk", id, username]), queryFn: () => api.lotAtRisk(id), refetchInterval });
}

export function useOperatorMessages(id: string, refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({ queryKey: ["operator-messages", id, username], placeholderData: keepAcrossRoles(["operator-messages", id, username]), queryFn: () => api.operatorMessages(id), refetchInterval });
}

export function useStakeholderView() {
  const { username } = useRole();
  return useQuery({ queryKey: ["stakeholder", username], placeholderData: keepAcrossRoles(["stakeholder", username]), queryFn: () => api.stakeholderView() });
}

export function useDecision(id: string, refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({
    queryKey: ["decision", id, username], placeholderData: keepAcrossRoles(["decision", id, username]),
    queryFn: () => api.decision(id),
    refetchInterval,
  });
}

export function useReliability(id: string, refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({
    queryKey: ["reliability", id, username], placeholderData: keepAcrossRoles(["reliability", id, username]),
    queryFn: () => api.reliability(id),
    refetchInterval,
  });
}

export function useProvenance(id: string, refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({
    queryKey: ["provenance", id, username], placeholderData: keepAcrossRoles(["provenance", id, username]),
    queryFn: () => api.provenance(id),
    refetchInterval,
  });
}

export function useSensitivity(id: string, refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({
    queryKey: ["sensitivity", id, username], placeholderData: keepAcrossRoles(["sensitivity", id, username]),
    queryFn: () => api.sensitivity(id),
    refetchInterval,
  });
}

export function useAlerts(refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({ queryKey: ["alerts", username], placeholderData: keepAcrossRoles(["alerts", username]), queryFn: api.alerts, refetchInterval });
}

export function useKnowledge(refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({ queryKey: ["knowledge", username], placeholderData: keepAcrossRoles(["knowledge", username]), queryFn: api.knowledge, refetchInterval });
}

export function useReviewKnowledge() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (v: { id: string; decision: string; reason?: string }) =>
      api.reviewKnowledge(v.id, { decision: v.decision, reason: v.reason }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["knowledge"] }),
  });
}

export function useNotifications(refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({ queryKey: ["notifications", username], placeholderData: keepAcrossRoles(["notifications", username]), queryFn: api.notifications, refetchInterval });
}

export function useMarkNotificationRead() {
  const qc = useQueryClient();
  const { username } = useRole();
  return useMutation({
    mutationFn: (id: string) => api.markNotificationRead(id),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["notifications", username] }),
  });
}

export function useDiagnosis(id: string, refetchInterval?: number) {
  const { username } = useRole();
  return useQuery({
    queryKey: ["diagnosis", id, username], placeholderData: keepAcrossRoles(["diagnosis", id, username]),
    queryFn: () => api.diagnosis(id),
    refetchInterval,
  });
}

/** Triage an upstream alert with the agent (creates an incident with a proposed intervention). */
export function useTriageAlert() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (alertId: string) => api.triageAlert(alertId),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["alerts"] });
      qc.invalidateQueries({ queryKey: ["missions"] });
    },
  });
}

/** Mutations that invalidate every view of an incident after a backend state change. */
export function useRecoveryActions(id: string) {
  const qc = useQueryClient();
  const invalidate = () => {
    for (const key of ["missions", "mission", "contract", "evidence", "timeline", "outcome", "audit", "reasoning", "diagnosis", "alerts", "forecast", "signature", "certificate", "closure-risk", "disposition", "comparability", "recovery-debt", "sensor-trust", "lot-at-risk", "operator-messages", "decision", "reliability", "provenance", "sensitivity", "mission-spine", "evidence-plan", "oee-restoration", "release-matrix", "twin"]) {
      qc.invalidateQueries({ queryKey: key === "missions" ? ["missions"] : [key, id] });
    }
  };
  return {
    invalidate,
    draft: useMutation({ mutationFn: () => api.draft(id), onSuccess: invalidate }),
    review: useMutation({ mutationFn: () => api.review(id), onSuccess: invalidate }),
    startMonitoring: useMutation({ mutationFn: () => api.startMonitoring(id), onSuccess: invalidate }),
    advance: useMutation({ mutationFn: (n: number) => api.advance(id, n), onSuccess: invalidate }),
    approveContingency: useMutation({ mutationFn: () => api.approveContingency(id), onSuccess: invalidate }),
    completeContingency: useMutation({ mutationFn: () => api.completeContingency(id), onSuccess: invalidate }),
    acceptDiagnosis: useMutation({ mutationFn: () => api.acceptDiagnosis(id), onSuccess: invalidate }),
    submitEvidence: useMutation({
      mutationFn: (v: { reqId: string; body: EvidenceBody }) => api.submitEvidence(v.reqId, v.body),
      onSuccess: invalidate,
    }),
    decide: useMutation({
      mutationFn: (v: { reqId: string; decision: string; reason?: string }) =>
        api.decide(v.reqId, { decision: v.decision, reason: v.reason }),
      onSuccess: invalidate,
    }),
    grantDebt: useMutation({
      mutationFn: (body: {
        waived_condition_keys: string[];
        reason: string;
        restrictions?: string[];
        expires_in_minutes?: number;
        monitoring_requirement?: string;
        follow_up?: string;
      }) => api.grantRecoveryDebt(id, body),
      onSuccess: invalidate,
    }),
    settleDebt: useMutation({ mutationFn: () => api.settleRecoveryDebt(id), onSuccess: invalidate }),
    // Ask the gateway to publish "verified_recovery" now. The backend refuses unless the evaluator has
    // already verified recovery; the refusal is audited, so the audit views refresh either way.
    requestClosure: useMutation({
      mutationFn: () =>
        api.callTool("publish_recovery_decision", {
          incident_id: id,
          args: { incident_id: id, decision_type: "verified_recovery", summary: "Closure requested by supervisor" },
        }),
      onSettled: invalidate,
    }),
  };
}
