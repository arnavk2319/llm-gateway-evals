# Release checklist: `dev` to `main`

Merging `dev` into `main` deploys Render production and Vercel Production. Tick every box in the pull request.

## Before merging

- [ ] CI is green on `dev`, including `schema-approval` (the `schema-approved` label is applied by a person).
- [ ] Rehearse the schema migration: create a Neon branch from `main`, run the new gateway against it, check `/healthz`.
- [ ] Neon: the `main` branch is protected from deletion; note how far back restore goes.
- [ ] Render: health check path `/healthz`, start command `uv run --no-sync uvicorn app.main:app --host 0.0.0.0 --port $PORT`, `PYTHON_VERSION` pinned.
- [ ] `docs/runbook.md` restore drill done at least once; date recorded there.
- [ ] Privacy and terms pages read and approved by the owner (they are drafts until then).

## Render production environment

`DATABASE_URL` (Neon `main`, pooled) · `GATEWAY_DASHBOARD_TOKEN` · `GATEWAY_ADMIN_HASH_KEY` and `GATEWAY_ADMIN_EMAIL_HASHES` ·
`GROQ_API_KEY` · `OPENROUTER_API_KEY` · `GATEWAY_DISABLE_MOCK=1` · `SENTRY_DSN` · limits: `GATEWAY_USER_DAILY_REQUESTS`,
`GATEWAY_USER_MONTHLY_REQUESTS`, `GATEWAY_USER_DAILY_TOKENS` · `GATEWAY_RETENTION_DAYS` (default 30) ·
`GATEWAY_TRUSTED_PROXY_HOPS` (1 behind Render alone; raise it if Cloudflare sits in front) · `GATEWAY_CORS_ORIGINS` only if a browser app calls the gateway.
Control plane (optional): `GATEWAY_CONTROL_PLANE_TOKEN` and the two Render cron jobs (README).

## Vercel Production environment

`GATEWAY_URL` · `GATEWAY_DASHBOARD_TOKEN` (same value) · `DASHBOARD_SESSION_SECRET` · `SIGNUP_INVITE_CODE` (12+ characters,
otherwise sign-up stays closed) · `APP_URL`. Leave `REQUIRE_EMAIL_VERIFICATION=false` only while sign-up is invite-only.

## Rotate secrets that appeared in terminal output

- [ ] Both Neon role passwords.
- [ ] The admin hash key, then regenerate the admin digests.

## Before attaching a custom domain

- [ ] Cloudflare (or equivalent) in front of both services: WAF, bot protection, rate limiting.
- [ ] Origins reachable only through it where the platform allows.
- [ ] Set `GATEWAY_TRUSTED_PROXY_HOPS` to match the proxies in front of the gateway.
- [ ] Uptime monitor on `/healthz` for both services, with alerts.
- [ ] Email sender domain set up in Resend, then `REQUIRE_EMAIL_VERIFICATION=true`.
- [ ] A CAPTCHA on sign-up (Cloudflare Turnstile) if sign-up is opened beyond invitees.

## After the deploy

- [ ] Sign up the admin, create a key, make one call per provider and one sensitive request, read the logs.
- [ ] Check `/healthz` answers only `{"ok": true}` without the token, and `/v1/models` needs a key.
- [ ] Open the signed-in dashboard pages (Overview, Traffic, Routing, Evaluate, Admin, Account) and watch the browser
      console for Content-Security-Policy violations.
- [ ] Run an OWASP ZAP baseline scan against the deployed gateway and dashboard; triage the findings.
