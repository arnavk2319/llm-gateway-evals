import type { Metadata } from "next";
import { LoadError, PageHead } from "@/components/ui";
import { requireAdmin } from "@/lib/auth";
import { getLabelQueue } from "@/lib/evaluation";

export const metadata: Metadata = { title: "Judge labels" };
export const dynamic = "force-dynamic";

const NOTICES: Record<string, string> = {
  saved: "Label saved.",
  invalid: "Pick a score from 1 to 5.",
  failed: "Could not save the label.",
};

const show = (c: unknown) => (typeof c === "string" ? c : JSON.stringify(c));

export default async function LabelsPage({ searchParams }: { searchParams: Promise<{ notice?: string }> }) {
  await requireAdmin();
  const { notice } = await searchParams;
  let queue;
  try {
    queue = await getLabelQueue(5);
  } catch (e) {
    return (
      <>
        <PageHead title="Judge labels" />
        <LoadError title="Can't load the label queue" error={e} />
      </>
    );
  }
  return (
    <>
      <PageHead
        title="Judge labels"
        sub="Score a few sampled replies yourself (1 wrong, 5 fully correct). Agreement with the automatic judge decides whether its scores may be used to change routing. Only calls from users who opted in appear here."
      />
      {notice && NOTICES[notice] ? <p role="status" className="pill ok" style={{ height: "auto", padding: "8px 12px" }}>{NOTICES[notice]}</p> : null}
      {queue.length === 0 ? <div className="empty">Nothing to label right now. Judged calls from opted-in users show up here.</div> : null}
      {queue.map((item) => (
        <section className="card" key={item.span_id}>
          <p className="muted" style={{ marginTop: 0 }}>
            {item.task_type ?? "unclassified"} · answered by <code>{item.model}</code> · hidden judge score not shown to avoid anchoring
          </p>
          {item.messages.map((m, i) => (
            <p key={i} style={{ margin: "4px 0", whiteSpace: "pre-wrap" }}><strong>{m.role}:</strong> {show(m.content)}</p>
          ))}
          <p style={{ whiteSpace: "pre-wrap" }}><strong>Reply:</strong> {item.reply ?? show(item.tool_calls)}</p>
          <form method="post" action="/api/admin/evaluation/label" className="stack" style={{ display: "flex", gap: 8, alignItems: "center" }}>
            <input type="hidden" name="spanId" value={item.span_id} />
            <input type="hidden" name="taskType" value={item.task_type ?? "chat"} />
            {[1, 2, 3, 4, 5].map((n) => (
              <button key={n} type="submit" name="score" value={n} className="btn">{n}</button>
            ))}
          </form>
        </section>
      ))}
    </>
  );
}
