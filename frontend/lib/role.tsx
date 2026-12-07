"use client";

import { type QueryClient, useQueryClient } from "@tanstack/react-query";
import { createContext, useContext, useEffect, useState } from "react";
import { setApiUser } from "./api";
import type { Role } from "./types";

export const USERS: Record<Role, { username: string; display: string }> = {
  supervisor: { username: "s.vega", display: "S. Vega" },
  technician: { username: "a.lang", display: "A. Lang" },
  quality_engineer: { username: "q.idris", display: "Q. Idris" },
  plant_admin: { username: "p.okoro", display: "P. Okoro" },
};

export const ROLE_LABEL: Record<Role, string> = {
  supervisor: "Supervisor",
  technician: "Technician",
  quality_engineer: "Quality Engineer",
  plant_admin: "Plant Admin",
};

interface RoleCtx {
  role: Role;
  username: string;
  setRole: (r: Role) => void;
}

const Ctx = createContext<RoleCtx | null>(null);

/**
 * Drop every cached query for ``username`` (queries are keyed with the username last).
 *
 * A role's cache dates from the last time that role was active. Actions taken since under another role only
 * marked it stale, and a stale entry is still rendered while it refetches, so switching back showed the
 * incident as it was before those actions (a released quality gate read "Insufficient evidence" again).
 * With the entries gone, the page keeps the current role's data on screen until the refetch lands.
 */
export function dropCachedFor(qc: QueryClient, username: string) {
  qc.removeQueries({ predicate: (q) => q.queryKey[q.queryKey.length - 1] === username });
}

export function RoleProvider({ children }: { children: React.ReactNode }) {
  const qc = useQueryClient();
  const [role, setRoleState] = useState<Role>("supervisor");

  useEffect(() => {
    const stored = (typeof window !== "undefined" && localStorage.getItem("vra-role")) as Role | null;
    if (stored && USERS[stored]) {
      setRoleState(stored);
      setApiUser(USERS[stored].username);
    } else {
      setApiUser(USERS.supervisor.username);
    }
  }, []);

  const setRole = (r: Role) => {
    if (r !== role) dropCachedFor(qc, USERS[r].username);
    setRoleState(r);
    setApiUser(USERS[r].username);
    if (typeof window !== "undefined") localStorage.setItem("vra-role", r);
  };

  return <Ctx.Provider value={{ role, username: USERS[role].username, setRole }}>{children}</Ctx.Provider>;
}

export function useRole(): RoleCtx {
  const c = useContext(Ctx);
  if (!c) throw new Error("useRole must be used within RoleProvider");
  return c;
}
