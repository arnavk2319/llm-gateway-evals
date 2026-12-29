import type { NextConfig } from "next";

// Content-Security-Policy (ticket #33). Next.js hydrates with inline scripts, so scripts allow 'unsafe-inline' until a
// nonce-based policy is worth the complexity; everything else is closed: no foreign scripts, frames, forms, plugins or
// connections, and nothing may frame the app. Development needs eval for hot reload, so it gets a looser script rule.
const dev = process.env.NODE_ENV !== "production";
const CSP = [
  "default-src 'self'",
  `script-src 'self' 'unsafe-inline'${dev ? " 'unsafe-eval'" : ""}`,
  "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data: blob:",
  "font-src 'self' data:",
  `connect-src 'self'${dev ? " ws: wss:" : ""}`,
  "frame-ancestors 'none'",
  "base-uri 'self'",
  "form-action 'self'",
  "object-src 'none'",
].join("; ");

const nextConfig: NextConfig = {
  poweredByHeader: false,
  // The old flat pages moved into nested menus; keep bookmarks and emailed links working.
  async redirects() {
    return [
      { source: "/logs", destination: "/traffic/logs", permanent: false },
      { source: "/logs/run/:runId", destination: "/traffic/runs/:runId", permanent: false },
      { source: "/keys", destination: "/access/keys", permanent: false },
      // Policy versions moved from Routing into the admin panel (ticket #13).
      { source: "/routing/policy", destination: "/admin/policy", permanent: false },
      { source: "/routing/policy/:version", destination: "/admin/policy/:version", permanent: false },
    ];
  },
  async headers() {
    return [
      {
        source: "/(.*)",
        headers: [
          { key: "X-Content-Type-Options", value: "nosniff" },
          { key: "X-Frame-Options", value: "DENY" },
          { key: "Referrer-Policy", value: "same-origin" },
          { key: "Content-Security-Policy", value: CSP },
          { key: "Permissions-Policy", value: "camera=(), microphone=(), geolocation=(), payment=()" },
          { key: "Cross-Origin-Opener-Policy", value: "same-origin" },
          // Vercel serves HTTPS only; the browser is told to insist on it (applies on the custom domain too).
          ...(dev ? [] : [{ key: "Strict-Transport-Security", value: "max-age=63072000; includeSubDomains" }]),
          { key: "Cache-Control", value: "private, no-store" },
        ],
      },
    ];
  },
};

export default nextConfig;
