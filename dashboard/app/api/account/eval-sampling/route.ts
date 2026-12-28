import { NextResponse } from "next/server";
import { currentUser, sameOrigin } from "@/lib/auth";
import { setEvalSampling } from "@/lib/users";

export const dynamic = "force-dynamic";

/** Opt in or out of letting a sample of your calls be stored (redacted) and scored. Turning it off deletes what was kept. */
export async function POST(req: Request) {
  if (!sameOrigin(req)) return new Response("cross-site request refused", { status: 403 });
  const user = await currentUser();
  if (!user) return NextResponse.redirect(new URL("/login?next=%2Faccount", req.url), 303);
  const form = await req.formData().catch(() => null);
  const enabled = String(form?.get("enabled") ?? "") === "on";
  await setEvalSampling(user.id, enabled).catch(() => false);
  return NextResponse.redirect(new URL(`/account?notice=${enabled ? "sampling-on" : "sampling-off"}`, req.url), 303);
}
