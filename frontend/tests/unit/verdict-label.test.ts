import { describe, expect, it } from "vitest";
import { verdictLabel } from "@/components/contract/contract-panel";

describe("verdictLabel", () => {
  it("does not call a recovery verified before the workflow closes it", () => {
    expect(verdictLabel("verified", "active")).toBe("conditions met · not closed yet");
  });

  it("shows verified once the incident has closed the contract", () => {
    expect(verdictLabel("verified", "fulfilled")).toBe("verified");
  });

  it("passes other verdicts through unchanged", () => {
    expect(verdictLabel("monitoring", "active")).toBe("monitoring");
    expect(verdictLabel("failed", "active")).toBe("failed");
  });
});
