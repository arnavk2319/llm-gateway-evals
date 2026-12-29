from app.profile import build_profile
from app.schemas import ChatRequest


def req(content="hello", **kw):
    return ChatRequest(messages=[{"role": "user", "content": content}], **kw)


def test_explicit_hint_wins_with_full_confidence():
    p = build_profile(req("anything"), task_hint="code")
    assert (p.task_type, p.confidence) == ("code", 1.0)


def test_unknown_hint_is_ignored():
    p = build_profile(req("hi"), task_hint="nonsense")
    assert p.task_type == "chat"


def test_tools_mean_agent_tool():
    p = build_profile(req("hi", tools=[{"type": "function", "function": {"name": "f"}}]))
    assert p.task_type == "agent_tool" and p.needs_tools


def test_json_response_format_means_extraction():
    p = build_profile(req("pull the fields", response_format={"type": "json_object"}))
    assert p.task_type == "extraction" and p.needs_json


def test_code_markers():
    p = build_profile(req("please fix this bug in my function"))
    assert p.task_type == "code"
    assert p.confidence < 0.7  # deliberately below the default LLM-classify threshold


def test_short_max_tokens_means_classification():
    assert build_profile(req("is this spam?", max_tokens=8)).task_type == "classification"


def test_reviewer_role_defaults_to_review():
    p = build_profile(req("check this diff"), node_role="reviewer")
    assert p.task_type == "review" and p.risk == "medium"


def test_plain_chat_is_low_confidence():
    p = build_profile(req("what's up"))
    assert p.task_type == "chat" and p.confidence == 0.5


def test_quality_hint_overrides_complexity():
    assert build_profile(req("hi"), quality_hint="high").complexity == "high"
    assert build_profile(req("hi"), quality_hint="low").complexity == "low"


def _task(text: str) -> str:
    return build_profile(req(text)).task_type


def test_code_cues_catch_natural_code_requests():
    for text in (
        "Why does this throw an IndexError? for i in range(len(xs)+1): print(xs[i])",
        "Write a bash one-liner that deletes all .log files older than 7 days.",
        "Why is my SQL query doing a sequential scan even though there's an index on created_at?",
        "Fix: TypeError: 'NoneType' object is not subscriptable on line 14 of parse.py",
        "In TypeScript, how do I narrow a union type inside a switch?",
        "My React component re-renders on every keystroke. What should I check?",
    ):
        assert _task(text) == "code", text


def test_plain_chat_that_borrows_code_words_stays_chat():
    for text in (
        "What's a good way to react when a friend cancels plans last minute?",
        "I'm having a bug in my sleep schedule, any tips for waking up earlier?",
        "What function does the pancreas serve in digestion?",
        "Give me ideas for a team offsite where we implement a no-meeting day.",
        "Can you suggest some rust-proof ways to store camping gear?",
        "What should I cook for a dinner party with a java-themed coffee tasting?",
    ):
        assert _task(text) == "chat", text


def test_instructions_at_the_end_of_a_long_prompt_are_still_read():
    body = "lorem ipsum " * 3000
    assert _task(body + "\n\nPlease summarize the above.") == "summarization"
    assert _task("Please summarize the text below.\n\n" + body) == "summarization"


def test_huge_prompts_do_not_blow_up_the_cue_regexes():
    import time

    t = time.perf_counter()
    for evil in ("select " * 40000, "the function " * 30000, "xError " * 40000):
        build_profile(req(evil))
    assert time.perf_counter() - t < 1.0
