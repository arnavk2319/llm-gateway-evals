"""Golden sets (ADR 0004 layer 2): versioned datasets with machine-checkable answers.

An item is one request plus a checker. Checkers are deterministic; the judge rubric is only a last resort.
`python` items execute model-written code, so they run only when the caller opts in (`allow_exec`), in a subprocess
with CPU and memory limits and an AST allowlist; otherwise they are skipped, never scored.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import resource
import subprocess
import sys
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config import GATEWAY_DIR

GOLDEN_DIR = GATEWAY_DIR / "evals" / "golden"
TASK_TYPES = ("classification", "extraction", "summarization", "code", "chat", "agent_tool")


@dataclass(frozen=True)
class GoldenItem:
    id: str
    task_type: str
    messages: list[dict[str, Any]]
    checker: dict[str, Any]
    split: str = "train"  # train | heldout
    request: dict[str, Any] = field(default_factory=dict)  # extra request fields, e.g. tools, response_format

    def payload(self) -> dict[str, Any]:
        return {"messages": self.messages, **self.request}


@dataclass
class Dataset:
    version: str
    items: list[GoldenItem]

    def for_task(self, task_type: str, split: str | None = None) -> list[GoldenItem]:
        return [i for i in self.items if i.task_type == task_type and (split is None or i.split == split)]


def load_dataset(directory: Path | None = None) -> Dataset:
    """Read every `<task_type>.jsonl`. The version is a short hash of the content, so any edit is a new version and
    scores from different versions are never mixed."""
    d = directory or GOLDEN_DIR
    h = hashlib.sha256()
    items: list[GoldenItem] = []
    for path in sorted(d.glob("*.jsonl")):
        raw = path.read_bytes()
        h.update(path.name.encode() + b"\0" + raw)
        for n, line in enumerate(raw.decode("utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                items.append(GoldenItem(
                    id=row["id"], task_type=row["task_type"], messages=row["messages"], checker=row["checker"],
                    split=row.get("split", "train"), request=row.get("request") or {},
                ))
            except (ValueError, KeyError) as e:
                raise ValueError(f"{path.name}:{n}: bad golden item ({e})") from e
    ids = [i.id for i in items]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate golden item ids")
    return Dataset(version=h.hexdigest()[:10], items=items)


# ---- checkers -------------------------------------------------------------------------------------------------

_FENCE = re.compile(r"^\s*```(?:json|python|py)?\s*\n?(.*?)\n?```\s*$", re.S)
_WS = re.compile(r"\s+")


def _norm(s: str) -> str:
    return _WS.sub(" ", re.sub(r"[^\w\s.-]", "", s.lower())).strip()


def strip_fence(text: str) -> str:
    m = _FENCE.match(text or "")
    return m.group(1) if m else (text or "")


def _tool_args(call: Any) -> tuple[str | None, dict[str, Any]]:
    fn = call.get("function", {}) if isinstance(call, dict) else {}
    raw = fn.get("arguments")
    try:
        args = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except ValueError:
        args = {}
    return fn.get("name"), args if isinstance(args, dict) else {}


# Code from a model runs only after this allowlist pass, in a child interpreter with limits (see run_python).
_FORBIDDEN_NAMES = {"open", "exec", "eval", "compile", "__import__", "getattr", "setattr", "delattr", "globals",
                    "locals", "vars", "input", "breakpoint", "exit", "quit", "memoryview"}


def code_is_allowed(src: str) -> str | None:
    """None when the source passes the allowlist, otherwise the reason it does not."""
    try:
        tree = ast.parse(src)
    except SyntaxError as e:
        return f"syntax error: {e.msg}"
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            return "imports are not allowed"
        if isinstance(node, ast.Name) and (node.id in _FORBIDDEN_NAMES or node.id.startswith("__")):
            return f"name {node.id} is not allowed"
        if isinstance(node, ast.Attribute) and node.attr.startswith("__"):
            return "dunder attributes are not allowed"
    return None


_RUNNER = """
import builtins, json, sys
src, tests, fn = json.loads(sys.stdin.read())
names = ("range len int float str bool list dict set tuple min max sum abs sorted reversed enumerate zip map filter "
         "any all round isinstance print divmod pow ord chr repr bin hex type frozenset iter next slice Exception "
         "ValueError TypeError KeyError IndexError ZeroDivisionError StopIteration object").split()
safe = {k: getattr(builtins, k) for k in names}
ns = {}
exec(compile(src, "<model>", "exec"), {"__builtins__": safe}, ns)
f = ns.get(fn)
if not callable(f):
    print(json.dumps({"ok": False, "why": "function not defined"})); sys.exit(0)
bad = 0
for args, expected in tests:
    try:
        got = f(*args)
        if got != expected and not (isinstance(got, tuple) and list(got) == expected):
            bad += 1
    except Exception:
        bad += 1
print(json.dumps({"ok": bad == 0, "why": f"{bad} of {len(tests)} tests failed" if bad else ""}))
"""


def _limits() -> None:  # runs in the child before exec; a limit the platform refuses is skipped, the timeout remains
    for which, value in ((resource.RLIMIT_CPU, 3), (resource.RLIMIT_AS, 512 * 1024 * 1024), (resource.RLIMIT_FSIZE, 0)):
        try:
            resource.setrlimit(which, (value, value))
        except (ValueError, OSError):
            pass


def run_python(src: str, fn: str, tests: list[Any], timeout_s: float = 5.0) -> tuple[bool, str]:
    why = code_is_allowed(src)
    if why:
        return False, why
    with tempfile.TemporaryDirectory() as tmp:
        try:
            p = subprocess.run(  # noqa: S603 (fixed interpreter, isolated mode, input over stdin)
                [sys.executable, "-I", "-c", _RUNNER], input=json.dumps([src, tests, fn]), capture_output=True,
                text=True, timeout=timeout_s, cwd=tmp, env={}, preexec_fn=_limits,
            )
        except subprocess.TimeoutExpired:
            return False, "timed out"
    try:
        res = json.loads(p.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return False, "crashed"
    return bool(res["ok"]), str(res["why"])


@dataclass
class CheckOutcome:
    passed: bool
    detail: str = ""
    skipped: bool = False  # not scored (for example a code item when execution is not allowed)


def check(item: GoldenItem, text: str, tool_calls: Iterable[Any] = (), *, allow_exec: bool = False) -> CheckOutcome:
    c = item.checker
    kind = c.get("type")
    text = text or ""
    calls = list(tool_calls or [])
    if kind == "choice":  # the reply, ignoring case and punctuation, starts with the expected label
        want = _norm(str(c["expected"])).rstrip(".")
        got = _norm(text).rstrip(".")
        return CheckOutcome(got == want or got.startswith(want + " "), f"got {got[:40]!r}")
    if kind == "exact":
        return CheckOutcome(_norm(text) == _norm(str(c["expected"])), "")
    if kind == "contains_all":
        missing = [k for k in c["keywords"] if _norm(str(k)) not in _norm(text)]
        ok = not missing
        if c.get("max_words") and len(text.split()) > c["max_words"]:
            return CheckOutcome(False, "too long")
        return CheckOutcome(ok, f"missing {missing}" if missing else "")
    if kind == "contains_any":
        got = _norm(text)
        return CheckOutcome(any(_norm(str(k)) in got for k in c["keywords"]), "")
    if kind == "regex":
        return CheckOutcome(bool(re.search(c["pattern"], text, re.I | re.S)), "")
    if kind == "json_fields":
        try:
            obj = json.loads(strip_fence(text).strip())
        except ValueError:
            return CheckOutcome(False, "not valid JSON")
        if not isinstance(obj, dict):
            return CheckOutcome(False, "not an object")
        for k, v in c["expected"].items():
            val = obj.get(k)
            same = (_norm(str(val)) == _norm(str(v))) if isinstance(v, str) else val == v
            if not same:
                return CheckOutcome(False, f"{k}: got {val!r}")
        return CheckOutcome(True, "")
    if kind == "tool_call":
        if not calls:
            return CheckOutcome(False, "no tool call")
        name, args = _tool_args(calls[0])
        if name != c["name"]:
            return CheckOutcome(False, f"called {name}")
        for k, v in (c.get("args") or {}).items():
            val = args.get(k)
            same = (_norm(str(val)) == _norm(str(v))) if isinstance(v, str) else val == v
            if not same:
                return CheckOutcome(False, f"arg {k}: got {val!r}")
        return CheckOutcome(True, "")
    if kind == "python":
        if not allow_exec:
            return CheckOutcome(False, "execution not allowed", skipped=True)
        ok, why = run_python(strip_fence(text), c["function"], c["tests"])
        return CheckOutcome(ok, why)
    raise ValueError(f"unknown checker {kind!r}")
