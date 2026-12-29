import type { Metadata } from "next";
import { LoadError, PageHead } from "@/components/ui";
import { requireAdmin } from "@/lib/auth";
import { actionsFor, getProposals, stageLabel, type Proposal, type Rollout, type ShadowCalls } from "@/lib/evaluation";
import { ago, pct } from "@/lib/format";

export const metadata: Metadata = { title: "Policy proposals" };
export const dynamic = "force-dynamic";

const NOTICES: Record<string, string> = {
  "approve-ok": "Approved. The proposal is now in shadow: it is replayed on live traffic but serves nobody yet.",
  "reject-ok": "Rejected.",
  "promote-ok": "Promoted. It is now the active policy.",
  "rollback-ok": "Rolled back. Everyone is on the active policy again.",
  invalid: "That request was not valid.",
  unreachable: "The gateway could not be reached.",
};
const TONE: Record<string, string> = { ready: "ok", approved: "ok", rejected: "bad", rolled_back: "bad", promoted: "ok", needs_data: "warn" };

function Actions({ version, actions }: { version: number; actions: string[] }) {
  if (actions.length === 0) return null;
  return (
    <form method="post" action="/api/admin/evaluation/proposals" style={{ display: "flex", gap: 8, marginTop: 10 }}>
      <input type="hidden" name="version" value={version} />
      {actions.map((a) => (
        <button key={a} type="submit" name="action" value={a} className="btn">
          {a.charAt(0).toUpperCase() + a.slice(1)}
        </button>
      ))}
    </form>
  );
}

function ShadowLine({ s }: { s?: ShadowCalls | null }) {
  if (!s) return <p className="muted" style={{ margin: "4px 0" }}>Shadow calls: off.</p>;
  if (s.scored === 0) return <p className="muted" style={{ margin: "4px 0" }}>Shadow calls: no captured requests could be re-run yet ({s.candidates} eligible).</p>;
  const ci = s.delta_ci ? ` (95% ${signed(s.delta_ci[0])} to ${signed(s.delta_ci[1])})` : "";
  const check = s.agrees === null ? "" : s.agrees ? " · agrees with the golden-set estimate" : " · disagrees with the golden-set estimate";
  return (
    <p className="muted" style={{ margin: "4px 0" }}>
      Shadow calls: {s.scored} real calls on changed decisions, quality change {s.delta === null ? "–" : signed(s.delta)}{ci}{check}
    </p>
  );
}

const signed = (x: number) => `${x >= 0 ? "+" : "−"}${Math.abs(x).toFixed(3)}`;

function Details({ p }: { p: Proposal }) {
  return (
    <>
      <p className="muted" style={{ margin: "8px 0 4px" }}>
        {p.replay.n} requests replayed
        {p.replay.savings !== null ? ` · saves ${pct(p.replay.savings)}` : ""}
        {p.replay.retention !== null ? ` · keeps ${pct(p.replay.retention)} of quality` : ""}
        {` · ${pct(p.replay.changed_share)} routed differently`}
      </p>
      <ShadowLine s={p.shadow_calls} />
      <ul style={{ margin: "4px 0", paddingLeft: 18 }}>
        {p.gates.map((g) => (
          <li key={g.name} className={g.passed === false ? "bad" : g.passed === null ? "warn" : ""}>
            {g.passed ? "✓" : g.passed === false ? "✗" : "?"} {g.detail}
          </li>
        ))}
      </ul>
      <details>
        <summary>{p.changes.length} changes</summary>
        <table>
          <tbody>
            {p.changes.map((c) => (
              <tr key={`${c.kind}/${c.target}`}>
                <td><code>{c.kind}</code></td>
                <td><code>{c.target}</code></td>
                <td className="n">{c.old ?? "–"} → {c.new}</td>
                <td className="muted">{c.reason}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </details>
    </>
  );
}

function RolloutCard({ r, proposal }: { r: Rollout; proposal?: Proposal }) {
  return (
    <section className="card">
      <span className="pill warn">{stageLabel(r)}</span>
      <p style={{ margin: "10px 0 0", fontSize: 18, fontFamily: "var(--font-display)", fontWeight: 600 }}>Version {r.version}</p>
      <p className="muted" style={{ margin: "2px 0 0" }}>
        Replacing version {r.baseline_version ?? "–"} · stage began {ago(r.stage_started)}.{" "}
        {r.stage === "shadow" ? "Replaying live traffic; nobody is served by it yet." : r.stage === "canary" ? "Guards on errors, latency and quality can roll it back automatically." : "The canary was clean."}
      </p>
      {proposal ? <Details p={proposal} /> : null}
      <Actions version={r.version} actions={actionsFor({ status: r.stage, rollout: r, version: r.version })} />
    </section>
  );
}

export default async function ProposalsPage({ searchParams }: { searchParams: Promise<{ notice?: string }> }) {
  await requireAdmin();
  const { notice } = await searchParams;
  let res;
  try {
    res = await getProposals();
  } catch (e) {
    return (
      <>
        <PageHead title="Policy proposals" />
        <LoadError title="Can't reach the gateway" error={e} />
      </>
    );
  }
  if (!res.ok) {
    return (
      <>
        <PageHead title="Policy proposals" />
        <div className="empty">The control plane is not running on this gateway ({res.message}).</div>
      </>
    );
  }
  const { proposals, rollout, events } = res.data;
  const msg = notice ? (notice.startsWith("refused:") ? notice.slice(8) : NOTICES[notice]) : undefined;
  const pending = proposals.filter((p) => p.pending && p.version !== null);
  const history = proposals.filter((p) => !p.pending);

  return (
    <>
      <PageHead
        title="Policy proposals"
        sub="The control plane proposes routing changes from measured quality and replays them on real traffic. Nothing reaches users without your approval to start, a shadow stage, and a guarded canary."
      />
      {msg ? <p role="status" className="pill ok" style={{ height: "auto", padding: "8px 12px", whiteSpace: "normal" }}>{msg}</p> : null}

      {rollout ? <RolloutCard r={rollout} proposal={proposals.find((p) => p.version === rollout.version)} /> : null}

      {pending.map((p) => (
        <section className="card" key={p.version}>
          <span className="pill ok">Ready for approval</span>
          <p style={{ margin: "10px 0 0", fontSize: 18, fontFamily: "var(--font-display)", fontWeight: 600 }}>Version {p.version}</p>
          <p className="muted" style={{ margin: "2px 0 0" }}>Proposed {ago(p.at)} against version {p.base_version}</p>
          <Details p={p} />
          <Actions version={p.version as number} actions={actionsFor({ status: "draft", pending: true, rollout, version: p.version as number })} />
        </section>
      ))}

      {!rollout && pending.length === 0 ? <div className="empty">No proposal is waiting. The control plane looks for one after each golden-set cycle once there is enough data.</div> : null}

      <section className="tablewrap">
        <div className="panel-title"><h2>Earlier proposals</h2><span className="note">Including ones the gates held back, and why.</span></div>
        <table>
          <thead><tr><th>When</th><th>Outcome</th><th className="n">Changes</th><th>Why</th></tr></thead>
          <tbody>
            {history.length === 0 ? (
              <tr><td colSpan={4} className="muted">None yet.</td></tr>
            ) : (
              history.map((p) => (
                <tr key={`${p.at}`}>
                  <td>{ago(p.at)}</td>
                  <td><span className={`pill ${TONE[p.status] ?? "mute"}`}>{p.status.replace("_", " ")}</span></td>
                  <td className="n">{p.changes.length}</td>
                  <td className="muted">{p.gates.filter((g) => g.passed !== true).map((g) => g.detail).join("; ") || "–"}</td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </section>

      <section className="tablewrap">
        <div className="panel-title"><h2>Audit trail</h2></div>
        <table>
          <thead><tr><th>When</th><th>Version</th><th>Event</th><th>By</th><th>Detail</th></tr></thead>
          <tbody>
            {events.length === 0 ? (
              <tr><td colSpan={5} className="muted">No policy changes recorded.</td></tr>
            ) : (
              events.map((e, i) => (
                <tr key={i}>
                  <td>{ago(e.at)}</td>
                  <td>{e.version ?? "–"}</td>
                  <td><code>{e.event}</code></td>
                  <td>{e.by}</td>
                  <td className="muted">{e.detail}</td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </section>
    </>
  );
}
