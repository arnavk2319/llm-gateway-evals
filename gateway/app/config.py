from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from .admins import AdminAllowlist

DATA_DIR = Path(__file__).parent / "data"
GATEWAY_DIR = Path(__file__).resolve().parents[1]
# Absolute so the gateway finds its env files regardless of the process's cwd.
ENV_FILES = (str(GATEWAY_DIR.parent / ".env"), str(GATEWAY_DIR / ".env"))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="GATEWAY_",
        env_file=ENV_FILES,
        extra="ignore",
        populate_by_name=True,
    )

    database_url: str | None = Field(
        default=None, validation_alias=AliasChoices("DATABASE_URL", "GATEWAY_DATABASE_URL")
    )
    policy_path: Path = DATA_DIR / "seed_policy.yaml"
    policy_ttl_s: float = 30.0
    # "key1:name1,key2:name2". Empty means auth is disabled (local dev only).
    api_keys: str = ""
    sink: Literal["auto", "memory", "postgres", "null"] = "auto"
    auto_migrate: bool = True
    allow_mock_control: bool = True
    # Tests only: keep mock control when auth is required (never set this in a deployment).
    mock_control_with_auth: bool = False
    mock_latency_scale: float = 0.05
    debug_endpoints: bool = True
    # Write events before the response is returned. Serverless platforms may freeze the
    # process once the response is sent, which would drop post-response writes. auto = on Vercel.
    emit_inline: Literal["auto", "on", "off"] = "auto"
    max_request_bytes: int = 1_048_576  # larger request bodies are rejected with 413
    idempotency_ttl_s: int = 300
    # Requests the whole process will work on at once. Beyond it, new requests get a quick 503 with Retry-After
    # instead of queueing. 0 means no cap.
    max_inflight: int = 256
    # Active health probes (ticket #20). halfopen: when a circuit's cooldown ends, a single tiny request to that model
    # decides whether it closes, so a user request is never the trial. idle: also probe providers with no traffic for
    # `health_idle_after_s`. off: circuits heal only through real requests.
    health_probes: Literal["off", "halfopen", "idle"] = "halfopen"
    health_probe_interval_s: float = 5.0
    health_probe_gap_s: float = 10.0  # minimum time between probes of the same target
    health_idle_after_s: float = 300.0
    balance_seed: int | None = None  # tests: make the choice among near-equal models reproducible
    idempotency_max_entries: int = 1000  # recent responses kept for Idempotency-Key replays
    # Requests one user (or one key, when it has no owner) may make per UTC day, counted in this process. 0 means no
    # limit. A stopgap against one user using up a shared free-tier allowance; it resets when the instance restarts.
    # Credential guessing: failed authentications per client address in a window, then 429 until it passes. The address
    # is the Nth from the right of X-Forwarded-For (`trusted_proxy_hops` proxies in front of the gateway; Render adds one),
    # never the leftmost, which a caller can set. 0 hops: ignore the header and use the socket address.
    bad_key_limit: int = 30
    bad_key_window_s: float = 300.0
    trusted_proxy_hops: int = 1
    # Attempts per client address, counted for the dashboard's sign-up, login and password-reset forms (the dashboard
    # asks the gateway, which holds the counters). 0 turns a limit off.
    signup_per_hour: int = 5
    login_per_10min: int = 20
    forgot_per_hour: int = 5
    # Browser origins allowed to call the gateway directly (comma-separated). Empty means none: server-to-server only.
    cors_origins: str = ""
    # Quotas per user, counted from the stored request records so they survive restarts and are shared by every
    # instance (refreshed every 15 s, plus what this instance has admitted since; a soft limit: requests still in
    # flight can overshoot it a little). The monthly window is the last 30 days, which is also the default retention.
    # Keys with no owner (GATEWAY_API_KEYS) and a gateway with no database fall back to a per-process daily request count.
    user_daily_requests: int = 0
    user_monthly_requests: int = 0
    user_daily_tokens: int = 0
    docs_enabled: bool | None = None  # the interactive API docs; unset means on only when authentication is off

    # --- authentication
    # auto: required when keys/JWT secret are configured or when running on Vercel.
    auth: Literal["auto", "required", "off"] = "auto"
    jwt_secret: str | None = None  # enables short-lived HS256 tokens minted by your backend
    jwt_issuer: str | None = None
    default_rate_limit_per_min: int = 0  # 0 = unlimited unless a key sets its own
    auth_cache_ttl_s: float = 60.0  # how long a verified key is cached (bounds revocation lag)

    # --- dashboard API (/dashboard/v1). The dashboard has no database access: it calls these routes
    # with this shared secret. Unset means the routes are not mounted at all. See ADR 0001.
    dashboard_token: str | None = None
    key_max_per_user: int = 10  # active API keys one user may hold
    key_default_rpm: int = 60  # rate limit given to a key that does not ask for one
    key_max_rpm: int = 120  # the most a user may ask for
    # Admins: HMAC-SHA256 digests of the admin addresses plus the secret key that makes them (see app/admins.py).
    # Both unset means nobody is an admin. Make a digest with `scripts/admin.py hash <email>`.
    admin_hash_key: str | None = None
    admin_email_hashes: str | None = None

    # --- evaluation content capture (ADR 0003). Off unless the rate is above 0, and then only for accounts that opted in.
    capture_content_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    capture_ttl_days: int = Field(default=30, ge=1, le=365)
    capture_max_chars: int = Field(default=16000, ge=100)

    # --- control plane (ADR 0002). Unset token means the /internal/control-plane routes are not mounted at all.
    control_plane_token: str | None = None
    cp_tick_budget_s: float = 240.0  # wall-clock budget of one tick; it stops at a node boundary when spent
    cp_max_spans: int = 500  # spans read per tick
    # How long request metadata is kept (spans with their scores and captured content, runs, log events). The control
    # plane's tick deletes older rows in batches; spans a person has labelled are kept. 0 keeps everything.
    retention_days: int = Field(default=30, ge=0)
    cp_stale_after_h: float = Field(default=2.0, gt=0)  # a control plane with no completed run for this long is reported stale
    cp_settle_s: float = 5.0  # newest seconds left alone so in-flight event writes are not skipped
    # Kill switch: ignore any canary policy and serve everyone the active one (GATEWAY_DISABLE_CANARY=1).
    disable_canary: bool = False
    flags_ttl_s: float = Field(default=5.0, ge=0.0)  # how long an instance trusts the runtime kill-switch flags (ticket #78)
    cp_golden_calls_per_tick: int = 150  # model calls the golden runner may make in one tick
    # Golden "python" items execute model-written code (sandboxed, see control_plane/golden.py). Off unless you opt in.
    golden_exec_code: bool = False

    # --- async jobs (ticket #80). Off unless enabled; needs Postgres and a long-running instance (a worker loop).
    jobs_enabled: bool = False
    jobs_workers: int = Field(default=2, ge=1, le=32)  # jobs one instance runs at once
    jobs_max_active_per_user: int = Field(default=5, ge=1)  # queued + running per owner; more is refused with 429
    jobs_max_queued: int = Field(default=500, ge=1)  # whole queue; more is refused with 503
    jobs_ttl_h: float = Field(default=24.0, gt=0)  # a job and its result are deleted this long after creation
    jobs_deadline_s: float = Field(default=300.0, gt=0)  # one attempt's wall-clock limit
    jobs_max_attempts: int = Field(default=3, ge=1)  # a job whose worker died is retried this many times in all
    jobs_poll_s: float = Field(default=2.0, gt=0)

    # --- observability
    sentry_dsn: str | None = Field(
        default=None, validation_alias=AliasChoices("SENTRY_DSN", "GATEWAY_SENTRY_DSN")
    )
    sentry_traces_sample_rate: float = 0.0
    # OpenTelemetry over OTLP/HTTP (ticket #79). Off unless an endpoint is set, e.g. https://otlp.example.com (the
    # gateway appends /v1/traces and /v1/metrics). Credentials go in the standard OTEL_EXPORTER_OTLP_HEADERS variable.
    otel_endpoint: str | None = Field(default=None, validation_alias=AliasChoices("GATEWAY_OTEL_ENDPOINT", "OTEL_EXPORTER_OTLP_ENDPOINT"))
    otel_traces_sample_ratio: float = Field(default=1.0, ge=0.0, le=1.0)
    otel_metrics_interval_s: float = Field(default=30.0, ge=1.0)
    environment: str = Field(
        default="local", validation_alias=AliasChoices("VERCEL_ENV", "GATEWAY_ENVIRONMENT")
    )

    @property
    def emit_events_inline(self) -> bool:
        if self.emit_inline == "auto":
            return bool(os.environ.get("VERCEL"))
        return self.emit_inline == "on"

    @property
    def mock_control_enabled(self) -> bool:
        """Callers may steer the mock provider with a header, but never on an authenticated gateway."""
        return self.allow_mock_control and (self.mock_control_with_auth or not self.auth_required)

    @property
    def docs_on(self) -> bool:
        """/docs, /redoc and /openapi.json describe every route, so a public gateway does not serve them."""
        return self.docs_enabled if self.docs_enabled is not None else not self.auth_required

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def debug_enabled(self) -> bool:
        """/internal/* endpoints expose the policy and raw events: local development only."""
        return self.debug_endpoints and not self.auth_required

    @property
    def admins(self) -> AdminAllowlist:
        return AdminAllowlist(self.admin_hash_key, self.admin_email_hashes)

    @property
    def dashboard_api_enabled(self) -> bool:
        """A short token is as good as none, so the dashboard API stays off until it is long enough."""
        return bool(self.dashboard_token) and len(self.dashboard_token or "") >= 32

    @property
    def control_plane_enabled(self) -> bool:
        return bool(self.control_plane_token) and len(self.control_plane_token or "") >= 32

    @property
    def auth_required(self) -> bool:
        if self.auth == "required":
            return True
        if self.auth == "off":
            return False
        hosted = os.environ.get("VERCEL") or os.environ.get("RENDER")  # a public deployment never runs open
        return bool(self.api_keys or self.jwt_secret or hosted)

    @property
    def api_key_map(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for part in self.api_keys.split(","):
            part = part.strip()
            if not part:
                continue
            key, _, name = part.partition(":")
            out[key.strip()] = name.strip() or "default"
        return out
