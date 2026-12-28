import assert from "node:assert/strict";
import { test } from "node:test";
import { auditSummary, fmtCell } from "./evaluation.ts";

test("a cell prints its mean and interval, and a dash when empty", () => {
  assert.equal(fmtCell({ n: 40, mean: 0.8123, low: 0.7, high: 0.9, sufficient: true }), "0.81 (0.70 to 0.90)");
  assert.equal(fmtCell({ n: 2, mean: 0.5, low: null, high: null, sufficient: false }), "0.50");
  assert.equal(fmtCell({ n: 0, mean: null, low: null, high: null, sufficient: false }), "–");
  assert.equal(fmtCell(null), "–");
});

test("audit summary adds verdicts up and reports the share that were fine", () => {
  const s = auditSummary([
    { verdict: "ok", n: 6 },
    { verdict: "overkill", n: 2 },
    { verdict: "ok", n: 2 },
  ]);
  assert.deepEqual(s.byVerdict, { ok: 8, overkill: 2 });
  assert.equal(s.total, 10);
  assert.equal(s.okShare, 0.8);
  assert.equal(auditSummary([]).okShare, null);
});

import { actionsFor, isProposalAction, stageLabel } from "./evaluation.ts";

const rollout = (stage: string, share = 0.05) => ({ version: 7, baseline_version: 3, stage, share, step: 0, stage_started: "", started: "" });

test("stage labels read as plain words", () => {
  assert.equal(stageLabel(rollout("canary", 0.25)), "Canary at 25%");
  assert.equal(stageLabel(rollout("shadow", 0)), "Shadow");
  assert.equal(stageLabel(rollout("ready")), "Ready to promote");
});

test("only the actions that fit the state are offered", () => {
  assert.deepEqual(actionsFor({ status: "draft", pending: true, rollout: null, version: 7 }), ["approve", "reject"]);
  assert.deepEqual(actionsFor({ status: "draft", pending: false, rollout: null, version: 7 }), []);
  assert.deepEqual(actionsFor({ status: "canary", rollout: rollout("canary"), version: 7 }), ["rollback"]);
  assert.deepEqual(actionsFor({ status: "canary", rollout: rollout("ready"), version: 7 }), ["promote", "rollback"]);
  assert.deepEqual(actionsFor({ status: "draft", pending: true, rollout: rollout("canary"), version: 9 }), ["approve", "reject"]);
});

test("only known actions are accepted", () => {
  assert.equal(isProposalAction("approve"), true);
  assert.equal(isProposalAction("delete"), false);
  assert.equal(isProposalAction(undefined), false);
});
