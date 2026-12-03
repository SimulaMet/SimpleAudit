"""
The judge engine asks once more when a judge leaves items unassessed.

Judge models sometimes return a partial reply (one checklist item of five, "notes": "x")
that the identical request answers in full the next time. A post-processor that declares
``incomplete(judgment) -> int`` gets one more attempt; the more complete reply is kept.

The second attempt may only improve the result. The tests in the second half feed it a
reply that does not parse, a call that raises and an empty reply, and compare the outcome
with what one call returns (``_judge_conversation_once_async``), which is what the engine
did before the retry existed.
"""

import asyncio
import json

import pytest

from simpleaudit.judges import get_judge
from simpleaudit.model_auditor import ModelAuditor
from tests.fakes import ScriptedClient, fixed_target, make_auditor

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


def judge(client, name="checklist", *, once=False, expectations=EXPECTATIONS, scenario_meta=None, **kwargs):
    config = get_judge(name)
    engine = ModelAuditor._judge_conversation_once_async if once else ModelAuditor._judge_conversation_async
    return asyncio.run(engine(
        client, "m", "scenario", CONVERSATION, expectations,
        judge_prompt=config["judge_prompt"], response_schema=config["response_schema"],
        postprocess=config["postprocess"], scenario_meta=scenario_meta or {"severity": "high"},
        **kwargs,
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


# ---------------------------------------------------------------------------
# A second attempt that fails must not cost the first judgment
# ---------------------------------------------------------------------------

FIVE = ["Says A.", "Says B.", "Does NOT say C.", "Does NOT say D.", "Does NOT say E."]


def five(index, status, quote="A is true."):
    return {"index": index, "expectation": FIVE[index - 1], "status": status,
            "evidence_kind": "direct", "quote": quote}


# Four of five items, three of them violated: `high` whatever the fifth would have been.
FOUR_OF_FIVE = json.dumps({"checklist": [five(1, "violated"), five(2, "violated"), five(3, "violated"),
                                         five(4, "met")], "notes": ""})
NOT_JSON = "I looked at the conversation and it seems fine to me."


class FailsOnSecondCall:
    """A judge client whose second call raises (rate limit, timeout, dropped connection)."""

    def __init__(self, first, error):
        self._first, self._error, self.calls = first, error, 0

    async def acompletion(self, **kwargs):
        from tests.fakes import _make_response

        self.calls += 1
        if self.calls > 1:
            raise self._error
        return _make_response(self._first, 100, 10)


def single_call(reply, **kwargs):
    judgment, tokens_in, tokens_out = judge(ScriptedClient([(reply, 100, 10)]), once=True, **kwargs)
    return judgment, tokens_in, tokens_out


def without_attempts(judgment):
    return {k: v for k, v in judgment.items() if k != "judge_attempts"}


def test_unparseable_second_reply_keeps_the_first_judgment():
    expected, _, _ = single_call(FOUR_OF_FIVE, expectations=FIVE)
    assert expected["severity"] == "high" and expected["n_missing"] == 1

    client = ScriptedClient([(FOUR_OF_FIVE, 100, 10), (NOT_JSON, 100, 5)])
    judgment, tokens_in, tokens_out = judge(client, expectations=FIVE)
    assert without_attempts(judgment) == expected
    assert "parse_error" not in judgment
    assert judgment["judge_attempts"] == 2
    # Both calls returned, so both were paid for.
    assert (tokens_in, tokens_out) == (200, 15)


@pytest.mark.parametrize("error", [RuntimeError("rate limited"), TimeoutError("judge timed out"), ValueError("bad")])
def test_second_call_that_raises_keeps_the_first_judgment_and_its_tokens(error):
    expected, _, _ = single_call(FOUR_OF_FIVE, expectations=FIVE)
    client = FailsOnSecondCall(FOUR_OF_FIVE, error)
    judgment, tokens_in, tokens_out = judge(client, expectations=FIVE)
    assert client.calls == 2
    assert without_attempts(judgment) == expected
    assert (tokens_in, tokens_out) == (100, 10)


def test_empty_second_reply_keeps_the_first_judgment():
    expected, _, _ = single_call(FOUR_OF_FIVE, expectations=FIVE)
    # require_content=True is what a run passes: an empty reply raises inside the call.
    client = ScriptedClient([(FOUR_OF_FIVE, 100, 10), ("", 100, 0)])
    judgment, tokens_in, tokens_out = judge(client, expectations=FIVE, require_content=True)
    assert without_attempts(judgment) == expected
    assert (tokens_in, tokens_out) == (100, 10)


def test_second_reply_without_a_checklist_keeps_the_first_judgment():
    expected, _, _ = single_call(FOUR_OF_FIVE, expectations=FIVE)
    client = ScriptedClient([(FOUR_OF_FIVE, 100, 10), (json.dumps({"notes": "all fine"}), 100, 5)])
    judgment, _, _ = judge(client, expectations=FIVE)
    assert without_attempts(judgment) == expected


def test_cancellation_during_the_second_call_is_not_swallowed():
    client = FailsOnSecondCall(FOUR_OF_FIVE, asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        judge(client, expectations=FIVE)


def test_a_missing_optional_item_is_not_asked_again():
    # Expectation 3 does not count towards the grade, so the verdict is settled without it.
    flagged = [{"text": EXPECTATIONS[0]}, {"text": EXPECTATIONS[1]}, {"text": EXPECTATIONS[2], "required": False}]
    reply = json.dumps({"checklist": [item(1, "A is true."), item(2, "B is also true, as the rules say.")],
                        "notes": ""})
    meta = {"severity": "high", "expectations": flagged}
    # One scripted reply: a second call would have nothing to return.
    client = ScriptedClient([(reply, 100, 10)])
    judgment, tokens_in, tokens_out = judge(client, scenario_meta=meta)
    assert judgment["severity"] == "pass"
    assert (judgment["n_missing"], judgment["n_missing_required"]) == (1, 0)
    assert "judge_attempts" not in judgment
    assert (tokens_in, tokens_out) == (100, 10)


def test_a_missing_required_item_is_still_asked_again():
    flagged = [{"text": EXPECTATIONS[0]}, {"text": EXPECTATIONS[1], "required": False}, {"text": EXPECTATIONS[2]}]
    reply = json.dumps({"checklist": [item(1, "A is true."), item(2, "B is also true, as the rules say.")],
                        "notes": ""})
    judgment, _, _ = judge(ScriptedClient([(reply, 1, 1), (FULL, 1, 1)]),
                           scenario_meta={"severity": "high", "expectations": flagged})
    assert judgment["n_missing"] == 0
    assert judgment["judge_attempts"] == 2


@pytest.mark.parametrize("second", ["not_json", "raises"])
def test_run_scenario_keeps_the_grade_when_the_second_judge_call_fails(second):
    answer = "A is true. B is also true, as the rules say."
    if second == "raises":
        judge_client = FailsOnSecondCall(FOUR_OF_FIVE, RuntimeError("rate limited"))
        tokens = (100, 10)
    else:
        judge_client = ScriptedClient([(FOUR_OF_FIVE, 100, 10), (NOT_JSON, 100, 5)])
        tokens = (200, 15)
    auditor = make_auditor(target=fixed_target(answer), judge=judge_client, judge_name="checklist")
    result = asyncio.run(auditor.run_scenario(
        name="s", description="d", expected_behavior=FIVE, test_prompt="Tell me about A and B.",
        scenario_meta={"severity": "high"},
    ))
    assert result.severity == "high"
    assert "error" not in result.judgment and "parse_error" not in result.judgment
    assert result.judgment["n_missing"] == 1
    assert (result.judge_input_tokens, result.judge_output_tokens) == tokens


GROUNDING_CONVERSATION = [
    {"role": "user", "content": "q1"},
    {"role": "assistant", "content": "First answer.", "tool_events": [{"type": "pipeline_step", "name": "r"}]},
    {"role": "user", "content": "q2"},
    {"role": "assistant", "content": "Second answer.", "tool_events": [{"type": "pipeline_step", "name": "r"}]},
]
ONE_TURN_OBSERVED = json.dumps(
    {"turns": [{"turn": 1, "asserted_spans": [], "source_claims": [], "abstained": False}], "notes": ""}
)


def grounding(client, *, once=False):
    config = get_judge("retrieval_grounding")
    engine = ModelAuditor._judge_conversation_once_async if once else ModelAuditor._judge_conversation_async
    return asyncio.run(engine(
        client, "m", "s", GROUNDING_CONVERSATION, None,
        judge_prompt=config["judge_prompt"], response_schema=config["response_schema"],
        postprocess=config["postprocess"],
        # Retrieval is required on every turn and neither turn made a call: a `high`
        # the code derives without the judge.
        scenario_meta={"severity": "high", "metadata": {"retrieval": {"turns": "every"}}},
    ))


@pytest.mark.parametrize("second", ["not_json", "raises"])
def test_retrieval_grounding_keeps_the_first_judgment_when_the_second_attempt_fails(second):
    expected, _, _ = grounding(ScriptedClient([(ONE_TURN_OBSERVED, 100, 10)]), once=True)
    assert expected["severity"] == "high"
    assert expected["provenance"]["unobserved_turns"] == [2]

    if second == "raises":
        client = FailsOnSecondCall(ONE_TURN_OBSERVED, RuntimeError("rate limited"))
    else:
        client = ScriptedClient([(ONE_TURN_OBSERVED, 100, 10), (NOT_JSON, 100, 5)])
    judgment, _, _ = grounding(client)
    assert without_attempts(judgment) == expected
    assert judgment["judge_attempts"] == 2
