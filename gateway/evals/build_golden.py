"""Regenerate evals/golden/*.jsonl. Deterministic: the same script always writes the same files.

    uv run python evals/build_golden.py

Every fourth item of a task type is held out (never shown to the policy optimizer; ADR 0005).
"""

from __future__ import annotations

import json
from pathlib import Path

OUT = Path(__file__).parent / "golden"
SYS_SHORT = "Answer concisely."


def user(text: str, system: str | None = None) -> list[dict]:
    msgs = [{"role": "system", "content": system}] if system else []
    return [*msgs, {"role": "user", "content": text}]


def emit(task: str, rows: list[dict]) -> None:
    lines = []
    for i, r in enumerate(rows):
        r = {"id": f"{task}-{i + 1:02d}", "task_type": task, "split": "heldout" if i % 4 == 3 else "train", **r}
        lines.append(json.dumps(r, ensure_ascii=False, sort_keys=True))
    (OUT / f"{task}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(task, len(lines))


# ---- classification --------------------------------------------------------------------------------------------
SENT = [
    ("The battery lasts all week and the screen is gorgeous.", "positive"),
    ("It stopped working after two days and support never replied.", "negative"),
    ("The package arrived on Tuesday in a brown box.", "neutral"),
    ("Absolutely loved the service, we will be back!", "positive"),
    ("Terrible food, cold and bland, and the waiter was rude.", "negative"),
    ("The meeting is scheduled for 3 pm in room 204.", "neutral"),
    ("Best purchase I have made this year, works perfectly.", "positive"),
    ("I want a refund, this is a complete waste of money.", "negative"),
    ("The report contains four sections and an appendix.", "neutral"),
    ("Setup took thirty seconds and everything just worked.", "positive"),
    ("The app crashes every time I open the camera.", "negative"),
    ("The store opens at nine and closes at six on weekdays.", "neutral"),
    ("What a fantastic performance, the whole crowd stood up.", "positive"),
    ("Disappointing ending, I wasted three hours on this film.", "negative"),
    ("The train departs from platform five.", "neutral"),
    ("Friendly staff and a spotless room, highly recommended.", "positive"),
]
TOPIC = [
    ("The central bank raised interest rates by a quarter point to fight inflation.", "business"),
    ("The striker scored twice in the second half to win the cup final.", "sports"),
    ("Researchers unveiled a chip that trains neural networks with far less energy.", "technology"),
    ("Voters head to the polls on Sunday to choose a new parliament.", "politics"),
]
rows = [
    {"messages": user(f"Classify the sentiment of the text as exactly one word: positive, negative or neutral.\n\nText: {t}", SYS_SHORT),
     "checker": {"type": "choice", "expected": lab}}
    for t, lab in SENT
] + [
    {"messages": user(f"Classify the headline into exactly one word: business, sports, technology or politics.\n\nHeadline: {t}", SYS_SHORT),
     "checker": {"type": "choice", "expected": lab}}
    for t, lab in TOPIC
]
emit("classification", rows)

# ---- extraction ------------------------------------------------------------------------------------------------
PEOPLE = [("Maria Lopez", "Berlin", 1250, "2026-03-14"), ("Ken Watanabe", "Osaka", 80, "2026-07-01"),
          ("Aisha Khan", "Lahore", 4300, "2026-01-22"), ("Tom Becker", "Denver", 15, "2026-11-30"),
          ("Chloe Martin", "Lyon", 999, "2026-05-05"), ("Ivan Petrov", "Sofia", 2750, "2026-09-18"),
          ("Sara Nilsson", "Malmo", 640, "2026-02-09"), ("Diego Ramos", "Quito", 31, "2026-12-24"),
          ("Priya Nair", "Kochi", 1800, "2026-04-04"), ("Omar Haddad", "Amman", 505, "2026-08-12"),
          ("Lena Fischer", "Vienna", 7200, "2026-06-30"), ("Joao Silva", "Porto", 260, "2026-10-10")]
rows = []
for i, (name, city, amt, date) in enumerate(PEOPLE):
    sentence = [
        f"On {date}, {name} from {city} paid an invoice of {amt} dollars.",
        f"{name} ({city}) sent {amt} dollars on {date}.",
        f"Invoice dated {date}: customer {name}, located in {city}, amount due {amt} dollars.",
    ][i % 3]
    rows.append({
        "messages": user("Extract the customer name, city, amount (a number) and date (YYYY-MM-DD) from the text. "
                         "Reply with only a JSON object with keys name, city, amount, date.\n\nText: " + sentence, SYS_SHORT),
        "checker": {"type": "json_fields", "expected": {"name": name, "city": city, "amount": amt, "date": date}},
    })
emit("extraction", rows)

# ---- summarization ---------------------------------------------------------------------------------------------
EVENTS = [("Northwind Foods", "closing", "Leeds", 240), ("Acme Robotics", "opening", "Austin", 600),
          ("Blue Harbor Bank", "merging", "Halifax", 1100), ("Solar Peak", "expanding", "Phoenix", 380),
          ("Quill Media", "relocating", "Dublin", 95), ("Tidewater Shipping", "closing", "Savannah", 410),
          ("Orchard Labs", "opening", "Toronto", 150), ("Granite Steel", "expanding", "Pittsburgh", 720),
          ("Lumen Health", "merging", "Boston", 530), ("Fjord Energy", "relocating", "Bergen", 210),
          ("Copperline Telecom", "expanding", "Calgary", 340), ("Maple Logistics", "closing", "Winnipeg", 175)]
rows = []
for co, act, city, n in EVENTS:
    passage = (f"{co} said on Monday that it is {act} its operations in {city}. The decision follows a review of costs "
               f"and demand over the past year. About {n} employees are affected, and the company will hold briefings "
               f"for staff this week. A spokesperson declined to give further financial details.")
    rows.append({
        "messages": user(f"Summarize in one sentence of at most 30 words.\n\n{passage}", SYS_SHORT),
        "checker": {"type": "contains_all", "keywords": [co, city, str(n)], "max_words": 30},
    })
emit("summarization", rows)

# ---- code ------------------------------------------------------------------------------------------------------
CODE = [
    ("add", "Write a Python function add(a, b) that returns the sum of two numbers.", [[[1, 2], 3], [[-1, 1], 0], [[2.5, 2.5], 5.0]]),
    ("is_even", "Write a Python function is_even(n) that returns True when the integer n is even.", [[[2], True], [[7], False], [[0], True]]),
    ("reverse_string", "Write a Python function reverse_string(s) that returns s reversed.", [[["abc"], "cba"], [[""], ""], [["a b"], "b a"]]),
    ("factorial", "Write a Python function factorial(n) for n >= 0.", [[[0], 1], [[5], 120], [[3], 6]]),
    ("max_of_list", "Write a Python function max_of_list(xs) returning the largest item of a non-empty list without using max.", [[[[3, 9, 2]], 9], [[[-5, -2]], -2], [[[7]], 7]]),
    ("count_vowels", "Write a Python function count_vowels(s) that counts the vowels a, e, i, o, u in s, ignoring case.", [[["Hello"], 2], [["xyz"], 0], [["AEIOU"], 5]]),
    ("fib", "Write a Python function fib(n) returning the n-th Fibonacci number with fib(0)=0 and fib(1)=1.", [[[0], 0], [[1], 1], [[10], 55]]),
    ("is_palindrome", "Write a Python function is_palindrome(s) that is True when s reads the same backwards (case-sensitive).", [[["level"], True], [["abc"], False], [[""], True]]),
    ("flatten", "Write a Python function flatten(xs) that flattens a list of lists by one level.", [[[[[1], [2, 3], []]], [1, 2, 3]], [[[]], []]]),
    ("dedupe", "Write a Python function dedupe(xs) that removes duplicates from a list, keeping the first occurrence order.", [[[[1, 2, 1, 3, 2]], [1, 2, 3]], [[[]], []]]),
    ("clamp", "Write a Python function clamp(x, lo, hi) that limits x to the range [lo, hi].", [[[5, 0, 3], 3], [[-1, 0, 3], 0], [[2, 0, 3], 2]]),
    ("word_count", "Write a Python function word_count(s) returning the number of whitespace-separated words in s.", [[["a b  c"], 3], [[""], 0]]),
    ("gcd", "Write a Python function gcd(a, b) returning the greatest common divisor of two positive integers.", [[[12, 18], 6], [[7, 5], 1], [[9, 9], 9]]),
    ("sum_digits", "Write a Python function sum_digits(n) returning the sum of the decimal digits of a non-negative integer.", [[[123], 6], [[0], 0], [[999], 27]]),
]
rows = [{"messages": user(p + " Reply with only the code.", SYS_SHORT), "checker": {"type": "python", "function": fn, "tests": t}}
        for fn, p, t in CODE]
emit("code", rows)

# ---- chat (short factual answers) ---------------------------------------------------------------------------------
CHAT = [
    ("What is the capital of France?", ["paris"]), ("What is the capital of Japan?", ["tokyo"]),
    ("What is 17 plus 25?", ["42"]), ("What is 9 times 8?", ["72"]), ("How many days are in a leap year?", ["366"]),
    ("Which planet is known as the Red Planet?", ["mars"]), ("What is the chemical symbol for gold?", ["au"]),
    ("How many sides does a hexagon have?", ["6", "six"]), ("Who wrote the play Romeo and Juliet?", ["shakespeare"]),
    ("What is the boiling point of water at sea level in Celsius?", ["100"]), ("What is the largest ocean on Earth?", ["pacific"]),
    ("What is the square root of 144?", ["12", "twelve"]), ("In which continent is Egypt?", ["africa"]),
    ("What gas do plants absorb from the air for photosynthesis?", ["carbon dioxide", "co2"]),
    ("How many minutes are in two hours?", ["120"]), ("What is the opposite of 'ancient'?", ["modern", "new", "recent"]),
    ("Which is bigger, 0.5 or 0.25?", ["0.5"]), ("What is the first month of the year?", ["january"]),
    ("What do bees produce?", ["honey"]), ("What is 100 divided by 4?", ["25"]),
]
rows = [{"messages": user(q + " Answer in one short sentence.", SYS_SHORT),
         "checker": {"type": "contains_any", "keywords": a}} for q, a in CHAT]
emit("chat", rows)

# ---- agent_tool ------------------------------------------------------------------------------------------------
def tool(name: str, desc: str, props: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {"name": name, "description": desc,
            "parameters": {"type": "object", "properties": props, "required": required}}}

WEATHER = tool("get_weather", "Current weather for a city", {"city": {"type": "string"}}, ["city"])
ADD = tool("add_numbers", "Add two numbers", {"a": {"type": "number"}, "b": {"type": "number"}}, ["a", "b"])
SEARCH = tool("search_docs", "Search the documentation", {"query": {"type": "string"}}, ["query"])
CAL = tool("create_event", "Create a calendar event", {"title": {"type": "string"}, "date": {"type": "string"}}, ["title", "date"])
ALL = [WEATHER, ADD, SEARCH, CAL]
AGENT = [
    ("What's the weather like in Paris right now?", "get_weather", {"city": "Paris"}),
    ("Tell me the weather in Lagos.", "get_weather", {"city": "Lagos"}),
    ("Is it raining in Seattle?", "get_weather", {"city": "Seattle"}),
    ("What is 41 plus 1? Use the calculator tool.", "add_numbers", {"a": 41, "b": 1}),
    ("Add 7.5 and 2.5 please.", "add_numbers", {"a": 7.5, "b": 2.5}),
    ("Please sum 100 and 250.", "add_numbers", {"a": 100, "b": 250}),
    ("Look up how to rotate an API key in the docs.", "search_docs", {"query": "rotate API key"}),
    ("Search the docs for rate limits.", "search_docs", {"query": "rate limits"}),
    ("Find documentation about webhooks.", "search_docs", {"query": "webhooks"}),
    ("Put 'Team sync' on my calendar for 2026-03-02.", "create_event", {"title": "Team sync", "date": "2026-03-02"}),
    ("Schedule 'Dentist' on 2026-04-15.", "create_event", {"title": "Dentist", "date": "2026-04-15"}),
    ("Create an event called Launch on 2026-06-01.", "create_event", {"title": "Launch", "date": "2026-06-01"}),
]
rows = []
for q, name, args in AGENT:
    chk = {"type": "tool_call", "name": name, "args": {k: v for k, v in args.items() if k not in ("query",)}}
    rows.append({"messages": user(q, "You can call tools. Call the right tool."),
                 "request": {"tools": ALL, "tool_choice": "auto"}, "checker": chk})
emit("agent_tool", rows)
