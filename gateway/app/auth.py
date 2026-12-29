"""Per-call authentication: API keys (hashed, rotatable, revocable) and short-lived JWTs.

Callers send `Authorization: Bearer <credential>`:

- `gw_live_...`  an API key. Only its SHA-256 hash is stored. Keys can expire, be revoked,
                 be scoped to a list of models, and carry a per-minute rate limit. Several
                 keys may be active for one caller at once, which is how rotation works.
- `eyJ...`       a short-lived HS256 token minted by your own backend (see mint_jwt). The
                 client re-authenticates by minting a new token when it gets
                 `401 invalid_token: expired`.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import math
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from .config import Settings

log = logging.getLogger("gateway.auth")

KEY_PREFIX = "gw_live_"
_NEGATIVE_TTL_S = 10.0
_TOUCH_EVERY_S = 60.0


def generate_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def hash_key(key: str) -> str:
    # API keys are high-entropy random strings, so a fast hash is appropriate.
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


class AuthError(Exception):
    def __init__(
        self, status: int, error: str, description: str, *,
        headers: dict[str, str] | None = None, error_class: str = "unauthorized",
    ) -> None:
        super().__init__(description)
        self.status = status
        self.error = error
        self.description = description
        self.error_class = error_class
        self.headers = headers if headers is not None else self._default_headers()

    def _default_headers(self) -> dict[str, str]:
        if self.status != 401:
            return {}
        if self.error == "missing_token":
            return {"WWW-Authenticate": 'Bearer realm="llm-gateway"'}
        return {
            "WWW-Authenticate": (
                f'Bearer realm="llm-gateway", error="{self.error}", error_description="{self.description}"'
            )
        }


@dataclass
class Principal:
    name: str
    key_id: str | None
    auth_method: str  # api_key | env_key | jwt | none
    allowed_models: list[str] | None = None
    rate_limit_per_min: int | None = None
    user_id: str | None = None  # the account that owns the key (dashboard-created keys)
    eval_sampling: bool = False  # the owner agreed to have requests sampled for evaluation (ADR 0003)


# ---- JWT (HS256, no external dependency) ------------------------------------

def _b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _b64url_decode(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def mint_jwt(
    secret: str, sub: str, *, ttl_s: int = 900, models: list[str] | None = None,
    rate_limit_per_min: int | None = None, issuer: str | None = None, now: float | None = None,
) -> str:
    """Mint a short-lived token. Run this in your backend, never in the browser."""
    issued = int(now if now is not None else time.time())
    claims: dict[str, Any] = {"sub": sub, "iat": issued, "exp": issued + ttl_s}
    if models:
        claims["models"] = list(models)
    if rate_limit_per_min:
        claims["rpm"] = rate_limit_per_min
    if issuer:
        claims["iss"] = issuer
    head = _b64url(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = _b64url(json.dumps(claims, separators=(",", ":")).encode())
    sig = hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    return f"{head}.{body}.{_b64url(sig)}"


def verify_jwt(
    token: str, secret: str, *, issuer: str | None = None, now: float | None = None, leeway_s: float = 5.0
) -> dict[str, Any]:
    parts = token.split(".")
    if len(parts) != 3:
        raise AuthError(401, "invalid_token", "malformed token")
    try:
        header = json.loads(_b64url_decode(parts[0]))
        claims = json.loads(_b64url_decode(parts[1]))
        given = _b64url_decode(parts[2])
    except ValueError:
        raise AuthError(401, "invalid_token", "malformed token") from None
    if not isinstance(header, dict) or header.get("alg") != "HS256":
        raise AuthError(401, "invalid_token", "unsupported algorithm")  # also rejects alg=none
    expected = hmac.new(secret.encode(), f"{parts[0]}.{parts[1]}".encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(expected, given):
        raise AuthError(401, "invalid_token", "bad signature")
    if not isinstance(claims, dict):
        raise AuthError(401, "invalid_token", "malformed token")
    t = time.time() if now is None else now
    exp = claims.get("exp")
    if not isinstance(exp, (int, float)):
        raise AuthError(401, "invalid_token", "missing expiry")
    if t > exp + leeway_s:
        raise AuthError(401, "invalid_token", "expired", error_class="token_expired")
    nbf = claims.get("nbf")
    if isinstance(nbf, (int, float)) and t + leeway_s < nbf:
        raise AuthError(401, "invalid_token", "not yet valid")
    if issuer and claims.get("iss") != issuer:
        raise AuthError(401, "invalid_token", "wrong issuer")
    if not isinstance(claims.get("sub"), str) or not claims["sub"]:
        raise AuthError(401, "invalid_token", "missing subject")
    return claims


# ---- authenticator ----------------------------------------------------------

_USAGE_TTL_S = 15.0


class Authenticator:
    def __init__(self, settings: Settings, sink: Any) -> None:
        self._s = settings
        self._sink = sink
        # Keep only hashes of env-configured keys in memory.
        self._env_keys = {hash_key(k): name for k, name in settings.api_key_map.items()}
        self._cache: dict[str, tuple[float, dict[str, Any] | None, float]] = {}
        self._buckets: dict[str, tuple[float, float]] = {}
        self._bad: dict[str, list[float]] = {}  # failed authentications by client address
        self._quota: dict[str, int] = {}
        self._quota_day = ""
        self._usage: dict[str, dict[str, Any]] = {}  # stored usage per user, refreshed every _USAGE_TTL_S
        self._touched: dict[str, float] = {}
        self._tasks: set[asyncio.Task] = set()

    @property
    def required(self) -> bool:
        return self._s.auth_required

    def _guess_limited(self, ip: str | None) -> int | None:
        """Seconds until `ip` may try again, when it has failed too often lately."""
        limit = self._s.bad_key_limit
        if not ip or limit <= 0:
            return None
        now = time.monotonic()
        fails = [t for t in self._bad.get(ip, []) if now - t < self._s.bad_key_window_s]
        if fails:
            self._bad[ip] = fails
        else:
            self._bad.pop(ip, None)
        if len(fails) < limit:
            return None
        return max(1, math.ceil(self._s.bad_key_window_s - (now - fails[0])))

    def _note_bad(self, ip: str | None) -> None:
        if not ip or self._s.bad_key_limit <= 0:
            return
        if len(self._bad) > 10_000:  # bounded: forget everything rather than grow without limit
            self._bad.clear()
        self._bad.setdefault(ip, []).append(time.monotonic())

    async def authenticate(self, authorization: str | None, client_ip: str | None = None) -> Principal:
        if not self.required:
            return Principal("anonymous", None, "none")
        wait = self._guess_limited(client_ip)
        if wait is not None:
            raise AuthError(429, "too_many_failed_attempts", "Too many failed authentication attempts from this address. Try again later.",
                            headers={"Retry-After": str(wait)}, error_class="auth_rate_limited")
        try:
            return await self._authenticate(authorization)
        except AuthError as e:
            if e.status == 401:  # a bad or missing credential; not a store outage or a quota
                self._note_bad(client_ip)
            raise

    async def _authenticate(self, authorization: str | None) -> Principal:

        token = ""
        if authorization and authorization.lower().startswith("bearer "):
            token = authorization[7:].strip()
        if not token:
            raise AuthError(401, "missing_token", "Authorization: Bearer <credential> is required")

        if token.startswith(KEY_PREFIX):
            principal = await self._api_key(token)
        elif token.count(".") == 2 and self._s.jwt_secret:
            claims = verify_jwt(token, self._s.jwt_secret, issuer=self._s.jwt_issuer)
            models = claims.get("models")
            rpm = claims.get("rpm")
            principal = Principal(
                claims["sub"], None, "jwt",
                allowed_models=models if isinstance(models, list) else None,
                rate_limit_per_min=rpm if isinstance(rpm, int) else None,
            )
        else:
            principal = self._env_key(token)  # keys from GATEWAY_API_KEYS may have any shape

        self._check_rate(principal)
        await self._check_quota(principal)
        return principal

    async def key_still_valid(self, key_hash: str) -> bool:
        """Whether an API key (by hash) is still active, its owner enabled and it unexpired. For work that outlives the
        request that authenticated it (async jobs). Raises AuthError(503) when the credential store is unreachable."""
        rec = await self._lookup(key_hash)
        if rec is None or rec.get("status") != "active" or rec.get("user_disabled"):
            return False
        exp = rec.get("expires_at")
        if isinstance(exp, (int, float)):
            exp = datetime.fromtimestamp(exp, tz=UTC)
        return exp is None or exp > datetime.now(UTC)

    def _env_key(self, token: str) -> Principal:
        h = hash_key(token)
        for env_hash, name in self._env_keys.items():
            if hmac.compare_digest(env_hash, h):
                return Principal(name, None, "env_key")
        raise AuthError(401, "invalid_token", "unknown credential")

    # -- API keys

    async def _api_key(self, token: str) -> Principal:
        h = hash_key(token)
        rec = await self._lookup(h)
        if rec is None:
            return self._env_key(token)
        if rec.get("status") != "active" or rec.get("user_disabled"):
            raise AuthError(401, "invalid_token", "revoked", error_class="key_revoked")
        exp = rec.get("expires_at")
        if exp is not None:
            if isinstance(exp, (int, float)):
                exp = datetime.fromtimestamp(exp, tz=UTC)
            if exp <= datetime.now(UTC):
                raise AuthError(401, "invalid_token", "expired", error_class="key_expired")
        self._touch(rec["id"])
        return Principal(
            rec["name"], rec["id"], "api_key",
            allowed_models=list(rec["allowed_models"]) if rec.get("allowed_models") else None,
            rate_limit_per_min=rec.get("rate_limit_per_min"),
            user_id=rec.get("user_id"),
            eval_sampling=bool(rec.get("allow_eval_sampling")),
        )

    async def _lookup(self, key_hash: str) -> dict[str, Any] | None:
        now = time.monotonic()
        hit = self._cache.get(key_hash)
        if hit and hit[0] > now:
            return hit[1]
        try:
            rec = await self._sink.get_api_key(key_hash)
        except Exception:
            # Database unreachable: keep honoring a previously verified key, fail closed otherwise.
            if hit and hit[1] is not None:
                return hit[1]
            raise AuthError(503, "auth_unavailable", "credential store unavailable",
                            headers={}, error_class="auth_unavailable") from None
        ttl = self._s.auth_cache_ttl_s if rec is not None else _NEGATIVE_TTL_S
        self._cache[key_hash] = (now + ttl, rec, now)
        if len(self._cache) > 5000:
            self._cache.clear()
        return rec

    def _touch(self, key_id: str) -> None:
        now = time.monotonic()
        if now - self._touched.get(key_id, -1e9) < _TOUCH_EVERY_S:
            return
        self._touched[key_id] = now
        task = asyncio.create_task(self._safe_touch(key_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _safe_touch(self, key_id: str) -> None:
        try:
            await self._sink.touch_api_key(key_id)
        except Exception:  # last_used is best effort; never fail a request over it
            log.debug("touch_api_key failed", exc_info=True)

    # -- daily quota (per user, counted in this process)

    @staticmethod
    def _now() -> datetime:
        return datetime.now(UTC)

    async def _stored_usage(self, p: Principal, now: datetime) -> dict[str, Any] | None:
        """The user's usage from the stored request records, cached briefly. None when there is nothing to read it from
        (no owner, no database, or the read failed with nothing cached), and the in-process count is used instead."""
        usage_counts = getattr(self._sink, "usage_counts", None)
        if not p.user_id or usage_counts is None:
            return None
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        hit = self._usage.get(p.user_id)
        mono = time.monotonic()
        if hit and hit["day"] == day_start and mono - hit["at"] < _USAGE_TTL_S:
            return hit
        try:
            rows = await usage_counts(p.user_id, day_start, now - timedelta(days=30))
        except Exception:
            log.debug("usage read failed", exc_info=True)
            return hit if hit and hit["day"] == day_start else None  # stale numbers beat none
        if len(self._usage) > 5000:
            self._usage.clear()
        rec = {"at": mono, "day": day_start, "admitted": 0, **rows}
        self._usage[p.user_id] = rec
        return rec

    def _refuse(self, message: str, wait: int) -> AuthError:
        return AuthError(429, "quota_exceeded", message, headers={"Retry-After": str(max(1, wait))}, error_class="quota_exceeded")

    async def _check_quota(self, p: Principal) -> None:
        """Per-user limits (daily requests, 30-day requests, daily tokens). Read from the stored records when there are
        any to read, so they survive restarts and hold across instances; otherwise a per-process daily request count."""
        s = self._s
        if s.user_daily_requests <= 0 and s.user_monthly_requests <= 0 and s.user_daily_tokens <= 0:
            return
        now = self._now()
        midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        to_midnight = math.ceil((midnight - now).total_seconds())

        stored = await self._stored_usage(p, now)
        if stored is not None:
            day_req = stored["day_req"] + stored["admitted"]
            if 0 < s.user_daily_requests <= day_req:
                raise self._refuse(f"Daily limit of {s.user_daily_requests} requests reached. It resets at 00:00 UTC.", to_midnight)
            if 0 < s.user_daily_tokens <= stored["day_tok"]:
                raise self._refuse(f"Daily limit of {s.user_daily_tokens} tokens reached. It resets at 00:00 UTC.", to_midnight)
            if 0 < s.user_monthly_requests <= stored["window_req"] + stored["admitted"]:
                raise self._refuse(f"Limit of {s.user_monthly_requests} requests in 30 days reached. Older requests drop out of the window each day.", 3600)
            stored["admitted"] += 1
            return

        limit = s.user_daily_requests
        if limit <= 0:
            return
        day = now.date().isoformat()
        if day != self._quota_day:
            self._quota_day, self._quota = day, {}
        ident = p.user_id or p.key_id or p.name
        used = self._quota.get(ident, 0)
        if used >= limit:
            raise self._refuse(f"Daily limit of {limit} requests reached. It resets at 00:00 UTC.", to_midnight)
        self._quota[ident] = used + 1

    # -- rate limiting (token bucket, per instance)

    def _check_rate(self, p: Principal) -> None:
        limit = p.rate_limit_per_min or self._s.default_rate_limit_per_min
        if not limit or limit <= 0:
            return
        ident = p.key_id or p.name
        now = time.monotonic()
        tokens, last = self._buckets.get(ident, (float(limit), now))
        rate = limit / 60.0
        tokens = min(float(limit), tokens + (now - last) * rate)
        if tokens < 1.0:
            wait = math.ceil((1.0 - tokens) / rate)
            raise AuthError(
                429, "rate_limited", f"Rate limit of {limit}/min exceeded",
                headers={"Retry-After": str(wait)}, error_class="rate_limited",
            )
        self._buckets[ident] = (tokens - 1.0, now)
