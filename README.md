# LLM Gateway

An OpenAI-compatible gateway that routes each LLM call to the right model for the task, with authentication, tracing, cost tracking, a unified log stream and a dashboard.

## Capabilities

- **Drop-in OpenAI-compatible API.** Chat completions with streaming; point any OpenAI SDK at the gateway by changing the base URL.
- **Automatic routing.** Picks a model per request from task type, complexity, context size, tool and JSON needs, cost and latency, or pin a specific model when you want one.
- **Role-aware routing for multi-agent workflows.** For example, a reviewer call is routed to a different model family than the one that produced the work.
- **Accounts and self-serve keys.** Sign up in the dashboard (email confirmation, password reset and password change included), create API keys there, and use them directly as the bearer token against the gateway, or as the `api_key` of any OpenAI SDK. Keys are stored hashed, shown once, and can expire, be scoped to specific models, rate-limited and revoked.
- **Per-call authentication.** API keys, plus short-lived signed tokens that clients refresh when they expire, and keys can be rotated without downtime from the command line.
- **Safety gate.** Before a provider is called the gateway scans the prompt for secrets (vendor key formats plus values assigned to names like `*_SECRET` or sent as bearer tokens), personal data and prompt-injection attempts. Secrets are redacted, personal data marks the request sensitive so it is only routed to providers cleared for it, and override phrases, chat-template tokens and hidden characters are defanged into inert text. On the way back, empty replies fall back to another model, secrets are redacted, script-like HTML, `javascript:` links and auto-fetching images are neutralized, and a reply may only call tools the request declared. Configured in the versioned policy; `x-gateway-safety` says what was done. Pattern-based, so a seatbelt rather than a guarantee: treat model output as untrusted wherever it is rendered or executed. Streamed replies get the input checks only unless the policy sets `safety.output.stream: buffer`, which holds text back to line and tag boundaries (about a line of latency, never splitting a `<scr`+`ipt>`), redacts secrets, defangs markup and ends the stream with an error event if it calls a tool the request did not declare.
- **Load balancing and backpressure.** Models whose score is within a small margin of the best share the traffic instead of one taking it all, busier providers get less, and the first fallback is on a different provider. Each provider can declare its limits (concurrent calls, calls per minute, from its published terms) and the router never exceeds them; the whole process has a cap on requests in flight, and fallbacks draw on a retry budget, so a failing source cannot bury the next one. When everything is full the answer is a fast `503` with `Retry-After`, not a queue.
- **Retries, fallbacks and failover.** If a provider errors, times out or returns invalid output, the request moves to the next best model within a retry budget. A rejected provider key fails over to a secondary key, unhealthy providers and models are taken out of rotation by circuit breakers (a model's own circuit opens before its provider's), and `Retry-After` is honored. A tripped circuit is closed by an active probe (one 1-token request), never by a user request; `GATEWAY_HEALTH_PROBES` is `halfopen` (default), `idle` (also probe providers with no traffic for `GATEWAY_HEALTH_IDLE_AFTER_S`) or `off`. State is per instance, on `/healthz` (detail only with the dashboard token; a public probe gets `{"ok": true}`) and the Models page.
- **Cost tracking.** Real cost plus a "shadow" cost at list price, so free-tier and local models still produce meaningful numbers.
- **One searchable log stream.** Every event is tagged, timestamped and tied to its agent run and call, so any request can be traced end to end. Filter by source, severity, kind or any tag, open a run to see its calls and events together, and export to CSV, JSON or JSONL.
- **Edge hardening.** Failed authentications are limited per client address (`GATEWAY_BAD_KEY_LIMIT` per `GATEWAY_BAD_KEY_WINDOW_S`, then 429; the address is the Nth from the right of `X-Forwarded-For`, `GATEWAY_TRUSTED_PROXY_HOPS`, default 1 for Render). `/v1/models` needs a credential when keys are required. No browser origin may call the gateway unless listed in `GATEWAY_CORS_ORIGINS`.
- **Data lifecycle.** Request metadata (spans with their scores and captured samples, runs, log events) is deleted after `GATEWAY_RETENTION_DAYS` (default 30, `0` keeps everything) by the control-plane tick; a span a person has labelled is kept because the labels calibrate the judges. Account page: *Download my data* (JSON, never password or key hashes) and *Delete my account* (password plus typed `DELETE`; keys, request records and samples go with it; admins can't self-delete).
- **Form limits.** The dashboard asks the gateway to count attempts per client address on sign-up (`GATEWAY_SIGNUP_PER_HOUR`, 5), login (`GATEWAY_LOGIN_PER_10MIN`, 20) and password reset (`GATEWAY_FORGOT_PER_HOUR`, 5); over the limit the form refuses (reset answers the same but sends nothing). Counters are per gateway instance. `/privacy` and `/terms` are public pages linked from sign-up.
- **Audit log.** Admin actions (policy publish/activate/delete/adopt, proposal decisions, evaluation runs and labels, user disable/delete, key create/revoke) leave a `log_events` row (source `dashboard`, kind `admin_action`) with who (the dashboard passes the signed-in address in `x-dashboard-actor`, trusted only with the dashboard token), what and the target ids; never request bodies. Only successful calls are recorded, and retention never deletes them.
- **Quotas.** `GATEWAY_USER_DAILY_REQUESTS`, `GATEWAY_USER_MONTHLY_REQUESTS` (last 30 days) and `GATEWAY_USER_DAILY_TOKENS` are counted per user from the stored request records, so they survive restarts and hold across instances (cached 15 s, plus what this instance admitted since). Soft limits: calls in flight and token counts, known only when a call ends, can overshoot a little. Keys without an owner (`GATEWAY_API_KEYS`) and a gateway with no database count requests per process. The account page shows usage against the limits.
- **Provider caps.** A provider in the policy can carry `rpd_limit` (calls per UTC day, counted from the stored attempt records so every instance and restart shares it) and `tpm_limit` (soft tokens per minute, counted when a call ends) next to `rpm_limit` and `max_concurrency`. A provider at a cap is skipped by the router; if nothing else fits, the answer is 503 `overloaded` with `Retry-After`. The seed policy sets none (they depend on the account's plan); publish a policy version to set them.
- **Error reporting.** Failures are reported to Sentry (or a Sentry-compatible server) with the same tags and ids as the log stream, and each log row links back to its Sentry event.
- **Versioned routing policy.** Routing behavior lives in a policy you can update without redeploying. A changed `seed_policy.yaml` is published as a new version on the next start, and every version records its gateway version, release, model count, notes and external references; a token-gated API lists, creates, promotes and rolls back versions.
- **Dashboard.** Cost, latency, errors, fallbacks and recent requests by model, node role and task type, with log search and exports. Each user sees only the calls made with their own keys; admins see everything and can disable users.
- **Deploys on Render or Vercel with Neon Postgres.** Runs as a long-lived web service or serverless: events are written before each response returns where needed, concurrent cold starts migrate the schema safely, and Sentry events are flushed before the function is frozen.
- **Providers.** Ollama, Groq, OpenRouter and any other OpenAI-compatible API, plus a mock provider for local development and tests.

## Self-improving routing: what it does and what it measured

The control plane (`gateway/app/control_plane/`) measures model quality on golden sets and on opted-in, redacted
traffic, then proposes routing changes. A proposal is replayed offline on real request profiles, must pass explicit
gates (savings, quality retention, no per-task regression, bounded change), needs a person's approval to start, runs in
shadow, then a guarded canary (5%, then 25%, sticky by run, with an automatic rollback and a kill switch), and a person
approves the final promotion. Every transition is in an audit trail on the dashboard (Admin, Policy proposals).

**Benchmark (simulated, not a live result).** `gateway/bench/policy_loop.py` runs the real optimizer, replay, gates
and router against simulated models whose hidden quality differs from the hand-written policy's priors. Four arms on
the same 3,000-request sequence; 20 seeds, 4 proposal cycles each; `misspec` is how stale the hand policy is.

| misspec | runs where a policy shipped | shadow-cost cut vs hand policy (95% CI) | quality retention vs hand policy (95% CI) |
|---|---|---|---|
| 0.0 (control) | 0 / 20 | 0.0% | 1.000 |
| 0.2 | 5 / 20 | 1.9% (0.5 to 3.8) | 1.003 (0.999 to 1.010) |
| 0.3 | 8 / 20 | 8.4% (2.8 to 15.1) | 1.011 (1.002 to 1.021) |
| 0.4 | 12 / 20 | 13.2% (6.6 to 20.7) | 1.019 (1.008 to 1.032) |
| 0.5 | 16 / 20 | 18.7% (11.0 to 26.4) | 1.026 (1.014 to 1.038) |

What it shows: the loop finds nothing when the hand policy is right (it does not invent savings), and it saves more
as the hand policy gets staler, without losing quality. **It did not meet the pre-registered pass mark** (at least 20%
cost cut with retention bound of at least 0.97): the best mean was 18.7%. Two things to know. The result depends
on the stated assumption (a stale, too-pessimistic hand policy) and on simulated models, so it is a test of the
machinery and not a claim about real models; a live run through the gateway is the next step. And the pass mark's
retention baseline was amended after the first run, from "the strongest model" to "the hand policy": the hand policy
itself keeps about 70% of the strongest model's quality, so the original wording could never be met. Retention
against the strongest model is in `gateway/bench/results/policy_loop.json` too.

```bash
cd gateway && uv run python -m bench.policy_loop --seeds 20
```

## Installation

Requirements: Docker, Python 3.11+, [uv](https://docs.astral.sh/uv/), Node 20+.

```bash
git clone https://github.com/arnavk2319/llm-gateway-evals.git
cd llm-gateway-evals
cp .env.example .env
docker compose up -d --wait postgres
cd gateway && uv sync && uv run uvicorn app.main:app --port 8000
```

Send a request:

```bash
curl -s localhost:8000/v1/chat/completions \
  -H 'content-type: application/json' \
  -d '{"messages":[{"role":"user","content":"hello"}]}'
```

Run the dashboard in another terminal:

```bash
cd dashboard && cp .env.example .env.local && npm install && npm run dev   # http://localhost:3100
```

Create an account at `/signup` (open on localhost), then create a key under **API keys**.

Without `DATABASE_URL` the gateway runs with an in-memory event store.

### Authentication

Authentication is off for local development and turns on automatically when keys or a token secret are configured, and on Vercel. To force it, set `GATEWAY_AUTH=required`.

```bash
cd gateway
uv run python scripts/keys.py create --name my-app                  # shown once; only its hash is stored
uv run python scripts/keys.py create --name ci --expires-days 30 --models mock/small --rate-limit 300
uv run python scripts/keys.py list
uv run python scripts/keys.py rotate <key-id> --grace-hours 24      # new key now, old key works for 24h
uv run python scripts/keys.py revoke <key-id>
```

Keys created in the dashboard work the same way as these. Callers send `Authorization: Bearer <key>`, and the OpenAI SDKs do this when you pass the key as `api_key` and the gateway's address plus `/v1` as `base_url`. For short-lived tokens, set `GATEWAY_JWT_SECRET` and mint HS256 tokens in your own backend; when a token expires the gateway answers `401` with `error_description="expired"`, and the client mints a fresh one and retries.

### Providers

The mock provider is on by default, so everything works without API keys. To use real models, set variables in `.env`:

| Provider | Variable | Notes |
|---|---|---|
| Ollama (local) | `OLLAMA_ENABLED=1` | requires a running `ollama serve` |
| Groq | `GROQ_API_KEY` | optional `GROQ_API_KEY_2` for rotation and failover |
| OpenRouter | `OPENROUTER_API_KEY` | optional `OPENROUTER_API_KEY_2`; free models only, always sent `provider.data_collection=deny`, never given sensitive requests; `scripts/probe_openrouter.py` checks which free models your account can use |
| Hide the mock models | `GATEWAY_DISABLE_MOCK=1` | once real providers are configured |

Model ids and prices are defined in `gateway/app/data/seed_policy.yaml`; verify them against each provider before relying on them. Edit the file and deploy: the gateway publishes the change as a new policy version when it starts (it never replaces a version published through the API).

### Error reporting

Set `GATEWAY_OTEL_ENDPOINT` to export OpenTelemetry traces and metrics (`docs/observability.md`). Set `SENTRY_DSN` (Sentry, or a Sentry-compatible server such as GlitchTip) to report failures. Nothing is sent without it, and prompts and credentials are never included.

### Deploy: gateway on Render, dashboard on Vercel, Neon, Sentry, Resend

Run the same setup per environment (production from `main`, another from `dev`), each with its own Neon branch, Sentry project and secrets.

- **Gateway** (Render web service, root directory `gateway`): build `pip install uv && uv sync --frozen --no-dev` (add `--extra otel` to export OpenTelemetry), start `uv run --no-sync uvicorn app.main:app --host 0.0.0.0 --port $PORT`, health check `/healthz`.
- **Dashboard** (Vercel project, root directory `dashboard`).
- **Database**: create the schema on each Neon branch. Only the gateway connects to it; the dashboard reads and writes through the gateway's `/dashboard/v1` API.

```bash
cd gateway
DATABASE_URL='<neon owner connection string>' uv run python scripts/migrate.py
```

| Where | Variable | Value |
|---|---|---|
| gateway | `DATABASE_URL` | Neon **pooled** owner connection string (`-pooler` host, `?sslmode=require`) |
| gateway | `GATEWAY_AUTH` | `required` |
| gateway | `GATEWAY_DASHBOARD_TOKEN` | 32+ random characters; enables the dashboard API (`openssl rand -hex 32`) |
| gateway | `GATEWAY_ADMIN_HASH_KEY`, `GATEWAY_ADMIN_EMAIL_HASHES` | who may be an admin: a secret key (32+ characters) and the keyed hashes of the admin addresses, made with `scripts/admin.py hash <email>`; unset means nobody is an admin |
| gateway | `GATEWAY_MAX_INFLIGHT` | requests one instance works on at once (default 256; 0 removes the cap); beyond it requests get a fast 503 with `Retry-After` |
| gateway | `GATEWAY_USER_DAILY_REQUESTS` | requests one user may make per UTC day across all their keys, counted from the stored records so it survives restarts and holds across instances (default 0: no limit) |
| gateway | `GATEWAY_USER_MONTHLY_REQUESTS`, `GATEWAY_USER_DAILY_TOKENS` | the same for requests in the last 30 days and for tokens per UTC day (default 0: no limit) |
| gateway | `GATEWAY_RETENTION_DAYS` | how long request records and logs are kept (default 30; 0 keeps everything) |
| gateway | `GATEWAY_BAD_KEY_LIMIT`, `GATEWAY_BAD_KEY_WINDOW_S`, `GATEWAY_TRUSTED_PROXY_HOPS` | failed authentications allowed per client address (default 30 per 300 s, 0 turns it off) and how many proxies sit in front (default 1, as on Render) |
| gateway | `GATEWAY_SIGNUP_PER_HOUR`, `GATEWAY_LOGIN_PER_10MIN`, `GATEWAY_FORGOT_PER_HOUR` | attempts per client address on the dashboard's public forms (defaults 5, 20, 5; 0 turns one off) |
| gateway | `GATEWAY_CORS_ORIGINS` | comma-separated browser origins allowed to call the gateway (default none: server to server only) |
| gateway | `GATEWAY_DOCS_ENABLED` | serve `/docs` and `/openapi.json` (default: only when authentication is off) |
| gateway | `GATEWAY_ENVIRONMENT` | `production`, `dev`, ... (shown in Sentry) |
| gateway | `SENTRY_DSN` | DSN of a Sentry project (optional) |
| gateway | `GATEWAY_OTEL_ENDPOINT` | OTLP/HTTP collector URL; traces and metrics are exported only when set (needs `uv sync --extra otel`; see `docs/observability.md`) |
| gateway | `GATEWAY_JOBS_ENABLED` | `1` turns on async jobs (`POST /v1/jobs`); needs Postgres and a long-running instance. Tuning: `GATEWAY_JOBS_WORKERS` (2), `_JOBS_MAX_ACTIVE_PER_USER` (5), `_JOBS_MAX_QUEUED` (500), `_JOBS_TTL_H` (24), `_JOBS_DEADLINE_S` (300), `_JOBS_MAX_ATTEMPTS` (3) |
| gateway | `GATEWAY_FLAGS_TTL_S` | seconds an instance trusts the kill-switch flags (default 5) |
| gateway | `GROQ_API_KEY`, `OPENROUTER_API_KEY` | provider keys (optional; the mock provider works without them) |
| gateway | `GATEWAY_DISABLE_MOCK` | `1` once real providers are configured |
| dashboard | `GATEWAY_URL` | the gateway's public address, e.g. `https://llm-gateway.onrender.com` |
| dashboard | `GATEWAY_DASHBOARD_TOKEN` | the same value as on the gateway |
| dashboard | `DASHBOARD_SESSION_SECRET` | 32+ random characters (`openssl rand -hex 32`) |
| dashboard | `SIGNUP_INVITE_CODE` | 12+ characters; sign-up requires it (`SIGNUP_MODE=open` removes the requirement) |
| dashboard | `APP_URL` | the dashboard's public address, used in emailed links |
| dashboard | `RESEND_API_KEY`, `EMAIL_FROM` | transactional email for address confirmation and password reset |
| dashboard | `GATEWAY_PUBLIC_URL` | the gateway's public address, shown in the key page's code samples |

Mark every value as secret. Open the dashboard, sign up with an admin address and the invite code, create a key under **API keys**, and call the gateway with it. Other users confirm their email address before they can create keys, and can reset a forgotten password by email.

The dashboard returns `503` until `DASHBOARD_SESSION_SECRET` is set, and sign-up stays closed until an invite code is set or `SIGNUP_MODE=open`. Without `RESEND_API_KEY`, set `REQUIRE_EMAIL_VERIFICATION=false` and note that password reset cannot deliver mail.

### Running the control plane (evaluation and policy loop)

The control plane is dormant until a scheduler calls it. It runs inside the gateway; nothing else is deployed.

1. Set `GATEWAY_CONTROL_PLANE_TOKEN` on the gateway (32+ random characters). Until then the `/internal/control-plane` routes do not exist.
2. Create two **Render cron jobs** with the repository's `gateway` root directory (Python, no dependencies needed) and the same `GATEWAY_URL` and `GATEWAY_CONTROL_PLANE_TOKEN`:

   | Job | Schedule | Command |
   |---|---|---|
   | control-plane-tick | `*/20 * * * *` | `python scripts/tick.py tick` |
   | control-plane-check | `0 * * * *` | `python scripts/tick.py check` |

   `tick` starts a run (about a minute per run on free tiers; it stops itself at `GATEWAY_CP_TICK_BUDGET_S`, default 240 s, and resumes next time). `check` fails when no run has completed for `GATEWAY_CP_STALE_AFTER_H` hours (default 2) or the newest run failed, so a stalled loop becomes a failed job and a notification. The dashboard's Quality page shows "stale" in the same case.
3. Content capture (needed for judge scores on real traffic) is off until `GATEWAY_CAPTURE_CONTENT_RATE` is above 0 (try `0.05`). It stores a redacted sample only for requests made with an API key whose owner ticked "Help evaluate model quality" on the Account page, so it needs `GATEWAY_AUTH=required` (requests with no user are never captured). Stored text is deleted after `GATEWAY_CAPTURE_TTL_DAYS` (30) or when the user opts out.
4. Golden-set runs spend provider quota (about `GATEWAY_CP_GOLDEN_CALLS_PER_TICK` = 150 calls per tick, throttled to half of each provider's `rpm_limit`). On free tiers lower that number or the schedule first. Golden items that run model-written code stay off unless `GATEWAY_GOLDEN_EXEC_CODE=1`.
5. A person approves every policy proposal on **Admin > Policy proposals**; `GATEWAY_DISABLE_CANARY=1`, or the canary switch on **Admin > Kill switches**, serves everyone the active policy. The same page turns a provider or model off and pauses the control plane, with no deploy.
6. A version published through the API, the control plane (a promoted proposal) or **Adopt the file** is a deliberate choice, so a deploy never replaces it. When the policy file that shipped with a deploy differs from the active version (for example you added a model), **Routing > Policy versions** shows a "File differs" notice listing what changed, and an admin can adopt the file as a new version in one click (recorded as source `file_adopt` and in the policy audit trail). Adoption is refused while a rollout is in progress.
7. Besides replaying traffic with golden-set quality, each proposal runs a small number of **real shadow calls** (`rollout.shadow_calls_per_proposal`, default 12, 0 turns it off): captured requests from opted-in users where the candidate would pick a different model are re-run on that model and scored like the original. The result is shown next to the golden-set estimate, and with at least `shadow_calls_min` (8) scored calls its lower bound must stay above `-max_task_regression` or the proposal is rejected. It costs provider quota and needs content capture.
