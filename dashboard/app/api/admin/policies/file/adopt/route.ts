import { NextResponse } from "next/server";
import { currentUser, sameOrigin } from "@/lib/auth";
import { adoptPolicyFile } from "@/lib/policies";

export const dynamic = "force-dynamic";

/** Admin only: publish the policy file that shipped with this deploy as the new active version. */
export async function POST(req: Request) {
  if (!sameOrigin(req)) return new Response("cross-site request refused", { status: 403 });
  const user = await currentUser();
  if (!user) return NextResponse.redirect(new URL("/login?next=%2Frouting%2Fpolicy", req.url), 303);
  if (user.role !== "admin") return new Response("forbidden", { status: 403 });
  const back = (notice: string) => NextResponse.redirect(new URL(`/routing/policy?notice=${encodeURIComponent(notice)}`, req.url), 303);
  const r = await adoptPolicyFile(user.email).catch(() => null);
  if (!r) return back("unreachable");
  return back(r.ok ? "adopt-ok" : `refused:${r.message}`);
}
