import assert from "node:assert/strict";
import test from "node:test";
import { getActor, setActor } from "./actor.ts";

test("the actor follows its own request and is not seen by another", async () => {
  const seen: Array<string | undefined> = [];
  await Promise.all([
    (async () => {
      await new Promise((r) => setImmediate(r));
      setActor("a@example.com");
      await new Promise((r) => setTimeout(r, 5));
      seen.push(getActor());
    })(),
    (async () => {
      await new Promise((r) => setTimeout(r, 2));
      seen.push(getActor()); // a request that never signed in
    })(),
  ]);
  assert.ok(seen.includes("a@example.com") && seen.includes(undefined));
});
