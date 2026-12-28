import type { Metadata } from "next";
import { Kpi, LoadError, PageHead } from "@/components/ui";
import { auditSummary, getRegret } from "@/lib/evaluation";
import { ago, int, pct, usd } from "@/lib/format";

export const metadata: Metadata = { title: "Cost regret" };
export const dynamic = "force-dynamic";

const VERDICTS: Record<string, string> = {
  ok: "Fine",
  overkill: "Overkill: a cheaper model was as good",
  underpowered: "Underpowered: a better model was available",
  wrong_capability: "Model lacked a needed capability",
};

export default async function RegretPage() {
  let r;
  try {
    r = await getRegret();
  } catch (e) {
    return (
      <>
        <PageHead title="Cost regret" />
        <LoadError title="Can't reach the gateway" error={e} />
      </>
    );
  }
  if (!r.ok) {
    return (
      <>
        <PageHead title="Cost regret" />
        <div className="empty">The evaluation control plane is not running on this gateway ({r.message}).</div>
      </>
    );
  }
  const { regret, audit } = r.data;
  const a = auditSummary(audit);
  const rows = regret?.rows ?? [];

  return (
    <>
      <PageHead
        title="Cost regret"
        sub="Where the router paid more than it needed to: spend minus what the cheapest model that met the quality bar would have cost for the same tokens. Costs are at list price."
      />
      <div className="kpis">
        <Kpi label="Spent" value={regret ? usd(regret.total_spent_usd) : "–"} sub={regret ? `last ${regret.window_days} days` : "no analysis yet"} />
        <Kpi label="Regret" value={regret ? usd(regret.total_regret_usd) : "–"} sub={regret && regret.total_spent_usd > 0 ? `${pct(regret.total_regret_usd / regret.total_spent_usd)} of spend` : undefined} />
        <Kpi label="Decisions fine" value={a.okShare === null ? "–" : pct(a.okShare)} sub={`${int(a.total)} audited, 7 days`} />
      </div>
      {regret ? <p className="muted">Computed {ago(regret.computed_at)}. Needs golden-set results for the models involved; rows without enough data show a dash.</p> : null}

      <section className="tablewrap">
        <div className="panel-title"><h2>By task and model</h2></div>
        <table>
          <thead>
            <tr><th>Task</th><th>Model</th><th className="n">Calls</th><th className="n">Spent</th><th className="n">Quality</th><th>Cheaper alternative</th><th className="n">Regret</th></tr>
          </thead>
          <tbody>
            {rows.length === 0 ? (
              <tr><td colSpan={7} className="muted">Nothing to show yet. Run the golden set and send some traffic.</td></tr>
            ) : (
              rows.map((x) => (
                <tr key={`${x.task_type}/${x.model}`}>
                  <td>{x.task_type}</td>
                  <td><code>{x.model}</code></td>
                  <td className="n">{int(x.calls)}</td>
                  <td className="n">{usd(x.spent_usd)}</td>
                  <td className="n">{x.quality === null ? "–" : x.quality.toFixed(2)}</td>
                  <td>{x.alternative ? <code>{x.alternative}</code> : "–"}</td>
                  <td className={`n ${x.regret_usd ? "warn" : ""}`}>{x.regret_usd === null ? "–" : usd(x.regret_usd)}</td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </section>

      <section className="tablewrap">
        <div className="panel-title"><h2>Route audit</h2><span className="note">Each routing decision checked against measured quality. Decisions without enough data are not counted as fine.</span></div>
        <table>
          <thead><tr><th>Task</th><th>Verdict</th><th className="n">Decisions</th></tr></thead>
          <tbody>
            {audit.length === 0 ? (
              <tr><td colSpan={3} className="muted">No audited decisions yet.</td></tr>
            ) : (
              audit.map((x) => (
                <tr key={`${x.task_type}/${x.verdict}`}>
                  <td>{x.task_type ?? "–"}</td>
                  <td>{VERDICTS[x.verdict] ?? x.verdict}</td>
                  <td className="n">{int(x.n)}</td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </section>
    </>
  );
}
