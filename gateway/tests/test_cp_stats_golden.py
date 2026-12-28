import json

import pytest

from app.control_plane import golden
from app.control_plane.golden import GoldenItem, check, code_is_allowed, load_dataset
from app.control_plane.stats import (
    bootstrap_ci,
    diff_ci,
    length_score_correlation,
    spearman,
    summarize,
    weighted_kappa,
)

# ---- stats -----------------------------------------------------------------------------------------------

def test_bootstrap_interval_contains_the_mean_and_is_reproducible():
    xs = [1, 0, 1, 1, 0, 1, 1, 1, 0, 1] * 5
    m, lo, hi = bootstrap_ci(xs)
    assert lo <= m <= hi and 0.55 < m < 0.85
    assert bootstrap_ci(xs) == (m, lo, hi)  # seeded
    assert bootstrap_ci([0.5]) == (0.5, 0.5, 0.5) and bootstrap_ci([1, 1, 1]) == (1, 1, 1)
    with pytest.raises(ValueError):
        bootstrap_ci([])


def test_a_small_sample_is_marked_insufficient():
    assert not summarize([1, 0, 1]).sufficient
    assert summarize([1, 0] * 20).sufficient
    assert summarize([]).mean is None


def test_difference_interval_separates_clearly_different_groups():
    d, lo, hi = diff_ci([1] * 30 + [0] * 10, [1] * 10 + [0] * 30)
    assert d == pytest.approx(0.5) and lo > 0.2
    d2, lo2, hi2 = diff_ci([1, 0] * 20, [1, 0] * 20)
    assert d2 == 0 and lo2 < 0 < hi2


def test_spearman_handles_ties_and_undefined_cases():
    assert spearman([1, 2, 3, 4], [10, 20, 30, 40]) == pytest.approx(1.0)
    assert spearman([1, 2, 3, 4], [4, 3, 2, 1]) == pytest.approx(-1.0)
    assert spearman([1, 1, 1], [1, 2, 3]) is None
    assert spearman([1, 2, 2, 3], [1, 2, 2, 3]) == pytest.approx(1.0)
    assert length_score_correlation([10, 20, 30], [1, 2, 3]) == pytest.approx(1.0)


def test_weighted_kappa_is_one_for_agreement_and_low_for_disagreement():
    a = [1, 2, 3, 4, 5, 3, 2, 4]
    assert weighted_kappa(a, a) == pytest.approx(1.0)
    assert weighted_kappa([1, 1, 5, 5], [5, 5, 1, 1]) < 0
    near = weighted_kappa([1, 2, 3, 4, 5], [2, 2, 3, 4, 4])
    assert near is not None and 0.7 < near < 1.0
    assert weighted_kappa([3, 3, 3], [3, 3, 3]) is None
    assert weighted_kappa([], []) is None


# ---- golden sets -----------------------------------------------------------------------------------------

def item(checker, **kw):
    return GoldenItem(id="x", task_type="chat", messages=[], checker=checker, **kw)


def test_shipped_dataset_loads_and_has_every_task_type_and_a_heldout_slice():
    ds = load_dataset()
    assert len(ds.version) == 10
    for t in golden.TASK_TYPES:
        items = ds.for_task(t)
        assert len(items) >= 12, t
        assert ds.for_task(t, "heldout") and ds.for_task(t, "train")
    assert len({i.id for i in ds.items}) == len(ds.items)


def test_version_changes_with_content(tmp_path):
    (tmp_path / "a.jsonl").write_text(json.dumps({"id": "a1", "task_type": "chat", "messages": [], "checker": {"type": "exact", "expected": "x"}}) + "\n")
    v1 = load_dataset(tmp_path).version
    (tmp_path / "a.jsonl").write_text(json.dumps({"id": "a1", "task_type": "chat", "messages": [], "checker": {"type": "exact", "expected": "y"}}) + "\n")
    assert load_dataset(tmp_path).version != v1


def test_bad_or_duplicate_items_are_rejected(tmp_path):
    (tmp_path / "a.jsonl").write_text('{"id": "a1"}\n')
    with pytest.raises(ValueError, match="bad golden item"):
        load_dataset(tmp_path)
    row = json.dumps({"id": "d", "task_type": "chat", "messages": [], "checker": {"type": "exact", "expected": "x"}})
    (tmp_path / "a.jsonl").write_text(row + "\n" + row + "\n")
    with pytest.raises(ValueError, match="duplicate"):
        load_dataset(tmp_path)


def test_choice_checker_ignores_case_and_punctuation():
    c = item({"type": "choice", "expected": "positive"})
    assert check(c, "Positive.").passed and check(c, "positive\n").passed
    assert not check(c, "negative").passed and not check(c, "It is positive overall").passed


def test_keyword_regex_and_json_checkers():
    assert check(item({"type": "contains_any", "keywords": ["paris"]}), "It is Paris.").passed
    assert not check(item({"type": "contains_all", "keywords": ["Acme", "Leeds"], "max_words": 5}), "Acme closes Leeds plant after review of costs").passed
    assert check(item({"type": "contains_all", "keywords": ["Acme", "Leeds"], "max_words": 8}), "Acme closes the Leeds plant").passed
    assert check(item({"type": "regex", "pattern": r"\b42\b"}), "the answer is 42").passed
    j = item({"type": "json_fields", "expected": {"name": "Ann Lee", "amount": 5}})
    assert check(j, '```json\n{"name": "ann lee", "amount": 5, "x": 1}\n```').passed
    assert not check(j, '{"name": "Ann Lee", "amount": "5"}').passed
    assert not check(j, "not json").passed


def test_tool_call_checker_compares_name_and_arguments():
    c = item({"type": "tool_call", "name": "get_weather", "args": {"city": "Paris"}})
    call = {"function": {"name": "get_weather", "arguments": '{"city": "paris"}'}}
    assert check(c, "", [call]).passed
    assert not check(c, "", []).passed
    assert not check(c, "", [{"function": {"name": "other", "arguments": "{}"}}]).passed
    assert not check(c, "", [{"function": {"name": "get_weather", "arguments": '{"city": "Rome"}'}}]).passed


def test_code_runs_only_when_allowed_and_dangerous_code_is_refused():
    c = item({"type": "python", "function": "add", "tests": [[[1, 2], 3], [[0, 0], 0]]})
    good = "```python\ndef add(a, b):\n    return a + b\n```"
    skipped = check(c, good)
    assert skipped.skipped and not skipped.passed
    assert check(c, good, allow_exec=True).passed
    assert not check(c, "def add(a, b):\n    return a - b", allow_exec=True).passed
    for bad in ("import os\ndef add(a,b):\n    return 0", "def add(a,b):\n    return open('/etc/passwd')",
                "def add(a,b):\n    return ().__class__", "def add(a,b):\n    return eval('1')"):
        assert code_is_allowed(bad) is not None
        assert not check(c, bad, allow_exec=True).passed
    loop = "def add(a, b):\n    while True:\n        pass"
    out = check(c, loop, allow_exec=True)
    assert not out.passed and out.detail in ("timed out", "crashed")


def test_every_shipped_checker_is_well_formed():
    for it in load_dataset().items:
        t = it.checker["type"]
        assert t in {"choice", "exact", "contains_all", "contains_any", "regex", "json_fields", "tool_call", "python"}
        check(it, "", [], allow_exec=False)  # must not raise on an empty reply
