import { currentUser, noStore, sameOrigin } from "@/lib/auth";
import { getStatus, startRun } from "@/lib/evaluation";

export const dynamic = "force-dynamic";

async function admin() {
  const user = await currentUser();
  if (!user) return Response.json({ error: "unauthorized" }, { status: 401, headers: noStore });
  if (user.role !== "admin") return Response.json({ error: "forbidden" }, { status: 403, headers: noStore });
  return null;
}

/** Admin only: start a control-plane run now. */
export async function POST(req: Request) {
  if (!sameOrigin(req)) return Response.json({ error: "bad request" }, { status: 400, headers: noStore });
  const denied = await admin();
  if (denied) return denied;
  const r = await startRun().catch(() => null);
  if (!r) return Response.json({ error: "gateway unreachable" }, { status: 502, headers: noStore });
  return Response.json(r.ok ? r.data : { error: r.message }, { status: r.ok ? 202 : r.status, headers: noStore });
}

/** Admin only: is a run in progress? */
export async function GET() {
  const denied = await admin();
  if (denied) return denied;
  const s = await getStatus().catch(() => null);
  return Response.json({ running: s?.ok ? s.data.running : false }, { headers: noStore });
}
