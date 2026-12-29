from __future__ import annotations

import logging
import os
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator

log = logging.getLogger("gateway.policy")


class Capabilities(BaseModel):
    tools: bool = False
    json_mode: bool = False
    streaming: bool = True
    max_context: int = 8192


class Price(BaseModel):
    """List price in USD per 1M tokens."""

    input_per_1m: float = 0.0
    output_per_1m: float = 0.0


class ModelSpec(BaseModel):
    id: str
    provider: str
    model: str
    family: str
    tier: int = 1
    free: bool = False  # billed cost is 0 but shadow cost uses the list price
    capabilities: Capabilities = Field(default_factory=Capabilities)
    price: Price = Field(default_factory=Price)
    latency_ms_p50: float = 500.0
    quality: dict[str, float] = Field(default_factory=lambda: {"default": 0.5})

    def quality_for(self, task_type: str) -> float:
        return self.quality.get(task_type, self.quality.get("default", 0.5))


class ProviderSpec(BaseModel):
    kind: Literal["openai_compat", "mock"]
    base_url: str | None = None
    api_key_env: str | None = None
    # Optional second key for zero-downtime rotation / failover on a 401 or 403.
    api_key_env_secondary: str | None = None
    requires_env: list[str] = Field(default_factory=list)
    # May this provider receive requests marked sensitive (personal data, or the caller said so)? Set it to
    # false for sources that log or train on prompts, such as free tiers. Verify each provider's terms.
    sensitive_ok: bool = True
    # Fields added to every request sent to this provider, for provider-specific controls (for OpenRouter,
    # `provider: {data_collection: deny}`). The policy wins: a caller cannot override these.
    request_extra: dict[str, Any] = Field(default_factory=dict)
    # Limits this provider can take from us (per gateway instance). Unset means no limit of our own. A provider's
    # published rate limit belongs here, so we slow down before it starts answering 429.
    max_concurrency: int | None = Field(default=None, ge=1)
    rpm_limit: int | None = Field(default=None, ge=1)
    # Daily request cap (UTC day), counted from the stored request records so every instance shares it, and a soft
    # tokens-per-minute cap (tokens are known only once a call ends, so a few long calls can run past it).
    rpd_limit: int | None = Field(default=None, ge=1)
    tpm_limit: int | None = Field(default=None, ge=1)
    # May this provider judge prompts and replies that users contributed to evaluation (ADR 0003)? Off unless you have
    # verified the provider does not log or train on them. Golden sets and the gateway's own calls are not affected.
    judge_ok: bool = False
    # Provider is hidden when any of these env vars is set (e.g. disable mock).
    disabled_if_env: list[str] = Field(default_factory=list)

    def available(self, env: Mapping[str, str]) -> bool:
        if any(env.get(k) for k in self.disabled_if_env):
            return False
        return all(env.get(k) for k in self.requires_env)


class TaskPolicy(BaseModel):
    min_tier: int = 1


class RoleConstraint(BaseModel):
    # "family": the model serving this role must come from a different family
    # than the model that produced the parent span (relaxed if impossible).
    independence: Literal["none", "family"] = "none"


class RetryPolicy(BaseModel):
    max_attempts: int = 3
    deadline_s: float = 30.0
    per_attempt_timeout_s: float = 20.0
    first_token_timeout_s: float = 15.0
    # Backoff (with jitter) for in-place retries of a pinned model.
    backoff_base_s: float = 0.2
    backoff_max_s: float = 2.0
    # Fallbacks and retries may use at most this fraction of ordinary traffic (plus a burst), so a failing source
    # cannot multiply load on the next one. When it is spent, the request fails fast instead.
    budget_ratio: float = Field(default=0.2, ge=0.0, le=1.0)
    budget_burst: int = Field(default=10, ge=0)


class Weights(BaseModel):
    cost: float = 0.3
    latency: float = 0.15
    quality: float = 0.55


class InputSafety(BaseModel):
    secrets: Literal["block", "redact", "allow"] = "redact"  # API keys, private keys, connection strings
    pii: Literal["sensitive", "redact", "block", "allow"] = "sensitive"  # email, card number, SSN
    # defang: make override phrases, chat-template tokens and hidden characters inert text (default);
    # warn: only note them; block: refuse the request; allow: do nothing. A heuristic, see app/safety.py.
    injection: Literal["defang", "warn", "block", "allow"] = "defang"


class OutputSafety(BaseModel):
    leaked_secrets: Literal["redact", "fallback", "allow"] = "redact"
    empty: Literal["fallback", "allow"] = "fallback"  # no text and no tool call
    markup: Literal["defang", "allow"] = "defang"  # script-like HTML, javascript: links, auto-fetching images
    tool_calls: Literal["declared_only", "allow"] = "declared_only"  # a reply may only call tools the request declared
    # Streamed replies. buffer: hold text back to line and tag boundaries and apply the secret, markup and tool-call
    # checks (adds latency of about one line); off: streamed replies get the input checks only. A stream cannot fall
    # back to another model, so a leaked secret is redacted and an undeclared tool call ends the stream with an error.
    stream: Literal["buffer", "off"] = "off"

    @field_validator("stream", mode="before")
    @classmethod
    def _yaml_booleans(cls, v: object) -> object:
        return {False: "off", True: "buffer"}.get(v, v) if isinstance(v, bool) else v  # YAML reads a bare off/on as a boolean


class Balance(BaseModel):
    """How to spread traffic. Models whose score is within `margin` of the best share the load instead of the single
    best one taking all of it."""

    enabled: bool = True
    margin: float = Field(default=0.02, ge=0.0)  # score units (about 0.04 quality points); 0 turns spreading off
    load_aware: bool = True  # busier providers get a smaller share
    diverse_fallback: bool = True  # the first fallback is on a different provider when there is one


class Safety(BaseModel):
    """What the router checks before a call and on the reply. Streamed replies get the output checks only when
    `output.stream` is `buffer`."""

    enabled: bool = True
    input: InputSafety = Field(default_factory=InputSafety)
    output: OutputSafety = Field(default_factory=OutputSafety)


class LLMClassify(BaseModel):
    enabled: bool = False
    threshold: float = 0.7
    model: str | None = None
    timeout_s: float = 3.0


class QualityChecks(BaseModel):
    """Deterministic reply checks (app/checks.py). `enforce` makes a failure fall back to another model; `observe`
    only leaves a note, which is the right default for anything heuristic (a wrong enforce causes fallback storms)."""

    enabled: bool = True
    max_chars: int | None = Field(default=None, ge=1)
    max_chars_mode: Literal["observe", "enforce"] = "observe"
    min_chars: int = Field(default=0, ge=0)
    min_chars_mode: Literal["observe", "enforce"] = "observe"
    script: Literal["any", "latin"] = "any"
    script_mode: Literal["observe", "enforce"] = "observe"
    refusal: Literal["off", "observe", "enforce"] = "observe"
    json_schema: Literal["off", "observe", "enforce"] = "enforce"  # reply conforms to a requested json_schema


class RolloutConfig(BaseModel):
    """Limits for changing the routing policy automatically (ADR 0005, 0006). Everything here is a ceiling or floor the
    optimizer, replay and rollout code must respect; the proposal cannot change this block."""

    enabled: bool = True
    propose_interval_hours: float = Field(default=24.0, ge=0.0)
    lookback_days: int = Field(default=7, ge=1, le=30)
    max_replay_requests: int = Field(default=5000, ge=100)
    # Optimizer limits
    max_quality_step: float = Field(default=0.15, ge=0.0, le=1.0)  # how far one proposal may move a quality prior
    quality_tolerance: float = Field(default=0.05, ge=0.0, le=1.0)  # "as good as the best" means within this
    # Gates on the offline replay (held-out golden data only)
    min_replay_requests: int = Field(default=50, ge=1)
    min_savings: float = Field(default=0.02, ge=0.0)  # expected cost cut, as a share of baseline
    min_retention: float = Field(default=0.97, ge=0.0, le=1.0)  # candidate quality / baseline quality, point estimate
    max_task_regression: float = Field(default=0.05, ge=0.0)  # no task may lose more than this much quality
    max_changed_share: float = Field(default=0.6, ge=0.0, le=1.0)  # share of requests routed differently
    # Shadow calls (ADR 0005, estimator 3): real calls on a sample of changed decisions with captured content
    shadow_calls_per_proposal: int = Field(default=12, ge=0, le=100)  # 0 turns the estimator off
    shadow_calls_min: int = Field(default=8, ge=1)  # scored calls needed before the result counts as a gate
    # Stages
    shadow_min_requests: int = Field(default=100, ge=1)
    shadow_min_hours: float = Field(default=1.0, ge=0.0)
    canary_steps: list[float] = Field(default_factory=lambda: [0.05, 0.25])  # share of requests, ascending, <= 0.25
    canary_min_requests: int = Field(default=100, ge=1)  # canary requests needed at each step
    canary_min_hours: float = Field(default=1.0, ge=0.0)
    max_error_rate_increase: float = Field(default=0.02, ge=0.0)
    max_latency_ratio: float = Field(default=1.5, ge=1.0)
    max_quality_drop: float = Field(default=0.05, ge=0.0)
    auto_promote: bool = False  # off: a person approves the last step


class EvaluationConfig(BaseModel):
    """How the control plane measures quality (ADR 0004)."""

    judge_model: str | None = None  # pin the judge; unset picks the strongest eligible model of another family
    min_samples: int = Field(default=30, ge=1)  # a cell with fewer scores is shown but cannot support a policy change
    max_judge_calls_per_tick: int = Field(default=40, ge=0)
    golden_repeats: int = Field(default=2, ge=1, le=10)  # times each golden item is run per model
    golden_interval_hours: float = Field(default=24.0, ge=0.0)  # between complete golden cycles
    kappa_floor: float = 0.5  # a judge that agrees less with human labels may not gate a policy
    max_internal_cost_share: float = Field(default=0.25, ge=0.0)  # warn when the gateway's own calls cost more than this share of customer traffic
    audit_per_tick: int = Field(default=100, ge=0)  # routing decisions audited per tick
    rollout: RolloutConfig = Field(default_factory=RolloutConfig)


class Policy(BaseModel):
    version: int = 1
    status: str = "active"
    providers: dict[str, ProviderSpec]
    models: list[ModelSpec]
    task_policies: dict[str, TaskPolicy] = Field(default_factory=dict)
    role_constraints: dict[str, RoleConstraint] = Field(default_factory=dict)
    weights: Weights = Field(default_factory=Weights)
    retry: RetryPolicy = Field(default_factory=RetryPolicy)
    llm_classify: LLMClassify = Field(default_factory=LLMClassify)
    safety: Safety = Field(default_factory=Safety)
    balance: Balance = Field(default_factory=Balance)
    quality_checks: QualityChecks = Field(default_factory=QualityChecks)
    evaluation: EvaluationConfig = Field(default_factory=EvaluationConfig)

    def task_policy(self, task_type: str) -> TaskPolicy:
        return self.task_policies.get(task_type) or self.task_policies.get("default") or TaskPolicy()

    def model_by_id(self, model_id: str | None) -> ModelSpec | None:
        if not model_id:
            return None
        return next((m for m in self.models if m.id == model_id), None)

    def available_models(self, env: Mapping[str, str] | None = None) -> list[ModelSpec]:
        env = os.environ if env is None else env
        out = []
        for m in self.models:
            prov = self.providers.get(m.provider)
            if prov is not None and prov.available(env):
                out.append(m)
        return out


def load_policy_file(path: Path) -> Policy:
    with open(path, encoding="utf-8") as f:
        return Policy.model_validate(yaml.safe_load(f))


MAX_CANARY_SHARE = 0.25  # a hard ceiling, whatever the stored share says


class PolicyStore:
    """Serves the active policy from an in-process cache.

    The hot path never blocks on the control plane: if the database is
    unreachable it keeps serving the last known good policy.
    """

    def __init__(self, file_path: Path, ttl_s: float, sink: Any) -> None:
        self._file_policy = load_policy_file(file_path)
        self._ttl = ttl_s
        self._sink = sink
        self._current: Policy = self._file_policy
        self._loaded_at = 0.0
        self._canary: tuple[Policy, float] | None = None
        self._canary_at = 0.0

    async def startup(self) -> None:
        try:
            row = await self._sink.load_active_policy()
            if getattr(self._sink, "persists_policy", False):
                if row is None:
                    await self._publish_file(None, "seed")
                else:
                    await self._sync_file(row[0], row[1])
        except Exception:
            log.exception("policy seed/sync failed; serving the stored policy")
        await self.get(force=True)

    async def _publish_file(self, parent: int | None, source: str) -> int:
        from .policy_registry import publish_meta

        return int(
            await self._sink.save_policy(
                self._file_policy.model_dump(mode="json"), status="active", created_by=source,
                parent_version=parent, meta=publish_meta(self._file_policy, source),
                if_active_is=parent,
            )
        )

    @property
    def file_policy(self) -> Policy:
        return self._file_policy

    async def adopt_file(self, active_version: int, who: str) -> int:
        """Publish the policy file as the new active version on purpose (an admin chose to). Raises if the active
        version changed meanwhile. The version is marked 'file_adopt', so a later deploy does not replace it."""
        from .policy_registry import publish_meta

        note = f"Adopted from the policy file by {who[:80]}"
        version = int(await self._sink.save_policy(
            self._file_policy.model_dump(mode="json"), status="active", created_by="file_adopt",
            parent_version=active_version, meta=publish_meta(self._file_policy, "file_adopt", notes=note),
            if_active_is=active_version))
        await self.get(force=True)
        return version

    async def _sync_file(self, active_version: int, active_body: dict[str, Any]) -> None:
        """Publish the policy file as a new version when its routing content differs from the active one.

        A deploy that adds or removes a model therefore needs no manual step. A version that someone published
        on purpose (API, control plane) is never replaced this way."""
        from .policy_registry import AUTO_SOURCES, fingerprint

        if fingerprint(Policy.model_validate(active_body)) == fingerprint(self._file_policy):
            return
        origin = await self._sink.active_policy_origin()
        if origin is not None and origin[1] not in AUTO_SOURCES:
            log.warning(
                "policy file differs from active version %s, which was published by %r; not replacing it",
                origin[0], origin[1],
            )
            return
        new = await self._publish_file(active_version, "file_sync")
        log.info("policy file changed: active version is now %s (was %s)", new, active_version)

    async def get(self, force: bool = False) -> Policy:
        now = time.monotonic()
        if not force and self._loaded_at and now - self._loaded_at < self._ttl:
            return self._current
        try:
            row = await self._sink.load_active_policy()
            if row is not None:
                version, body = row
                policy = Policy.model_validate(body)
                policy.version = version
                self._current = policy
        except Exception:
            log.exception("policy refresh failed; keeping last known good")
        self._loaded_at = now
        return self._current

    async def canary(self) -> tuple[Policy, float] | None:
        """The policy being canaried and its share of requests, cached like the active policy. Any failure means
        no canary: the safe answer is the active policy."""
        now = time.monotonic()
        if self._canary_at and now - self._canary_at < self._ttl:
            return self._canary
        found: tuple[Policy, float] | None = None
        try:
            load = getattr(self._sink, "load_canary_policy", None)
            row = await load() if load else None
            if row is not None and row[2] > 0:
                version, body, share = row
                policy = Policy.model_validate(body)
                policy.version = version
                policy.status = "canary"
                found = (policy, min(share, MAX_CANARY_SHARE))
        except Exception:
            log.exception("canary policy refresh failed; serving the active policy")
        self._canary, self._canary_at = found, now
        return found
