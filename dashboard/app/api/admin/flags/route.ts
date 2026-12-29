import { noStore } from "@/lib/auth";
import { adminGuard, fail } from "@/lib/adminRoute";
import { GatewayError } from "@/lib/gateway";
import { parsePatch, setFlags } from "@/lib/flags";

export const dynamic = "force-dynamic";

/** Admin only: change the gateway's runtime kill switches. The gateway records who did it. */
export async function PUT(req: Request) {
  const denied = await adminGuard(req, true);
  if (denied) return denied;
  const parsed = parsePatch(await req.json().catch(() => null));
  if (!parsed.ok) return fail(parsed.error, 400);
  try {
    return Response.json(await setFlags(parsed.patch), { headers: noStore });
  } catch (e) {
    if (e instanceof GatewayError && e.status === 422) return fail(e.message, 422);
    return fail("gateway unreachable", 502);
  }
}
