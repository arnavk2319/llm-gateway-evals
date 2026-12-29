"""The classifier-tier benchmark (ticket #68): the accounting, not the models."""

from app.control_plane.golden import GoldenItem
from bench.classifier_eval import decide, evaluate, load_natural, rules_profile


def item(i, task, text, **req):
    return GoldenItem(id=i, task_type=task, messages=[{"role": "user", "content": text}], checker={}, request=req)


ITEMS = [
    item("a", "classification", "Classify this: great"),         # a cue word: rules are sure and right
    item("b", "classification", "Is this review positive?"),     # no cue: rules say chat, unsure, wrong
    item("c", "chat", "Tell me a story"),                        # rules say chat, unsure, right
]


async def test_the_accounting_splits_sure_from_unsure_and_counts_what_the_classifier_changes():
    rep = await evaluate(ITEMS, 0.7)
    c = rep["classification"]
    assert c["n"] == 2 and c["rules_accuracy"] == 0.5 and c["below_threshold"] == 0.5
    assert c["accuracy_when_sure"] == 1.0 and c["accuracy_when_unsure"] == 0.0
    assert rep["chat"]["below_threshold"] == 1.0  # every plain chat prompt would trigger a classifier call

    async def oracle(it):
        return it.task_type

    withclf = await evaluate(ITEMS, 0.7, oracle)
    assert withclf["classification"]["classifier_accuracy"] == 1.0 and withclf["ALL"]["classifier_calls"] == 2

    async def broken(it):
        return None

    failed = await evaluate(ITEMS, 0.7, broken)
    assert failed["classification"]["classifier_accuracy"] == 0.5 and failed["classification"]["classifier_failed"] == 1


async def test_a_classifier_cannot_change_what_the_rules_were_sure_about():
    async def wrong(it):
        return "code"

    rep = await evaluate([item("a", "classification", "Classify this: great")], 0.7, wrong)
    assert rep["classification"]["classifier_accuracy"] == 1.0 and rep["classification"]["classifier_calls"] == 0


async def test_the_decision_is_off_when_it_cannot_help_and_asks_for_a_live_run_when_it_might():
    rep = await evaluate(ITEMS, 0.7)
    d = decide(rep)
    assert d["classification"] == "needs a live run" and d["chat"] == "off"

    async def oracle(it):
        return it.task_type

    live = decide(await evaluate(ITEMS, 0.7, oracle), live=True)
    assert live["classification"] == "on" and live["chat"] == "off"  # no gain on chat, where rules were already right


def test_the_natural_set_covers_every_task_type_and_the_profile_is_deterministic():
    items = load_natural()
    assert len(items) == 76 and {i.task_type for i in items} == {"classification", "extraction", "summarization", "code", "chat", "agent_tool"}
    assert rules_profile(items[0]) == rules_profile(items[0])
