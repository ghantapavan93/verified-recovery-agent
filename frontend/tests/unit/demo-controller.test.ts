import { describe, expect, it } from "vitest";
import { stepForState } from "@/components/demo/demo-controller";

describe("stepForState", () => {
  it("starts a fresh incident at the draft step", () => {
    expect(stepForState("INTERVENTION_RECORDED")).toBe(0);
  });

  it("resumes a drafted contract at the evidence-and-approval step", () => {
    expect(stepForState("RECOVERY_CONTRACT_DRAFTED")).toBe(1);
  });

  it("resumes an approved contract at the monitoring step", () => {
    expect(stepForState("READY_FOR_MONITORING")).toBe(2);
  });

  it("treats a verified incident as finished", () => {
    expect(stepForState("VERIFIED_RECOVERY")).toBe(10);
  });

  it("returns null for states between steps, where only a reset is safe", () => {
    expect(stepForState("MONITORING_RECOVERY")).toBeNull();
    expect(stepForState("INCIDENT_REOPENED")).toBeNull();
    expect(stepForState(null)).toBeNull();
    expect(stepForState(undefined)).toBeNull();
  });
});
