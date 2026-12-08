import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { ClosureRiskView } from "@/lib/types";

// With no observed post-repair cycle the backend reports band "insufficient_data" and a null risk. The
// panel used to render a percentage regardless (an outside review found "58%" built from defaults).
let view: ClosureRiskView;

vi.mock("@/lib/hooks", () => ({
  useClosureRisk: () => ({ data: view }),
}));

import { ClosureRiskPanel } from "@/components/mission/closure-risk-panel";

describe("ClosureRiskPanel", () => {
  it("says there is not enough data instead of showing a number before any cycle is observed", () => {
    view = {
      available: true, incident_id: "INC-2841", risk: null, risk_pct: null, band: "insufficient_data",
      observed_cycles: 0, reason: "No post-repair cycle has been observed yet.", factors: [],
    };
    render(<ClosureRiskPanel incidentId="INC-2841" />);
    expect(screen.getByText(/Not enough data yet/)).toBeInTheDocument();
    expect(screen.queryByText(/%/)).not.toBeInTheDocument();
  });

  it("shows the score once cycles are observed, labelled as a heuristic score", () => {
    view = {
      available: true, incident_id: "INC-2841", risk: 0.31, risk_pct: 31, band: "elevated",
      observed_cycles: 4, recommendation: "Elevated relapse risk.", factors: [],
    };
    render(<ClosureRiskPanel incidentId="INC-2841" />);
    expect(screen.getByText("31")).toBeInTheDocument();
    expect(screen.getByText("risk score of 100, not a probability")).toBeInTheDocument();
  });
});
