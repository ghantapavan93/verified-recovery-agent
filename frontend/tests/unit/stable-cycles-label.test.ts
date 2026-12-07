import { describe, expect, it } from "vitest";
import { stableCyclesLabel } from "@/lib/utils";

describe("stableCyclesLabel", () => {
  it("shows progress while the window runs", () => {
    expect(stableCyclesLabel(16, 30)).toBe("16/30");
    expect(stableCyclesLabel(30, 30)).toBe("30/30");
  });

  it("never shows more stable cycles than required as a fraction", () => {
    // The closing cycle after the quality release is counted too; "31/30" read as a contradiction.
    expect(stableCyclesLabel(31, 30)).toBe("30 required · 31 counted");
  });
});
