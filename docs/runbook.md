# Runbook

What to do when something needs doing or goes wrong. No secrets belong in this file. Where a step says "Render" or
"Vercel" it means the project's environment variables page; every change there redeploys the service.

## Who gets alerted and how to revoke everything quickly

- Errors go to Sentry (`SENTRY_DSN`); look at the `git_branch` tag to tell `dev` from `main`.
- **Revoke everything now:** (1) disable the user or revoke the key in the dashboard (takes effect within 60 s, the key
  cache time); (2) to stop all traffic, remove every provider key on Render (requests then fail with 503 without
  reaching a provider); (3) to lock the dashboard out, change `DASHBOARD_SESSION_SECRET` on Vercel (every session ends).
- After an incident, read the audit trail: Logs page, source `dashboard`, kind `admin_action`.

## Switch something off without a deploy (kill switches)

**Admin > Kill switches** (or `PUT /dashboard/v1/flags`) turns off a provider, a model or the canary, or pauses the control plane.
It takes effect on every instance within `GATEWAY_FLAGS_TTL_S` seconds (default 5), is recorded in the audit log with the reason
you type, and nothing is published or edited: switch it back on the same page. A provider that misbehaves: turn it off, requests
move to the next best model. A bad replies incident from a policy proposal: turn the canary off first, then roll the version back.
To force a stored policy version, activate it on Policy versions. While the control plane is paused a run in progress finishes,
no new one starts, and the staleness check does not alarm.

## Async jobs (optional)

Off by default. `GATEWAY_JOBS_ENABLED=1` adds `POST /v1/jobs` (a chat request body; answers 202 with a job id), `GET /v1/jobs/{id}`,
`GET /v1/jobs` and `DELETE /v1/jobs/{id}` (cancel). A worker loop in each gateway process runs them, so it needs Postgres and an
instance that stays up (Render yes, a serverless function no). Each owner may have 5 jobs queued or running (429 past that), the
queue holds 500 (503), an attempt gets 300 s, and a job and its result are deleted 24 h after creation or with the account.
A job is claimed with a lease: if a gateway dies mid-job the lease lapses within about `jobs_deadline_s + 60` seconds and another
worker retries it (3 attempts in all). Stuck or abusive queue: turn the feature off (unset the variable and redeploy; queued
jobs are deleted at expiry), or cancel a user's jobs by disabling the user. A revoked key fails its queued jobs instead of running them.

## Disable a user

Dashboard, Admin, Users, Disable. Their keys stop working within 60 s. Admins cannot be disabled or deleted from the
dashboard; demote them first by removing their address from `GATEWAY_ADMIN_EMAIL_HASHES`.

## Roll back a policy version

Dashboard, Routing, Policy: activate the previous version. A canary in progress is rolled back automatically on a
failed gate, and can be stopped with the kill switch (`GATEWAY_DISABLE_CANARY=1` on Render). A policy the control plane
published is not replaced by a later deploy.

## Rotate a provider key (Groq, OpenRouter)

1. Create the new key at the provider.
2. Put it in the `*_API_KEY_2` variable on Render and redeploy; requests fail over to it if the first is rejected.
3. Swap it into `*_API_KEY`, clear `*_API_KEY_2`, redeploy.
4. Revoke the old key at the provider.

## Rotate the dashboard token

It must match on both sides. Generate 32+ random characters, set `GATEWAY_DASHBOARD_TOKEN` on Render **and** Vercel,
redeploy both. Between the two deploys the dashboard shows "gateway unreachable"; that is expected and short.
The same applies to `GATEWAY_CONTROL_PLANE_TOKEN` and the tick job.

## Rotate the admin hash key

Changing `GATEWAY_ADMIN_HASH_KEY` invalidates every admin hash. Make new ones with `cd gateway && uv run scripts/admin.py hash <email>`
for each admin, set `GATEWAY_ADMIN_EMAIL_HASHES`, redeploy.

## The database (Neon) is down or slow

What the gateway does, and what is tested (`tests/test_edge_hardening.py`):

- Keys it has already verified keep working from its cache while the database is unreachable.
- Keys it has not seen answer 503 `auth_unavailable` (it fails closed, never open), and these do not count against the
  caller's failed-attempt limit.
- The active policy stays in memory, so routing continues. Request records may be lost while the database is down.
- The dashboard shows "gateway unreachable" or empty pages; nothing there writes without the gateway.

## Backup and restore drill (do this before opening sign-up, then each quarter)

1. In Neon, note how far back point-in-time restore goes on the current plan.
2. Create a branch from the `main` branch at a point 10 minutes ago.
3. Start a gateway locally with `DATABASE_URL` set to that branch and `uv run uvicorn app.main:app`; check `/healthz`
   (with the dashboard token for detail) and open a few dashboard pages against it.
4. Delete the branch. Record the date and how long it took below.

| Date | Restore point | Result | Minutes |
|------|---------------|--------|---------|
|      |               |        |         |

## Scheduled jobs

The control plane runs only when `POST /internal/control-plane/tick` is called (README: Render cron recipe). Retention,
evaluation, the policy loop and canary advancement all happen inside a tick. If ticks stop, request records stop being
pruned and no new proposals appear; nothing else breaks. `GET /dashboard/v1/evaluation/status` shows the last run.
