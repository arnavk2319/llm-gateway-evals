import { gw, gwOrStatus } from "./gateway.ts";

export type CellJson = { n: number; mean: number | null; low: number | null; high: number | null; sufficient: boolean };
export type GoldenRow = { task: string; model: string; all: CellJson; heldout: CellJson | null };
export type TrafficRow = CellJson & { task: string; model: string; evaluator: string; version: string; trusted: boolean | null };
export type Calibration = { evaluator: string; version: string; n: number; kappa: number | null; spearman: number | null; computed_at: string };
export type QualityReport = {
  datasetVersion: string | null;
  minSamples: number;
  kappaFloor: number;
  golden: GoldenRow[];
  traffic: TrafficRow[];
  calibration: Calibration[];
  lengthBias: { evaluator: string; n: number; correlation: number | null }[];
};

export type RegretRow = { task_type: string; model: string | null; calls: number; spent_usd: number; quality: number | null; alternative: string | null; regret_usd: number | null };
export type RegretReport = {
  regret: { computed_at: string; window_days: number; rows: RegretRow[]; total_spent_usd: number; total_regret_usd: number } | null;
  audit: { task_type: string | null; verdict: string; n: number }[];
};

export type RunRow = { id: number; trigger: string; status: string; started_at: string; finished_at: string | null; nodes_done: string[]; stats: Record<string, unknown>; error: string | null };
export type Status = {
  running: boolean;
  watermark: string;
  last_success_at: string | null;
  stale: boolean;
  stale_after_h: number;
  runs: RunRow[];
  selfMonitor: {
    computed_at: string;
    roles: { role: string; calls: number; errors: number; avg_ms: number; shadow_cost_usd: number }[];
    internal_shadow_cost_usd: number;
    external_shadow_cost_usd: number;
    internal_cost_share: number | null;
  } | null;
};

export type KeyUsage = {
  id: string;
  name: string;
  key_prefix: string;
  status: string;
  rate_limit_per_min: number | null;
  last_used_at: string | null;
  created_at: string | null;
  requests: number;
  errors: number;
  cost: number;
  shadow: number;
  tokens: number;
  p95: number | null;
};

export type LabelItem = { span_id: string; task_type: string | null; model: string | null; judge_score: number; messages: { role: string; content: unknown }[]; reply: string | null; tool_calls: unknown[] | null };

/** The control plane may be off (no Postgres, or not yet started); pages show that instead of an error. */
export async function optional<T>(path: string): Promise<{ ok: true; data: T } | { ok: false; message: string }> {
  const r = await gwOrStatus<T>(path, {}, [503]);
  return r.ok ? { ok: true, data: r.data } : { ok: false, message: r.message };
}

export const getQuality = () => optional<QualityReport>("/evaluation/quality");
export const getRegret = () => optional<RegretReport>("/evaluation/regret");
export const getStatus = () => optional<Status>("/evaluation/status");
export const getLabelQueue = (limit = 5) => gw<LabelItem[]>("/evaluation/label-queue", { query: { limit } });
export const getKeyUsage = (hours: number, userId: string | null) => gw<KeyUsage[]>("/usage/keys", { query: { hours, user: userId } });

export const startRun = () => gwOrStatus<{ started: boolean }>("/evaluation/run", { method: "POST" }, [409, 503]);
export const addLabel = (body: { spanId: string; taskType: string; rater: string; score: number; note?: string }) =>
  gwOrStatus<{ ok: boolean }>("/evaluation/labels", { method: "POST", body }, [404, 422]);

/** Mean with its interval, e.g. "0.82 (0.74 to 0.90)"; "–" when there is no data. */
export function fmtCell(c: CellJson | null | undefined): string {
  if (!c || c.mean === null) return "–";
  const range = c.low !== null && c.high !== null ? ` (${c.low.toFixed(2)} to ${c.high.toFixed(2)})` : "";
  return `${c.mean.toFixed(2)}${range}`;
}

/** The share of audited decisions that were fine, by verdict. Unknown verdicts are counted but never as passes. */
export function auditSummary(rows: { verdict: string; n: number }[]): { total: number; byVerdict: Record<string, number>; okShare: number | null } {
  const byVerdict: Record<string, number> = {};
  let total = 0;
  for (const r of rows) {
    byVerdict[r.verdict] = (byVerdict[r.verdict] ?? 0) + r.n;
    total += r.n;
  }
  return { total, byVerdict, okShare: total ? (byVerdict.ok ?? 0) / total : null };
}

// ---- the policy loop ----------------------------------------------------------------------------------

export type Gate = { name: string; passed: boolean | null; detail: string };
export type Change = { kind: string; target: string; old: number | null; new: number; reason: string };
export type ReplaySummary = {
  n: number;
  savings: number | null;
  retention: number | null;
  changed_share: number;
  savings_ci: number[] | null;
  retention_ci: number[] | null;
  insufficient: string[];
};
export type ShadowCalls = {
  sampled: number;
  scored: number;
  skipped: number;
  candidates: number;
  delta: number | null;
  delta_ci: number[] | null;
  model_based_delta: number | null;
  agrees: boolean | null;
};
export type Proposal = {
  version: number | null;
  status: string;
  at: string;
  base_version: number;
  pending: boolean;
  changes: Change[];
  gates: Gate[];
  replay: ReplaySummary;
  shadow_calls?: ShadowCalls | null;
};
export type Rollout = { version: number; baseline_version: number | null; stage: string; share: number; step: number; stage_started: string; started: string };
export type PolicyEvent = { at: string; version: number | null; event: string; detail: string; by: string };
export type Proposals = { proposals: Proposal[]; rollout: Rollout | null; events: PolicyEvent[] };

export const getProposals = () => optional<Proposals>("/evaluation/proposals");

export const PROPOSAL_ACTIONS = ["approve", "reject", "promote", "rollback"] as const;
export type ProposalAction = (typeof PROPOSAL_ACTIONS)[number];
export const isProposalAction = (v: unknown): v is ProposalAction => PROPOSAL_ACTIONS.includes(v as ProposalAction);

export const decideProposal = (version: number, action: ProposalAction, reason?: string) =>
  gwOrStatus<{ ok: boolean }>(`/evaluation/proposals/${version}/${action}`, { method: "POST", body: reason ? { reason } : undefined }, [409, 422]);

/** One line for a stage: "Canary at 5%", "Shadow", "Ready to promote". */
export function stageLabel(r: Pick<Rollout, "stage" | "share">): string {
  if (r.stage === "canary") return `Canary at ${Math.round(r.share * 100)}%`;
  if (r.stage === "ready") return "Ready to promote";
  return r.stage.charAt(0).toUpperCase() + r.stage.slice(1);
}

/** Which actions make sense for a version in this state. The gateway still decides; this only hides buttons. */
export function actionsFor(opts: { status: string; pending?: boolean; rollout: Rollout | null; version: number }): ProposalAction[] {
  if (opts.rollout && opts.rollout.version === opts.version) return opts.rollout.stage === "ready" ? ["promote", "rollback"] : ["rollback"];
  return opts.pending ? ["approve", "reject"] : [];
}
