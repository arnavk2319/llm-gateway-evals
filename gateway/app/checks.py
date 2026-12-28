"""Reply quality checks (issue #21, ADR 0004 layer 1): deterministic validators over a reply.

Pure functions, no I/O. The hot path runs them on non-streamed replies (`enforce` checks may trigger a fallback;
`observe` checks only leave a note), and the control plane runs the same functions over captured content so
validator scores and judge scores are comparable.

Refusal detection is heuristic. It defaults to `observe` because a wrong `enforce` causes fallback storms.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

# Phrases a model uses when it declines. Matched near the start of the reply only, to avoid flagging a reply that
# merely quotes or discusses refusals.
_REFUSAL = re.compile(
    r"^\W*(?:i(?:'m| am)? (?:sorry|unable|not able)|i can(?:'|no)t (?:help|assist|comply|do that|provide)|"
    r"i (?:won't|will not) (?:be able to )?(?:help|assist|provide)|as an ai(?: language model)?,? i (?:can(?:'|no)t|am unable)|"
    r"(?:sorry|apologies),? (?:but )?i (?:can(?:'|no)t|am unable))",
    re.I,
)

LATIN_RANGES = ((0x0000, 0x024F), (0x1E00, 0x1EFF), (0x2000, 0x206F))


@dataclass
class CheckResult:
    name: str
    passed: bool
    detail: str = ""
    enforce: bool = False  # a failure of an enforced check makes the reply unacceptable

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "passed": self.passed, "detail": self.detail, "enforce": self.enforce}


def reply_text(body: dict[str, Any] | None) -> tuple[str, list[Any]]:
    """The text and tool calls of the first choice of a chat completion body."""
    try:
        msg = (body or {})["choices"][0]["message"]
    except (KeyError, IndexError, TypeError):
        return "", []
    content = msg.get("content")
    text = content if isinstance(content, str) else ""
    calls = msg.get("tool_calls") or []
    return text, calls if isinstance(calls, list) else []


def is_refusal(text: str) -> bool:
    return bool(_REFUSAL.match(text.strip()[:200])) if text else False


def latin_ratio(text: str) -> float:
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return 1.0
    latin = sum(1 for c in letters if any(lo <= ord(c) <= hi for lo, hi in LATIN_RANGES))
    return latin / len(letters)


# ---- a small JSON Schema subset ------------------------------------------------------------------------------

_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,), "integer": (int,), "number": (int, float), "boolean": (bool,),
    "array": (list,), "object": (dict,), "null": (type(None),),
}


def schema_errors(value: Any, schema: dict[str, Any], path: str = "$", depth: int = 0) -> list[str]:
    """Validate against the common subset: type, enum, required, properties, additionalProperties=false,
    items, minItems/maxItems, minimum/maximum, minLength/maxLength. Unknown keywords are ignored."""
    if depth > 12 or not isinstance(schema, dict):
        return []
    errs: list[str] = []
    t = schema.get("type")
    if t is not None:
        names = t if isinstance(t, list) else [t]
        ok = False
        for n in names:
            kinds = _TYPES.get(n)
            if kinds is None or (isinstance(value, kinds) and not (isinstance(value, bool) and n in ("integer", "number"))):
                ok = True
        if not ok:
            return [f"{path}: expected {'/'.join(names)}"]
    if "enum" in schema and value not in schema["enum"]:
        errs.append(f"{path}: not one of the allowed values")
    if isinstance(value, dict):
        for k in schema.get("required", []) or []:
            if k not in value:
                errs.append(f"{path}: missing {k}")
        props = schema.get("properties") or {}
        for k, sub in props.items():
            if k in value:
                errs += schema_errors(value[k], sub, f"{path}.{k}", depth + 1)
        if schema.get("additionalProperties") is False:
            extra = [k for k in value if k not in props]
            if extra:
                errs.append(f"{path}: unexpected {extra[0]}")
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errs.append(f"{path}: fewer than {schema['minItems']} items")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errs.append(f"{path}: more than {schema['maxItems']} items")
        if isinstance(schema.get("items"), dict):
            for i, item in enumerate(value[:200]):
                errs += schema_errors(item, schema["items"], f"{path}[{i}]", depth + 1)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errs.append(f"{path}: below minimum")
        if "maximum" in schema and value > schema["maximum"]:
            errs.append(f"{path}: above maximum")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errs.append(f"{path}: too short")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errs.append(f"{path}: too long")
    return errs[:10]


def requested_schema(response_format: dict[str, Any] | None) -> dict[str, Any] | None:
    rf = response_format or {}
    if rf.get("type") != "json_schema":
        return None
    js = rf.get("json_schema")
    sch = js.get("schema") if isinstance(js, dict) else None
    return sch if isinstance(sch, dict) else None


# ---- the checks ----------------------------------------------------------------------------------------------

def run_checks(
    text: str,
    tool_calls: list[Any],
    rules: Any,
    *,
    needs_json: bool = False,
    schema: dict[str, Any] | None = None,
) -> list[CheckResult]:
    """`rules` is the policy's QualityChecks (duck-typed: max_chars, min_chars, script, refusal, json_schema)."""
    out: list[CheckResult] = []
    if rules.max_chars is not None:
        out.append(CheckResult("max_chars", len(text) <= rules.max_chars, f"{len(text)} chars",
                               rules.max_chars_mode == "enforce"))
    if rules.min_chars:
        ok = len(text) >= rules.min_chars or bool(tool_calls)
        out.append(CheckResult("min_chars", ok, f"{len(text)} chars", rules.min_chars_mode == "enforce"))
    if rules.script == "latin":
        r = latin_ratio(text)
        out.append(CheckResult("script", r >= 0.8, f"latin {r:.2f}", rules.script_mode == "enforce"))
    if rules.refusal != "off":
        out.append(CheckResult("refusal", not is_refusal(text), "reply opens with a refusal",
                               rules.refusal == "enforce"))
    if (needs_json or schema) and text and not tool_calls:
        try:
            parsed = json.loads(text)
        except ValueError:
            out.append(CheckResult("json_valid", False, "not valid JSON", True))
        else:
            out.append(CheckResult("json_valid", True, "", True))
            if schema and rules.json_schema != "off":
                errs = schema_errors(parsed, schema)
                out.append(CheckResult("json_schema", not errs, "; ".join(errs[:3]), rules.json_schema == "enforce"))
    return out


def failed_enforced(results: list[CheckResult]) -> list[CheckResult]:
    return [r for r in results if r.enforce and not r.passed]


def score(results: list[CheckResult]) -> float:
    """Fraction of checks passed (1.0 when there are none)."""
    return sum(1 for r in results if r.passed) / len(results) if results else 1.0
