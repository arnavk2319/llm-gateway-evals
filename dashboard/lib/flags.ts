import { gw } from "./gateway.ts";

/** The gateway's runtime kill switches (ticket #78). Server-side only. */
export type Flags = {
  disabledProviders: string[];
  disabledModels: string[];
  canaryOff: boolean;
  controlPlanePaused: boolean;
  note: string;
  updatedBy: string;
  updatedAt: string;
};
export type FlagState = Flags & { providers: string[]; models: { id: string; provider: string }[]; shared: boolean };
export type FlagPatch = Partial<Pick<Flags, "disabledProviders" | "disabledModels" | "canaryOff" | "controlPlanePaused" | "note">>;

export const getFlags = () => gw<FlagState>("/flags");
export const setFlags = (patch: FlagPatch) => gw<Flags>("/flags", { method: "PUT", body: patch });

const NAME = /^[A-Za-z0-9_.:/-]{1,100}$/;
const isNames = (v: unknown, max: number): v is string[] =>
  Array.isArray(v) && v.length <= max && v.every((x) => typeof x === "string" && NAME.test(x));

/** Check a request body before it reaches the gateway. Only the known keys pass; at least one must be present. */
export function parsePatch(raw: unknown): { ok: true; patch: FlagPatch } | { ok: false; error: string } {
  if (typeof raw !== "object" || raw === null || Array.isArray(raw)) return { ok: false, error: "expected an object" };
  const o = raw as Record<string, unknown>;
  const known = ["disabledProviders", "disabledModels", "canaryOff", "controlPlanePaused", "note"];
  const extra = Object.keys(o).find((k) => !known.includes(k));
  if (extra) return { ok: false, error: `unknown field ${extra}` };
  const patch: FlagPatch = {};
  if ("disabledProviders" in o) {
    if (!isNames(o.disabledProviders, 50)) return { ok: false, error: "disabledProviders must be a list of names" };
    patch.disabledProviders = o.disabledProviders;
  }
  if ("disabledModels" in o) {
    if (!isNames(o.disabledModels, 100)) return { ok: false, error: "disabledModels must be a list of names" };
    patch.disabledModels = o.disabledModels;
  }
  for (const k of ["canaryOff", "controlPlanePaused"] as const) {
    if (k in o) {
      if (typeof o[k] !== "boolean") return { ok: false, error: `${k} must be true or false` };
      patch[k] = o[k] as boolean;
    }
  }
  if ("note" in o) {
    if (typeof o.note !== "string" || o.note.length > 200) return { ok: false, error: "note must be text of at most 200 characters" };
    patch.note = o.note;
  }
  return Object.keys(patch).length ? { ok: true, patch } : { ok: false, error: "nothing to change" };
}

/** What is switched off, in a sentence, for the banner and the overview. Empty when nothing is. */
export function summary(f: Pick<Flags, "disabledProviders" | "disabledModels" | "canaryOff" | "controlPlanePaused">): string[] {
  const out: string[] = [];
  if (f.disabledProviders.length) out.push(`providers off: ${f.disabledProviders.join(", ")}`);
  if (f.disabledModels.length) out.push(`models off: ${f.disabledModels.join(", ")}`);
  if (f.canaryOff) out.push("canary off");
  if (f.controlPlanePaused) out.push("control plane paused");
  return out;
}
