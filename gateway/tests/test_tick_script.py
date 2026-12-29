"""scripts/tick.py: the scheduler's entry points and their exit codes."""

import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("tick_script", Path(__file__).resolve().parents[1] / "scripts" / "tick.py")
tick = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tick)


def fake(monkeypatch, code, body):
    monkeypatch.setattr(tick, "call", lambda method, path: (code, body))


def test_tick_accepts_started_and_busy_but_not_errors(monkeypatch):
    for code, want in ((202, 0), (200, 0), (409, 0), (401, 1), (503, 1)):
        fake(monkeypatch, code, {})
        assert tick.main(["tick"]) == want


def test_check_fails_when_stale_or_the_last_run_failed(monkeypatch):
    fake(monkeypatch, 200, {"stale": False, "last_success_at": "2026-01-01T00:00:00+00:00", "runs": [{"status": "completed"}]})
    assert tick.main(["check"]) == 0
    fake(monkeypatch, 200, {"stale": True, "last_success_at": None, "stale_after_h": 2.0, "runs": []})
    assert tick.main(["check"]) == 1
    fake(monkeypatch, 200, {"stale": False, "last_success_at": "x", "runs": [{"status": "failed", "error": "boom"}]})
    assert tick.main(["check"]) == 1
    fake(monkeypatch, 500, {})
    assert tick.main(["check"]) == 1


def test_missing_configuration_is_a_usage_error(monkeypatch):
    monkeypatch.delenv("GATEWAY_URL", raising=False)
    try:
        tick.call("GET", "/x")
    except SystemExit as e:
        assert e.code == 2


def test_only_http_addresses_are_accepted(monkeypatch):
    monkeypatch.setenv("GATEWAY_URL", "file:///etc/passwd")
    monkeypatch.setenv("GATEWAY_CONTROL_PLANE_TOKEN", "x" * 32)
    try:
        tick.call("GET", "/x")
    except SystemExit as e:
        assert e.code == 2
