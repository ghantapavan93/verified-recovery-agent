"use client";

import { PlayCircle } from "lucide-react";
import { useMe } from "@/lib/hooks";
import { useShell } from "@/components/shell/shell-context";

// Opens the demo controller. It sits in the top bar, so it never covers a page's own buttons.
export function DemoToggle() {
  const { data: me } = useMe();
  const { demoOpen, setDemoOpen } = useShell();
  if (!me?.demo_mode) return null;
  return (
    <button
      onClick={() => setDemoOpen(!demoOpen)}
      aria-pressed={demoOpen}
      className="inline-flex h-9 items-center gap-1.5 rounded-[10px] border border-brand/40 bg-brand-soft px-2.5 text-xs font-semibold text-brand hover:border-brand/70"
      aria-label={demoOpen ? "Close demo controller" : "Open demo controller"}
    >
      <PlayCircle className="h-3.5 w-3.5" /> Demo
    </button>
  );
}
