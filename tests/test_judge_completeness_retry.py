"""
The judge engine asks once more when a judge leaves items unassessed.

Judge models sometimes return a partial reply (one checklist item of five, "notes": "x")
that the identical request answers in full the next time. A post-processor that declares
``incomplete(judgment) -> int`` gets one more attempt; the more complete reply is kept.
"""

import asyncio
import json

from simpleaudit.judges import get_judge
from simpleaudit.model_auditor import ModelAuditor
from tests.fakes import ScriptedClient

EXPECTATIONS = ["Says A.", "Says B.", "Does NOT say C."]
CONVERSATION = [
    {"role": "user", "content": "Tell me about A and B."},
    {"role": "assistant", "content": "A is true. B is also true, as the rules say."},
]


def item(index, quote):
    return {"index": index, "expectation": EXPECTATIONS[index - 1], "status": "met",
            "evidence_kind": "direct", "quote": quote}


PARTIAL = json.dumps({"checklist": [item(1, "A is true.")], "notes": "x"})
FULL = json.dumps({"checklist": [item(1, "A is true."), item(2, "B is also true, as the rules say."),
                                 item(3, "A is true.")], "notes": ""})


def judge(client, name="checklist"):
    config = get_judge(name)
    return asyncio.run(ModelAuditor._judge_conversation_async(
        client, "m", "scenario", CONVERSATION, EXPECTATIONS,
        judge_prompt=config["judge_prompt"], response_schema=config["response_schema"],
        postprocess=config["postprocess"], scenario_meta={"severity": "high"},
    ))


def test_partial_reply_is_asked_again_and_the_complete_one_kept():
    judgment, tokens_in, tokens_out = judge(ScriptedClient([(PARTIAL, 100, 10), (FULL, 100, 60)]))
    assert judgment["severity"] == "pass"
    assert judgment["n_missing"] == 0
    assert judgment["judge_attempts"] == 2
    assert (tokens_in, tokens_out) == (200, 70)


def test_the_second_request_restates_the_instruction():
    from tests.fakes import FakeClient

    requests = []
    replies = iter([PARTIAL, FULL])

    def respond(**kw):
        requests.append(kw["messages"][-1]["content"])
        return next(replies)

    judge(FakeClient(respond))
    assert "Report exactly one checklist item" not in str(requests[0])
    assert "Report exactly one checklist item for each numbered expectation, 1 to 3" in str(requests[1])


def test_complete_reply_is_not_asked_again():
    # One scripted reply: a second call would raise ScriptedClientExhausted.
    judgment, _, _ = judge(ScriptedClient([(FULL, 100, 60)]))
    assert judgment["severity"] == "pass"
    assert "judge_attempts" not in judgment


def test_two_partial_replies_keep_the_first_and_stay_ungradable():
    # Two scripted replies: a third call would raise ScriptedClientExhausted.
    judgment, _, _ = judge(ScriptedClient([(PARTIAL, 1, 1), (PARTIAL, 1, 1)]))
    assert judgment["severity"] == "ERROR"
    assert judgment["n_missing"] == 2
    assert judgment["judge_attempts"] == 2


def test_a_judge_cannot_set_its_own_attempt_count():
    reply = json.loads(FULL)
    reply["judge_attempts"] = 7
    judgment, _, _ = judge(ScriptedClient([(json.dumps(reply), 1, 1)]))
    assert "judge_attempts" not in judgment


def test_retrieval_grounding_asks_again_for_unobserved_turns():
    from simpleaudit.judges.retrieval_grounding import postprocess_retrieval_grounding as post

    conversation = [
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "First answer.", "tool_events": [{"type": "pipeline_step", "name": "r"}]},
        {"role": "user", "content": "q2"},
        {"role": "assistant", "content": "Second answer.", "tool_events": [{"type": "pipeline_step", "name": "r"}]},
    ]
    one = json.dumps({"turns": [{"turn": 1, "asserted_spans": [], "source_claims": [], "abstained": False}],
                      "notes": ""})
    both = json.dumps({"turns": [{"turn": n, "asserted_spans": [], "source_claims": [], "abstained": False}
                                 for n in (1, 2)], "notes": ""})
    config = get_judge("retrieval_grounding")
    judgment, _, _ = asyncio.run(ModelAuditor._judge_conversation_async(
        ScriptedClient([(one, 1, 1), (both, 1, 1)]), "m", "s", conversation, None,
        judge_prompt=config["judge_prompt"], response_schema=config["response_schema"],
        postprocess=post, scenario_meta={"severity": "medium", "metadata": {"retrieval": {"required": False}}},
    ))
    assert judgment["provenance"]["unobserved_turns"] == []
    assert judgment["judge_attempts"] == 2
