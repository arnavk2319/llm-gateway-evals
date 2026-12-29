import { NextResponse } from "next/server";
import { currentUser, sameOrigin } from "@/lib/auth";
import { COOKIE } from "@/lib/session";
import { verifyPassword } from "@/lib/password";
import { deleteUser, passwordHashOf } from "@/lib/users";

export const dynamic = "force-dynamic";

/** Delete the signed-in account and all of its keys and request records. Needs the password and the typed word DELETE. */
export async function POST(req: Request) {
  if (!sameOrigin(req)) return new Response("cross-site request refused", { status: 403 });
  const user = await currentUser();
  if (!user) return NextResponse.redirect(new URL("/login?next=%2Faccount", req.url), 303);
  const back = (notice: string) => NextResponse.redirect(new URL(`/account?notice=${notice}`, req.url), 303);
  if (user.role === "admin") return back("admin-cannot-delete"); // so nobody locks the gateway out of its own admin

  const form = await req.formData().catch(() => null);
  const password = String(form?.get("password") ?? "");
  const confirm = String(form?.get("confirm") ?? "").trim();
  await new Promise((r) => setTimeout(r, 300));
  const stored = await passwordHashOf(user.id);
  if (!stored || !(await verifyPassword(password, stored))) return back("wrong-password");
  if (confirm !== "DELETE") return back("delete-unconfirmed");

  await deleteUser(user.id);
  const res = NextResponse.redirect(new URL("/login?notice=account-deleted", req.url), 303);
  res.cookies.set(COOKIE, "", { httpOnly: true, path: "/", maxAge: 0 });
  return res;
}
