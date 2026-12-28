import type { Metadata } from "next";
import { LoadError, PageHead, RangeTabs } from "@/components/ui";
import { requireUser, scopeOf } from "@/lib/auth";
import { WINDOWS } from "@/lib/filters";
import { getKeyUsage } from "@/lib/evaluation";
import { ago, int, ms, pct, usd } from "@/lib/format";

export const metadata: Metadata = { title: "Usage by key" };
export const dynamic = "force-dynamic";

export default async function UsagePage({ searchParams }: { searchParams: Promise<{ hours?: string }> }) {
  const user = await requireUser();
  const { hours } = await searchParams;
  const h = WINDOWS.some((w) => w.h === Number(hours)) ? Number(hours) : 24;
  let rows;
  try {
    rows = await getKeyUsage(h, scopeOf(user).userId);
  } catch (e) {
    return (
      <>
        <PageHead title="Usage by key" />
        <LoadError title="Can't reach the gateway" error={e} />
      </>
    );
  }
  const perMin = (n: number, limit: number | null) => (limit ? n / (h * 60) / limit : null);
  return (
    <>
      <PageHead title="Usage by key" sub="Requests, errors and cost for each API key. Keys with no calls in the window can usually be revoked.">
        <RangeTabs path="/access/usage" hours={h} />
      </PageHead>
      <section className="tablewrap">
        <table>
          <thead>
            <tr>
              <th>Key</th><th>Status</th><th className="n">Requests</th><th className="n">Errors</th><th className="n">p95</th>
              <th className="n">Tokens</th><th className="n">Cost</th><th className="n">Shadow cost</th><th className="n">Avg of limit</th><th>Last used</th>
            </tr>
          </thead>
          <tbody>
            {rows.length === 0 ? (
              <tr><td colSpan={10} className="muted">No API keys yet.</td></tr>
            ) : (
              rows.map((k) => {
                const used = perMin(k.requests, k.rate_limit_per_min);
                return (
                  <tr key={k.id}>
                    <td>{k.name} <code>{k.key_prefix}…</code></td>
                    <td><span className={`pill ${k.status === "active" ? "ok" : "mute"}`}>{k.status}</span></td>
                    <td className="n">{int(k.requests)}</td>
                    <td className={`n ${k.errors ? "bad" : ""}`}>{k.requests ? pct(k.errors / k.requests) : "–"}</td>
                    <td className="n">{ms(k.p95)}</td>
                    <td className="n">{int(k.tokens)}</td>
                    <td className="n">{usd(k.cost)}</td>
                    <td className="n">{usd(k.shadow)}</td>
                    <td className="n">{used === null ? "–" : pct(used)}</td>
                    <td>{k.last_used_at ? ago(k.last_used_at) : <span className="muted">never</span>}</td>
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
