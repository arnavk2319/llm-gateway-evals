-- LLM Gateway schema (phase 1). Idempotent: safe to run on every startup.

CREATE TABLE IF NOT EXISTS runs (
  run_id        text PRIMARY KEY,
  api_key_name  text,
  origin        text NOT NULL DEFAULT 'external',
  started_at    timestamptz NOT NULL DEFAULT now(),
  last_span_at  timestamptz NOT NULL DEFAULT now(),
  final_status  text
);

CREATE TABLE IF NOT EXISTS spans (
  span_id             text PRIMARY KEY,
  run_id              text NOT NULL REFERENCES runs(run_id),
  parent_span_id      text,
  origin              text NOT NULL DEFAULT 'external',  -- external | internal
  node_role           text,
  task_type           text,
  complexity          text,
  profile             jsonb,
  profile_confidence  real,
  policy_version      integer,
  policy_status_served text,
  provider            text,
  model               text,
  family              text,
  route_reason        text,
  route_relaxed       text[],
  stream              boolean NOT NULL DEFAULT false,
  status              text NOT NULL,                      -- ok | error | stream_error
  error_class         text,
  http_status         integer,
  prompt_tokens       integer,
  completion_tokens   integer,
  cached_tokens       integer,
  cost_usd            numeric(14,8),
  shadow_cost_usd     numeric(14,8),
  latency_ms          integer,
  ttft_ms             integer,
  attempt_count       integer NOT NULL DEFAULT 1,
  fell_back           boolean NOT NULL DEFAULT false,
  node_timings        jsonb,
  overhead_ms         real,
  idempotency_key     text,
  api_key_name        text,
  created_at          timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS spans_created_at_idx ON spans (created_at DESC);
CREATE INDEX IF NOT EXISTS spans_run_idx        ON spans (run_id);
CREATE INDEX IF NOT EXISTS spans_model_idx      ON spans (model);
CREATE INDEX IF NOT EXISTS spans_role_idx       ON spans (node_role);

CREATE TABLE IF NOT EXISTS attempts (
  span_id         text NOT NULL REFERENCES spans(span_id) ON DELETE CASCADE,
  attempt_no      integer NOT NULL,
  model           text,
  provider        text,
  outcome_class   text NOT NULL,
  latency_ms      integer,
  ttft_ms         integer,
  error           text,
  fallback_reason text,
  PRIMARY KEY (span_id, attempt_no)
);

-- Written by the control plane (phase 2).
CREATE TABLE IF NOT EXISTS eval_scores (
  id          bigserial PRIMARY KEY,
  span_id     text NOT NULL REFERENCES spans(span_id) ON DELETE CASCADE,
  evaluator   text NOT NULL,
  score       real,
  verdict     text,
  rationale   text,
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS eval_scores_span_idx ON eval_scores (span_id);

-- Versioned routing policy. Exactly one row may be 'active'.
CREATE TABLE IF NOT EXISTS routing_policy (
  version        serial PRIMARY KEY,
  status         text NOT NULL CHECK (status IN ('draft','shadow','canary','active','retired','rolled_back')),
  body           jsonb NOT NULL,
  parent_version integer,
  created_by     text,
  eval_summary   jsonb,
  created_at     timestamptz NOT NULL DEFAULT now(),
  activated_at   timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS routing_policy_one_active ON routing_policy ((status)) WHERE status = 'active';

-- What a version is and where it came from: used by the policy registry API and the dashboard.
-- content_hash fingerprints the routing content (not the version number), so an unchanged file is never re-published.
ALTER TABLE routing_policy ADD COLUMN IF NOT EXISTS content_hash  text;
ALTER TABLE routing_policy ADD COLUMN IF NOT EXISTS model_count   integer;
ALTER TABLE routing_policy ADD COLUMN IF NOT EXISTS source        text;     -- seed | file_sync | push_policy | api
ALTER TABLE routing_policy ADD COLUMN IF NOT EXISTS app_version   text;     -- gateway version that published it
ALTER TABLE routing_policy ADD COLUMN IF NOT EXISTS release       text;     -- git commit of that deploy
ALTER TABLE routing_policy ADD COLUMN IF NOT EXISTS git_branch    text;
ALTER TABLE routing_policy ADD COLUMN IF NOT EXISTS notes         text;
ALTER TABLE routing_policy ADD COLUMN IF NOT EXISTS external_refs jsonb NOT NULL DEFAULT '{}'::jsonb;
CREATE INDEX IF NOT EXISTS routing_policy_hash_idx ON routing_policy (content_hash);

-- ---------------------------------------------------------------------------
-- API keys (only a SHA-256 hash of each key is stored)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS api_keys (
  id                 text PRIMARY KEY,
  name               text NOT NULL,
  key_prefix         text NOT NULL,            -- first characters, for display only
  key_hash           text NOT NULL UNIQUE,
  status             text NOT NULL DEFAULT 'active' CHECK (status IN ('active','revoked')),
  allowed_models     text[],                   -- NULL = every model
  rate_limit_per_min integer,                  -- NULL = gateway default
  expires_at         timestamptz,
  rotated_from       text,
  created_at         timestamptz NOT NULL DEFAULT now(),
  last_used_at       timestamptz
);
CREATE INDEX IF NOT EXISTS api_keys_name_idx ON api_keys (name);

-- ---------------------------------------------------------------------------
-- Accounts (created by the dashboard sign-up). Every dashboard-created API key is owned by a
-- user, and every request made with it is stamped with that user, so the dashboard can show
-- each person only their own calls.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS users (
  id             text PRIMARY KEY,
  email          text NOT NULL,
  password_hash  text NOT NULL,                 -- scrypt, salted; never the password
  role           text NOT NULL DEFAULT 'user' CHECK (role IN ('user','admin')),
  disabled       boolean NOT NULL DEFAULT false, -- a disabled user's keys stop working
  failed_logins  integer NOT NULL DEFAULT 0,
  locked_until   timestamptz,
  created_at     timestamptz NOT NULL DEFAULT now(),
  last_login_at  timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS users_email_idx ON users (lower(email));

ALTER TABLE users ADD COLUMN IF NOT EXISTS email_verified_at timestamptz;
ALTER TABLE users ADD COLUMN IF NOT EXISTS password_changed_at timestamptz NOT NULL DEFAULT now();

-- Single-use links sent by email (verify the address, reset a password). Only the SHA-256 of the
-- token is stored, so a database leak does not hand out working links.
CREATE TABLE IF NOT EXISTS auth_tokens (
  id          text PRIMARY KEY,
  user_id     text NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  purpose     text NOT NULL CHECK (purpose IN ('verify','reset')),
  token_hash  text NOT NULL UNIQUE,
  expires_at  timestamptz NOT NULL,
  used_at     timestamptz,
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS auth_tokens_user_idx ON auth_tokens (user_id, purpose, created_at DESC);

ALTER TABLE api_keys   ADD COLUMN IF NOT EXISTS user_id text REFERENCES users(id);
ALTER TABLE runs       ADD COLUMN IF NOT EXISTS user_id text;
ALTER TABLE spans      ADD COLUMN IF NOT EXISTS user_id text;
ALTER TABLE spans      ADD COLUMN IF NOT EXISTS api_key_id text;
CREATE INDEX IF NOT EXISTS api_keys_user_idx ON api_keys (user_id);
CREATE INDEX IF NOT EXISTS spans_user_ts_idx ON spans (user_id, created_at DESC);

-- ---------------------------------------------------------------------------
-- Unified log stream: one normalized, tagged, timestamped record per event,
-- from any source (gateway, vercel, neon, sentry, hooks).
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS log_events (
  id           bigserial PRIMARY KEY,
  ts           timestamptz NOT NULL DEFAULT now(),   -- when it happened at the source
  ingested_at  timestamptz NOT NULL DEFAULT now(),   -- when the gateway stored it
  source       text NOT NULL,                        -- gateway | vercel | neon | sentry | hook
  kind         text NOT NULL,                        -- attempt_failed | request_failed | runtime_log | deploy ...
  severity     text NOT NULL CHECK (severity IN ('debug','info','warn','error','critical')),
  message      text NOT NULL,
  tags         jsonb NOT NULL DEFAULT '{}'::jsonb,   -- the dimensions you filter on
  run_id       text,
  span_id      text,
  trace_id     text,
  fingerprint  text,                                 -- groups repeats of the same problem
  payload      jsonb,                                -- source-specific detail
  external_id  text                                  -- source's own id, makes ingestion idempotent
);
CREATE INDEX IF NOT EXISTS log_events_ts_idx          ON log_events (ts DESC);
CREATE INDEX IF NOT EXISTS log_events_source_ts_idx   ON log_events (source, ts DESC);
CREATE INDEX IF NOT EXISTS log_events_severity_ts_idx ON log_events (severity, ts DESC);
CREATE INDEX IF NOT EXISTS log_events_run_idx         ON log_events (run_id);
CREATE INDEX IF NOT EXISTS log_events_span_idx        ON log_events (span_id);
CREATE INDEX IF NOT EXISTS log_events_fingerprint_idx ON log_events (fingerprint);
CREATE INDEX IF NOT EXISTS log_events_tags_idx        ON log_events USING gin (tags jsonb_path_ops);
CREATE UNIQUE INDEX IF NOT EXISTS log_events_external_idx
  ON log_events (source, external_id) WHERE external_id IS NOT NULL;
ALTER TABLE log_events ADD COLUMN IF NOT EXISTS user_id text;
CREATE INDEX IF NOT EXISTS log_events_user_ts_idx ON log_events (user_id, ts DESC);

-- The single place to read from: log events plus one 'request' row per span.
-- Dropped and recreated rather than CREATE OR REPLACE, which cannot remove or reorder columns: that
-- made a gateway running older code refuse to start against a database a newer release had migrated.
DROP VIEW IF EXISTS log_stream;
CREATE VIEW log_stream AS
SELECT l.ts, l.source, l.kind, l.severity, l.message, l.tags, l.run_id, l.span_id,
       l.trace_id, l.fingerprint, l.payload, 'log:' || l.id::text AS id, l.user_id
FROM log_events l
UNION ALL
SELECT s.created_at, 'gateway', 'request',
       CASE WHEN s.status = 'ok' THEN 'info' ELSE 'error' END,
       coalesce(s.model, '-') || ' ' || s.status || coalesce(' (' || s.error_class || ')', ''),
       jsonb_strip_nulls(jsonb_build_object(
         'provider', s.provider, 'model', s.model, 'node_role', s.node_role,
         'task_type', s.task_type, 'origin', s.origin, 'status', s.status,
         'error_class', s.error_class, 'policy_version', s.policy_version,
         'key', s.api_key_name, 'fell_back', s.fell_back)),
       s.run_id, s.span_id, NULL::text, NULL::text,
       jsonb_build_object(
         'latency_ms', s.latency_ms, 'ttft_ms', s.ttft_ms,
         'tokens', coalesce(s.prompt_tokens, 0) + coalesce(s.completion_tokens, 0),
         'cost_usd', s.cost_usd, 'shadow_cost_usd', s.shadow_cost_usd,
         'attempts', s.attempt_count, 'route_reason', s.route_reason,
         'node_timings', s.node_timings),
       'span:' || s.span_id, s.user_id
FROM spans s;

-- ---------------------------------------------------------------------------
-- Control plane (phase 2; ADR 0002 to 0004). All additive: a gateway running older code keeps booting.
-- ---------------------------------------------------------------------------

-- Scores are idempotent per (span, evaluator, evaluator_version), so a replayed chunk never duplicates them.
-- task_type and model are copied from the span so aggregation needs no join. source says where the judged
-- reply came from: live traffic or a golden-set run.
ALTER TABLE eval_scores ADD COLUMN IF NOT EXISTS evaluator_version text NOT NULL DEFAULT '';
ALTER TABLE eval_scores ADD COLUMN IF NOT EXISTS task_type         text;
ALTER TABLE eval_scores ADD COLUMN IF NOT EXISTS model             text;
ALTER TABLE eval_scores ADD COLUMN IF NOT EXISTS source            text NOT NULL DEFAULT 'traffic';  -- traffic | golden
ALTER TABLE eval_scores ADD COLUMN IF NOT EXISTS item_id           text;                             -- golden item
ALTER TABLE eval_scores ADD COLUMN IF NOT EXISTS dataset_version   text;
ALTER TABLE eval_scores ADD COLUMN IF NOT EXISTS split             text;                             -- train | heldout
CREATE UNIQUE INDEX IF NOT EXISTS eval_scores_unique_idx ON eval_scores (span_id, evaluator, evaluator_version);
CREATE INDEX IF NOT EXISTS eval_scores_agg_idx ON eval_scores (task_type, model, evaluator, evaluator_version);

-- Small key/value state for the control plane: the spans watermark, the run lease, and so on.
CREATE TABLE IF NOT EXISTS control_plane_state (
  key         text PRIMARY KEY,
  value       jsonb NOT NULL,
  updated_at  timestamptz NOT NULL DEFAULT now()
);

-- One row per tick, for the dashboard (status, lag, last error) and for resuming an unfinished run.
CREATE TABLE IF NOT EXISTS control_plane_runs (
  id           bigserial PRIMARY KEY,
  trigger      text NOT NULL DEFAULT 'cron',          -- cron | manual
  status       text NOT NULL DEFAULT 'running' CHECK (status IN ('running','completed','partial','failed')),
  started_at   timestamptz NOT NULL DEFAULT now(),
  finished_at  timestamptz,
  nodes_done   text[] NOT NULL DEFAULT '{}',
  stats        jsonb NOT NULL DEFAULT '{}'::jsonb,
  error        text
);
CREATE INDEX IF NOT EXISTS control_plane_runs_started_idx ON control_plane_runs (started_at DESC);

-- Captured prompts and replies for evaluation (ADR 0003). Off by default, sampled, redacted, short-lived,
-- never read by the user-facing dashboard API.
CREATE TABLE IF NOT EXISTS span_content (
  span_id      text PRIMARY KEY REFERENCES spans(span_id) ON DELETE CASCADE,
  user_id      text,
  captured_at  timestamptz NOT NULL DEFAULT now(),
  expires_at   timestamptz NOT NULL,
  messages     jsonb NOT NULL,
  reply        text,
  tool_calls   jsonb,
  redaction    jsonb NOT NULL DEFAULT '{}'::jsonb,    -- kinds and counts only
  truncated    boolean NOT NULL DEFAULT false
);
CREATE INDEX IF NOT EXISTS span_content_expiry_idx ON span_content (expires_at);
CREATE INDEX IF NOT EXISTS span_content_user_idx ON span_content (user_id);

-- A user's consent to have their requests sampled for evaluation. Default off.
ALTER TABLE users ADD COLUMN IF NOT EXISTS allow_eval_sampling boolean NOT NULL DEFAULT false;

-- Human labels used to calibrate the LLM judges (ADR 0004). A label is for a captured span or a golden item.
CREATE TABLE IF NOT EXISTS human_labels (
  id         bigserial PRIMARY KEY,
  span_id    text REFERENCES spans(span_id) ON DELETE CASCADE,
  item_id    text,
  task_type  text NOT NULL,
  rater      text NOT NULL,
  score      integer NOT NULL CHECK (score BETWEEN 1 AND 5),
  note       text,
  created_at timestamptz NOT NULL DEFAULT now(),
  CHECK (span_id IS NOT NULL OR item_id IS NOT NULL)
);
CREATE UNIQUE INDEX IF NOT EXISTS human_labels_span_idx ON human_labels (span_id, rater) WHERE span_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS human_labels_item_idx ON human_labels (item_id, rater) WHERE item_id IS NOT NULL;

-- Agreement of each judge version with the human labels. A judge below the floor may not gate a policy.
CREATE TABLE IF NOT EXISTS judge_calibration (
  evaluator    text NOT NULL,
  version      text NOT NULL,
  n            integer NOT NULL,
  kappa        real,
  spearman     real,
  computed_at  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (evaluator, version)
);

-- Optional async jobs (ticket #80): a chat request accepted now and run in the background. The request and the
-- result hold prompts and replies, so a job is deleted at expires_at (default 24 h after it was created) and with
-- its owner's account. The owner is the account (usr_...) or, for a key with no account, "key:<id>" / "name:<name>".
-- The worker claims a job with a lease; a job whose lease lapsed is put back in the queue (resumable).
CREATE TABLE IF NOT EXISTS jobs (
  id              text PRIMARY KEY,
  owner           text NOT NULL,
  status          text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','succeeded','failed','canceled')),
  request         jsonb NOT NULL,
  headers         jsonb NOT NULL DEFAULT '{}'::jsonb,   -- the few x-* labels worth keeping (run id, task type, ...), never credentials
  principal       jsonb NOT NULL,                       -- who the job runs as; the key's hash is kept to recheck it, never the key
  idempotency_key text,
  result          jsonb,
  error           jsonb,
  attempts        integer NOT NULL DEFAULT 0,
  created_at      timestamptz NOT NULL DEFAULT now(),
  started_at      timestamptz,
  finished_at     timestamptz,
  lease_until     timestamptz,
  expires_at      timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_owner_idx ON jobs (owner, created_at DESC);
CREATE INDEX IF NOT EXISTS jobs_queue_idx ON jobs (created_at) WHERE status IN ('queued','running');
CREATE INDEX IF NOT EXISTS jobs_expiry_idx ON jobs (expires_at);
CREATE UNIQUE INDEX IF NOT EXISTS jobs_idem_idx ON jobs (owner, idempotency_key) WHERE idempotency_key IS NOT NULL;
