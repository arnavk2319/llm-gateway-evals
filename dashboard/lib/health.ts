import { gw } from "./gateway.ts";

export type Circuit = {
  state: "closed" | "open" | "half_open" | "waiting_for_probe";
  reopens_in_s: number;
  reason: string;
  recent_failures: number;
  last_probe_ok: boolean | null;
  last_probe_ago_s: number | null;
};
export type Circuits = { providers: Record<string, Circuit>; models: Record<string, Circuit & { provider: string }> };

export const getCircuits = () => gw<Circuits>("/health/circuits");

export const circuitLabel = (c: Circuit) =>
  c.state === "open" ? `open, retry in ${Math.ceil(c.reopens_in_s)}s`
  : c.state === "waiting_for_probe" ? "waiting for a probe"
  : c.state === "half_open" ? "half-open"
  : "closed";
