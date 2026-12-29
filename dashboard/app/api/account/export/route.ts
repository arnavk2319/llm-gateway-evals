import { NextResponse } from "next/server";
import { currentUser } from "@/lib/auth";
import { exportUser } from "@/lib/users";

export const dynamic = "force-dynamic";

/** Download everything held about the signed-in account as JSON (never the password hash or key hashes). */
export async function GET(req: Request) {
  const user = await currentUser();
  if (!user) return NextResponse.redirect(new URL("/login?next=%2Faccount", req.url), 303);
  const data = await exportUser(user.id).catch(() => null);
  if (!data) return new Response("could not read your data; try again shortly", { status: 502 });
  return new Response(JSON.stringify(data, null, 2), {
    headers: {
      "content-type": "application/json; charset=utf-8",
      "content-disposition": 'attachment; filename="my-gateway-data.json"',
      "cache-control": "no-store",
    },
  });
}
