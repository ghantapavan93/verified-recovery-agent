import { ListTodo } from "lucide-react";

// What this prototype would need before it ran against a real line. Each item names a gap that exists in
// the code today; docs/KNOWN_LIMITATIONS.md has the detail.
const STEPS: { title: string; items: string[] }[] = [
  {
    title: "Connect to a real line",
    items: [
      "Implement MesApiPort (app/adapters/mes_api.py) against an authorized MES API. It raises NotConfigured today.",
      "Post telemetry from an edge gateway as the integration principal, with signed samples. Then turn demo mode off so generated cycles stop.",
      "Resolve technicians and spare parts from the contract or a CMMS port instead of the seeded names in recovery_service.py.",
    ],
  },
  {
    title: "Make it safe to deploy",
    items: [
      "Replace the X-VRA-User header with an OIDC or SAML identity provider and short-lived tokens.",
      "Add database migrations; tables are created with create_all and a schema change needs a reset.",
      "Run the outbox relay and the verification-window timer as a separate worker instead of in-process.",
      "Move rate limits to a shared store and load the audit signing key from a secrets manager.",
    ],
  },
  {
    title: "Measure before claiming more",
    items: [
      "Calibrate thresholds and the stable-cycle count on recorded post-repair data from a real machine.",
      "Evaluate diagnosis quality with a configured model; today only its fallback path has been exercised.",
      "Make mypy clean and add it to CI.",
    ],
  },
];

export default function NextStepsPage() {
  return (
    <div className="mx-auto max-w-3xl px-6 py-7">
      <div className="flex items-center gap-2">
        <ListTodo className="h-5 w-5 text-agent" aria-hidden />
        <h1 className="text-2xl font-semibold tracking-tight text-ink-hi">Next steps</h1>
      </div>
      <p className="mt-1 text-sm text-ink-mut">
        This is a prototype on synthetic data. These are the known gaps between it and a system that could run
        on a real line, in rough order. None of them is built.
      </p>
      <div className="mt-6 space-y-4">
        {STEPS.map((group) => (
          <section key={group.title} className="rounded-lg border border-line bg-surface-1 p-4">
            <h2 className="text-sm font-semibold text-ink-hi">{group.title}</h2>
            <ul className="mt-2 list-disc space-y-1.5 pl-5 text-sm text-ink">
              {group.items.map((item) => <li key={item}>{item}</li>)}
            </ul>
          </section>
        ))}
      </div>
    </div>
  );
}
