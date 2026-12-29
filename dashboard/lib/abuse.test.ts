import assert from "node:assert/strict";
import test from "node:test";
import { clientAddress } from "./abuse.ts";

const h = (o: Record<string, string>) => ({ get: (n: string) => o[n] ?? null });

test("the platform's own header wins over anything the caller could have written", () => {
  assert.equal(clientAddress(h({ "x-vercel-forwarded-for": "9.9.9.9", "x-forwarded-for": "1.1.1.1, 2.2.2.2" })), "9.9.9.9");
  assert.equal(clientAddress(h({ "x-real-ip": "8.8.8.8" })), "8.8.8.8");
});

test("without a platform header only the last forwarded entry is trusted, never the first", () => {
  assert.equal(clientAddress(h({ "x-forwarded-for": "6.6.6.6, 7.7.7.7" })), "7.7.7.7");
});

test("nothing known gives null, and long values are cut", () => {
  assert.equal(clientAddress(h({})), null);
  assert.equal(clientAddress(h({ "x-real-ip": "a".repeat(200) }))?.length, 64);
});
