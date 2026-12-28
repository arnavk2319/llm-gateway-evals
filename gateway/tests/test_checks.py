import copy

from conftest import chat, make_gateway, write_policy

from app.checks import is_refusal, latin_ratio, requested_schema, run_checks, schema_errors, score
from app.policy import QualityChecks


def rules(**kw):
    return QualityChecks(**kw)


def test_refusal_is_detected_only_at_the_start_of_a_reply():
    assert is_refusal("I'm sorry, but I can't help with that.")
    assert is_refusal("  I cannot assist with this request.")
    assert not is_refusal("The word 'sorry' means expressing regret. I can help with that.")
    assert not is_refusal("")


def test_script_check_counts_letters_not_symbols():
    assert latin_ratio("Hello, world! 123") == 1.0
    assert latin_ratio("こんにちは世界") == 0.0
    assert latin_ratio("") == 1.0


def test_schema_subset_catches_the_common_mistakes():
    schema = {
        "type": "object", "required": ["name", "age"], "additionalProperties": False,
        "properties": {"name": {"type": "string"}, "age": {"type": "integer", "minimum": 0},
                       "tags": {"type": "array", "items": {"type": "string"}, "maxItems": 2}},
    }
    assert schema_errors({"name": "a", "age": 3, "tags": ["x"]}, schema) == []
    assert any("missing age" in e for e in schema_errors({"name": "a"}, schema))
    assert any("expected integer" in e for e in schema_errors({"name": "a", "age": "3"}, schema))
    assert any("expected integer" in e for e in schema_errors({"name": "a", "age": True}, schema))
    assert any("unexpected" in e for e in schema_errors({"name": "a", "age": 1, "x": 1}, schema))
    assert any("more than 2" in e for e in schema_errors({"name": "a", "age": 1, "tags": ["a", "b", "c"]}, schema))
    assert any("below minimum" in e for e in schema_errors({"name": "a", "age": -1}, schema))


def test_requested_schema_is_read_from_response_format():
    rf = {"type": "json_schema", "json_schema": {"name": "x", "schema": {"type": "object"}}}
    assert requested_schema(rf) == {"type": "object"}
    assert requested_schema({"type": "json_object"}) is None
    assert requested_schema(None) is None


def test_run_checks_scores_and_flags_enforcement():
    r = rules(max_chars=10, max_chars_mode="enforce", refusal="observe")
    res = run_checks("I'm sorry, I cannot do that at all", [], r)
    by = {c.name: c for c in res}
    assert not by["max_chars"].passed and by["max_chars"].enforce
    assert not by["refusal"].passed and not by["refusal"].enforce
    assert score(res) == 0.0 and score([]) == 1.0


def test_json_reply_must_parse_and_match_the_requested_schema():
    r = rules()
    schema = {"type": "object", "required": ["a"], "properties": {"a": {"type": "integer"}}}
    good = {c.name: c.passed for c in run_checks('{"a": 1}', [], r, schema=schema)}
    assert good == {"refusal": True, "json_valid": True, "json_schema": True}
    bad = {c.name: c.passed for c in run_checks('{"a": "x"}', [], r, schema=schema)}
    assert bad["json_valid"] and not bad["json_schema"]
    assert not {c.name: c.passed for c in run_checks("nope", [], r, needs_json=True)}["json_valid"]


def policy_with(seed, **qc):
    p = copy.deepcopy(seed)
    p["quality_checks"] = qc
    return p


async def test_an_observed_failure_is_noted_but_the_reply_is_served(tmp_path, seed_policy_dict):
    path = write_policy(tmp_path, policy_with(seed_policy_dict, refusal="observe"))
    async with make_gateway(policy_path=path) as (c, sink):
        r = await c.post("/v1/chat/completions", json=chat("hi"), headers={"x-mock-behavior": "*=refusal"})
    assert r.status_code == 200 and r.headers["x-gateway-quality"] == "refusal:fail"
    assert any(e.kind == "quality_check" for e in sink.logs)


async def test_an_enforced_failure_falls_back_and_then_fails_when_every_model_fails(tmp_path, seed_policy_dict):
    path = write_policy(tmp_path, policy_with(seed_policy_dict, refusal="enforce"))
    async with make_gateway(policy_path=path) as (c, _):
        primary = (await c.post("/v1/chat/completions", json=chat("hi"))).headers["x-gateway-model"]
        one = await c.post("/v1/chat/completions", json=chat("hi"), headers={"x-mock-behavior": f"{primary}=refusal"})
        everywhere = await c.post("/v1/chat/completions", json=chat("hi"), headers={"x-mock-behavior": "*=refusal"})
    assert one.status_code == 200 and int(one.headers["x-gateway-attempts"]) >= 2
    assert everywhere.status_code >= 500


async def test_a_reply_over_the_length_limit_can_be_enforced(tmp_path, seed_policy_dict):
    path = write_policy(tmp_path, policy_with(seed_policy_dict, max_chars=200, max_chars_mode="enforce"))
    async with make_gateway(policy_path=path) as (c, _):
        r = await c.post("/v1/chat/completions", json=chat("hi"), headers={"x-mock-behavior": "*=long"})
    assert r.status_code >= 500


async def test_checks_can_be_switched_off(tmp_path, seed_policy_dict):
    path = write_policy(tmp_path, policy_with(seed_policy_dict, enabled=False, refusal="enforce"))
    async with make_gateway(policy_path=path) as (c, _):
        r = await c.post("/v1/chat/completions", json=chat("hi"), headers={"x-mock-behavior": "*=refusal"})
    assert r.status_code == 200 and "x-gateway-quality" not in r.headers
