"""Call the control plane from a scheduler (a Render cron job, ADR 0002).

    GATEWAY_URL=https://your-gateway.onrender.com GATEWAY_CONTROL_PLANE_TOKEN=... python scripts/tick.py tick
    GATEWAY_URL=...  GATEWAY_CONTROL_PLANE_TOKEN=...                               python scripts/tick.py check

`tick` starts a run and exits 0 when the gateway accepted it (or a run is already in progress).
`check` exits 1 when the control plane is stale (no completed run within the gateway's GATEWAY_CP_STALE_AFTER_H, default 2 hours)
or the newest run failed, so a second cron job running it turns a silent stall into a failed job that notifies you.
Standard library only: it runs on a bare Python image.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request


def call(method: str, path: str) -> tuple[int, dict]:
    base = os.environ.get("GATEWAY_URL", "").rstrip("/")
    token = os.environ.get("GATEWAY_CONTROL_PLANE_TOKEN", "")
    if not base or len(token) < 32:
        print("GATEWAY_URL and a 32+ character GATEWAY_CONTROL_PLANE_TOKEN are required", file=sys.stderr)
        raise SystemExit(2)
    if urllib.parse.urlparse(base).scheme not in ("http", "https"):  # never file:// or another scheme
        print("GATEWAY_URL must start with http:// or https://", file=sys.stderr)
        raise SystemExit(2)
    req = urllib.request.Request(base + path, method=method, headers={"authorization": f"Bearer {token}"}, data=b"" if method == "POST" else None)
    try:
        # The scheme is checked above and the address is operator configuration, not user input.
        with urllib.request.urlopen(req, timeout=60) as r:  # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read() or b"{}")
        except ValueError:
            body = {}
        return e.code, body


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "tick"
    if cmd == "tick":
        code, body = call("POST", "/internal/control-plane/tick")
        print(code, body)
        return 0 if code in (200, 202, 409) else 1  # 409: a run is already in progress, which is fine
    if cmd == "check":
        code, body = call("GET", "/internal/control-plane/status")
        if code != 200:
            print("status request failed", code, body)
            return 1
        runs = body.get("runs") or []
        if body.get("stale"):
            print(f"STALE: last completed run {body.get('last_success_at')}, expected within {body.get('stale_after_h')}h")
            return 1
        if runs and runs[0]["status"] == "failed":
            print("the newest run failed:", runs[0].get("error"))
            return 1
        print("ok, last completed run", body.get("last_success_at"))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
