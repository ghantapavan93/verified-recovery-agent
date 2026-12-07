import { type Query, QueryClient } from "@tanstack/react-query";
import { describe, expect, it } from "vitest";
import { keepAcrossRoles } from "@/lib/hooks";
import { dropCachedFor } from "@/lib/role";

const prev = (queryKey: unknown[]) => ({ queryKey }) as unknown as Query<string, Error, string, readonly unknown[]>;

describe("keepAcrossRoles", () => {
  it("keeps the same resource on screen while it refetches under another role", () => {
    const keep = keepAcrossRoles(["mission", "INC-7731", "a.lang"]);
    expect(keep("data", prev(["mission", "INC-7731", "s.vega"]))).toBe("data");
  });

  it("never carries data across resources", () => {
    const keep = keepAcrossRoles(["mission", "INC-7731", "a.lang"]);
    expect(keep("data", prev(["mission", "INC-2841", "s.vega"]))).toBeUndefined();
    expect(keep("data", prev(["contract", "INC-7731", "s.vega"]))).toBeUndefined();
    expect(keep(undefined, prev(["mission", "INC-7731", "s.vega"]))).toBeUndefined();
  });
});

describe("dropCachedFor", () => {
  it("drops only the switched-to role's cache, so its outdated snapshot is never rendered", () => {
    const qc = new QueryClient();
    qc.setQueryData(["missions", "s.vega"], "before the release");
    qc.setQueryData(["mission", "INC-7731", "s.vega"], "before the release");
    qc.setQueryData(["missions", "q.idris"], "after the release");
    qc.setQueryData(["knowledge"], "shared");
    dropCachedFor(qc, "s.vega");
    expect(qc.getQueryData(["missions", "s.vega"])).toBeUndefined();
    expect(qc.getQueryData(["mission", "INC-7731", "s.vega"])).toBeUndefined();
    expect(qc.getQueryData(["missions", "q.idris"])).toBe("after the release");
    expect(qc.getQueryData(["knowledge"])).toBe("shared");
  });
});
