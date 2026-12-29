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

import { limited } from "./abuse.ts";

const withGateway = async (answer: unknown, status: number, fn: () => Promise<void>) => {
  const realFetch = globalThis.fetch;
  const env = { url: process.env.GATEWAY_URL, token: process.env.GATEWAY_DASHBOARD_TOKEN };
  process.env.GATEWAY_URL = "http://gateway.test";
  process.env.GATEWAY_DASHBOARD_TOKEN = "t".repeat(40);
  globalThis.fetch = (async () => new Response(JSON.stringify(answer), { status })) as typeof fetch;
  try {
    await fn();
  } finally {
    globalThis.fetch = realFetch;
    process.env.GATEWAY_URL = env.url;
    process.env.GATEWAY_DASHBOARD_TOKEN = env.token;
  }
};
const req = () => new Request("http://x/api/signup", { headers: { "x-real-ip": "5.5.5.5" } });

test("an allowed attempt is not limited, a refused one is, using the gateway's flat answer", async () => {
  await withGateway({ allowed: true, retryAfter: 0 }, 200, async () => assert.equal(await limited("signup", req()), false));
  await withGateway({ allowed: false, retryAfter: 30 }, 200, async () => assert.equal(await limited("signup", req()), true));
});

test("a limiter outage or an unknown address never blocks the form", async () => {
  await withGateway({ detail: "down" }, 503, async () => assert.equal(await limited("login", req()), false));
  await withGateway({ allowed: false }, 200, async () => assert.equal(await limited("login", new Request("http://x/")), false));
});
