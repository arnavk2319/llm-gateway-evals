import type { Metadata } from "next";
import { Kpi, LoadError, PageHead } from "@/components/ui";
import { RunNow } from "@/components/RunNow";
import { requireUser } from "@/lib/auth";
import { fmtCell, getQuality, getStatus } from "@/lib/evaluation";
import { ago, int, usd } from "@/lib/format";

export const metadata: Metadata = { title: "Quality scores" };
export const dynamic = "force-dynamic";

export default async function QualityPage() {
  const user = await requireUser();
  let q, st;
  try {
    [q, st] = await Promise.all([getQuality(), getStatus()]);
  } catch (e) {
    return (
      <>
        <PageHead title="Quality scores" />
        <LoadError title="Can't reach the gateway" error={e} />
      </>
    );
  }
  if (!q.ok) {
    return (
      <>
        <PageHead title="Quality scores" />
        <div className="empty">The evaluation control plane is not running on this gateway ({q.message}).</div>
      </>
    );
  }
  const report = q.data;
  const status = st.ok ? st.data : null;
  const last = status?.runs[0];
  const mon = status?.selfMonitor;

  return (
    <>
      <PageHead
        title="Quality scores"
        sub={`How good each model's answers are, measured on a fixed golden set and on sampled real traffic. Cells with fewer than ${report.minSamples} scores are shown but never used to change a policy.`}
      >
        {user.role === "admin" ? <RunNow running={Boolean(status?.running)} /> : null}
      </PageHead>

      <div className="kpis">
        <Kpi label="Golden set" value={report.datasetVersion ?? "–"} sub="dataset version" />
        <Kpi label="Last run" value={status?.stale ? "stale" : last ? last.status : "never"} sub={status?.stale ? (status.last_success_at ? `last success ${ago(status.last_success_at)}; expected every ${status.stale_after_h}h or less` : "no run has completed yet") : last ? `${ago(last.started_at)} · ${last.trigger}` : "no runs yet"} tone={status?.stale || last?.status === "failed" ? "bad" : undefined} />
        <Kpi
          label="Own-call cost"
          value={mon?.internal_cost_share === null || mon?.internal_cost_share === undefined ? "–" : mon.internal_cost_share >= 1 ? `${mon.internal_cost_share.toFixed(1)}×` : `${(mon.internal_cost_share * 100).toFixed(1)}%`}
          sub={mon ? `${usd(mon.internal_shadow_cost_usd)} vs ${usd(mon.external_shadow_cost_usd)} customer, 24h` : "judges and golden runs"}
        />
      </div>

      <section className="tablewrap">
        <div className="panel-title">
          <h2>Golden set</h2>
          <span className="note">Pass rate on tasks with known answers. Held-out items are never used to tune a policy.</span>
        </div>
        <table>
          <thead>
            <tr><th>Task</th><th>Model</th><th className="n">Items run</th><th className="n">Pass rate (95% interval)</th><th className="n">Held-out</th></tr>
          </thead>
          <tbody>
            {report.golden.length === 0 ? (
              <tr><td colSpan={5} className="muted">No golden runs yet. A run scores every available model on the golden set.</td></tr>
            ) : (
              report.golden.map((r) => (
                <tr key={`${r.task}/${r.model}`}>
                  <td>{r.task}</td>
                  <td><code>{r.model}</code></td>
                  <td className="n">{int(r.all.n)}</td>
                  <td className="n">{fmtCell(r.all)} {r.all.sufficient ? null : <span className="pill mute">few samples</span>}</td>
                  <td className="n">{fmtCell(r.heldout)}</td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </section>

      <section className="tablewrap">
        <div className="panel-title">
          <h2>Sampled traffic</h2>
          <span className="note">From users who opted in. Judge scores count only once the judge agrees with human labels.</span>
        </div>
        <table>
          <thead>
            <tr><th>Task</th><th>Model</th><th>Scored by</th><th className="n">Scores</th><th className="n">Mean (95% interval)</th><th>Trust</th></tr>
          </thead>
          <tbody>
            {report.traffic.length === 0 ? (
              <tr><td colSpan={6} className="muted">No sampled traffic scored yet. Turn on content sampling in Account and set GATEWAY_CAPTURE_CONTENT_RATE.</td></tr>
            ) : (
              report.traffic.map((r) => (
                <tr key={`${r.task}/${r.model}/${r.evaluator}/${r.version}`}>
                  <td>{r.task}</td>
                  <td><code>{r.model}</code></td>
                  <td><code>{r.evaluator}</code> <span className="muted">{r.version}</span></td>
                  <td className="n">{int(r.n)}</td>
                  <td className="n">{fmtCell(r)}</td>
                  <td>{r.trusted === null ? <span className="pill ok">rule-based</span> : r.trusted ? <span className="pill ok">calibrated</span> : <span className="pill warn">not calibrated</span>}</td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </section>

      <section className="tablewrap">
        <div className="panel-title">
          <h2>Judge calibration</h2>
          <span className="note">Agreement with human labels (weighted kappa, floor {report.kappaFloor}) and whether scores just follow reply length.</span>
        </div>
        <table>
          <thead>
            <tr><th>Judge</th><th>Rubric</th><th className="n">Labels</th><th className="n">Kappa</th><th className="n">Spearman</th><th className="n">Length correlation</th></tr>
          </thead>
          <tbody>
            {report.calibration.length === 0 && report.lengthBias.length === 0 ? (
              <tr><td colSpan={6} className="muted">No human labels yet. Label a few judged calls under Admin to calibrate a judge.</td></tr>
            ) : (
              [...new Set([...report.calibration.map((c) => c.evaluator), ...report.lengthBias.map((l) => l.evaluator)])].map((ev) => {
                const c = report.calibration.find((x) => x.evaluator === ev);
                const l = report.lengthBias.find((x) => x.evaluator === ev);
                return (
                  <tr key={ev}>
                    <td><code>{ev}</code></td>
                    <td>{c?.version ?? "–"}</td>
                    <td className="n">{c ? int(c.n) : 0}</td>
                    <td className={`n ${c?.kappa !== null && c?.kappa !== undefined && c.kappa < report.kappaFloor ? "bad" : ""}`}>{c?.kappa?.toFixed(2) ?? "–"}</td>
                    <td className="n">{c?.spearman?.toFixed(2) ?? "–"}</td>
                    <td className="n">{l?.correlation?.toFixed(2) ?? "–"}</td>
                  </tr>
                );
              })
            )}
          </tbody>
        </table>
      </section>
    </>
  );
}
