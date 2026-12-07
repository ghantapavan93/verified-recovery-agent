"use client";

import { BackendStatusProvider } from "@/lib/backend-status";
import { QueryProvider } from "@/lib/query";
import { RoleProvider } from "@/lib/role";

export function Providers({ children }: { children: React.ReactNode }) {
  return (
    // The query client wraps the role provider so a role switch can drop that role's outdated cache first.
    <QueryProvider>
      <RoleProvider>
        <BackendStatusProvider>{children}</BackendStatusProvider>
      </RoleProvider>
    </QueryProvider>
  );
}
