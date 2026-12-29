/** Per-address limits on the public forms. The gateway holds the counters (POST /dashboard/v1/limits/hit). */
import { gw } from "./gateway.ts";

export type Form = "signup" | "login" | "forgot";

/**
 * The caller's address as the platform saw it. On Vercel `x-vercel-forwarded-for` is set by the edge and cannot be
 * supplied by the caller; `x-real-ip` is the next best; the last `x-forwarded-for` entry is what the nearest proxy added.
 * Null when nothing is known (local development): the limit is then skipped, never applied to everyone at once.
 */
export function clientAddress(h: { get(name: string): string | null }): string | null {
  const direct = h.get("x-vercel-forwarded-for") ?? h.get("x-real-ip");
  if (direct?.trim()) return direct.split(",")[0].trim().slice(0, 64);
  const parts = (h.get("x-forwarded-for") ?? "").split(",").map((p) => p.trim()).filter(Boolean);
  return parts.length ? parts[parts.length - 1].slice(0, 64) : null;
}

/** True when this address has used up its attempts for `form`. If the gateway cannot answer, the form is not blocked
 * here: the form's own work needs the gateway anyway, and a limiter outage must not lock everyone out. */
export async function limited(form: Form, req: Request): Promise<boolean> {
  const ip = clientAddress(req.headers);
  if (!ip) return false;
  try {
    const r = await gw<{ allowed: boolean }>("/limits/hit", { method: "POST", body: { action: form, ip } });
    return !r.allowed;
  } catch {
    return false;
  }
}
