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
