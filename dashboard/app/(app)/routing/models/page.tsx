import type { Metadata } from "next";
import { GroupTable, LoadError, PageHead, RangeTabs } from "@/components/ui";
import { requireUser, scopeOf } from "@/lib/auth";
import { WINDOWS } from "@/lib/filters";
import { circuitLabel, getCircuits, type Circuits } from "@/lib/health";
import { getDashboard } from "@/lib/queries";

export const metadata: Metadata = { title: "Models" };
export const dynamic = "force-dynamic";

export default async function ModelsPage({ searchParams }: { searchParams: Promise<{ hours?: string }> }) {
  const user = await requireUser();
  const { hours } = await searchParams;
  const h = WINDOWS.some((w) => w.h === Number(hours)) ? Number(hours) : 24;
  let data;
  try {
    data = await getDashboard(h, scopeOf(user));
  } catch (e) {
    return (
      <>
        <PageHead title="Models" />
        <LoadError title="Can't reach the gateway" error={e} />
      </>
    );
  }
  let circuits: Circuits | null = null;
  try {
    circuits = await getCircuits();
  } catch {
    circuits = null; // an older gateway without the endpoint: leave the panel out
  }
  return (
    <>
      <PageHead title="Models" sub="How each model performed on the traffic the router sent it.">
        <RangeTabs path="/routing/models" hours={h} />
      </PageHead>
      <GroupTable title="By model" rows={data.byModel} keyLabel="Model" />
      {circuits && <CircuitPanel c={circuits} />}
    </>
  );
}

function CircuitPanel({ c }: { c: Circuits }) {
  const rows = [
    ...Object.entries(c.providers).map(([name, v]) => ({ name, kind: "provider", ...v })),
    ...Object.entries(c.models).map(([name, v]) => ({ name, kind: "model", ...v })),
  ];
  const bad = rows.filter((r) => r.state !== "closed");
  return (
    <section className="card" style={{ marginTop: 16 }}>
      <h3 style={{ margin: "0 0 4px" }}>Circuit breakers</h3>
      <p className="muted" style={{ margin: "0 0 8px" }}>
        {bad.length === 0 ? `All ${rows.length} circuits closed.` : `${bad.length} not closed. Open circuits are skipped by the router; a probe, not a user request, decides when they close.`} This instance only.
      </p>
      {bad.length > 0 && (
        <table>
          <thead><tr><th>Name</th><th>Kind</th><th>State</th><th>Why</th><th>Last probe</th></tr></thead>
          <tbody>
            {bad.map((r) => (
              <tr key={`${r.kind}/${r.name}`}>
                <td><code>{r.name}</code></td>
                <td>{r.kind}</td>
                <td className="bad">{circuitLabel(r)}</td>
                <td className="muted">{r.reason || "-"}</td>
                <td className="muted">{r.last_probe_ago_s === null ? "none yet" : `${r.last_probe_ok ? "ok" : "failed"}, ${Math.round(r.last_probe_ago_s)}s ago`}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}
