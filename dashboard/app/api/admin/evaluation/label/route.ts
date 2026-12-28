import { NextResponse } from "next/server";
import { currentUser, sameOrigin } from "@/lib/auth";
import { addLabel } from "@/lib/evaluation";

export const dynamic = "force-dynamic";

/** Admin only: store a human 1 to 5 label for a judged span, then return to the labelling page. */
export async function POST(req: Request) {
  if (!sameOrigin(req)) return new Response("cross-site request refused", { status: 403 });
  const user = await currentUser();
  if (!user) return NextResponse.redirect(new URL("/login?next=%2Fadmin%2Flabels", req.url), 303);
  if (user.role !== "admin") return new Response("forbidden", { status: 403 });
  const form = await req.formData().catch(() => null);
  const spanId = String(form?.get("spanId") ?? "");
  const taskType = String(form?.get("taskType") ?? "") || "chat";
  const score = Number(form?.get("score"));
  const back = (notice: string) => NextResponse.redirect(new URL(`/admin/labels?notice=${notice}`, req.url), 303);
  if (!spanId || !Number.isInteger(score) || score < 1 || score > 5) return back("invalid");
  const r = await addLabel({ spanId, taskType, rater: user.id, score }).catch(() => null);
  return back(r?.ok ? "saved" : "failed");
}
