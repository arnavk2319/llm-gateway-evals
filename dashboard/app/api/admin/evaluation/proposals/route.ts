import { NextResponse } from "next/server";
import { currentUser, sameOrigin } from "@/lib/auth";
import { decideProposal, isProposalAction } from "@/lib/evaluation";

export const dynamic = "force-dynamic";

/** Admin only: approve, reject, promote or roll back a policy version, then return to the proposals page. */
export async function POST(req: Request) {
  if (!sameOrigin(req)) return new Response("cross-site request refused", { status: 403 });
  const user = await currentUser();
  if (!user) return NextResponse.redirect(new URL("/login?next=%2Fadmin%2Fproposals", req.url), 303);
  if (user.role !== "admin") return new Response("forbidden", { status: 403 });
  const form = await req.formData().catch(() => null);
  const version = Number(form?.get("version"));
  const action = form?.get("action");
  const back = (notice: string) => NextResponse.redirect(new URL(`/admin/proposals?notice=${encodeURIComponent(notice)}`, req.url), 303);
  if (!Number.isInteger(version) || version < 1 || !isProposalAction(action)) return back("invalid");
  const r = await decideProposal(version, action).catch(() => null);
  if (!r) return back("unreachable");
  return back(r.ok ? `${action}-ok` : `refused:${r.message}`);
}
