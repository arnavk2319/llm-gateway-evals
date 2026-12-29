import assert from "node:assert/strict";
import { test } from "node:test";
import { parsePatch, summary } from "./flags.ts";

test("a valid patch passes with only the keys sent", () => {
  assert.deepEqual(parsePatch({ canaryOff: true }), { ok: true, patch: { canaryOff: true } });
  const r = parsePatch({ disabledModels: ["groq/openai/gpt-oss-20b"], note: "bad replies" });
  assert.ok(r.ok);
  assert.deepEqual(r.patch.disabledModels, ["groq/openai/gpt-oss-20b"]);
});

test("unknown keys, wrong types and an empty patch are refused", () => {
  for (const bad of [null, [], {}, { surprise: 1 }, { canaryOff: "yes" }, { disabledModels: "mock/small" }, { disabledModels: ["has space"] },
    { disabledProviders: [1] }, { note: "x".repeat(201) }, { controlPlanePaused: 1 }]) {
    assert.equal(parsePatch(bad).ok, false, JSON.stringify(bad));
  }
});

test("an empty list is a valid patch (it switches everything back on)", () => {
  assert.deepEqual(parsePatch({ disabledModels: [] }), { ok: true, patch: { disabledModels: [] } });
});

test("the summary names only what is off", () => {
  assert.deepEqual(summary({ disabledProviders: [], disabledModels: [], canaryOff: false, controlPlanePaused: false }), []);
  assert.deepEqual(summary({ disabledProviders: ["groq"], disabledModels: ["a"], canaryOff: true, controlPlanePaused: true }),
    ["providers off: groq", "models off: a", "canary off", "control plane paused"]);
});
