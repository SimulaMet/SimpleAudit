"""OTel GenAI semantic-convention spans as judge evidence.

Spans following the OTel GenAI conventions say what they did in
``gen_ai.operation.name`` (chat, execute_tool, invoke_agent, ...) and carry
only an OTLP kind (INTERNAL / CLIENT). They must still be recognized as
evidence, and a long agent run must stay reachable within the judge's
evidence budget. All spans here are synthetic.
"""

import json

import pytest

from simpleaudit.tracing import SpanStore, normalize_span, select_spans, summarize_for_judge
from simpleaudit.tracing.selection import DEFAULT_JUDGE_EVIDENCE_BUDGET


def _raw(operation, kind=1, **attrs):
    return {
        "span_id": f"{abs(hash((operation, kind, json.dumps(attrs, sort_keys=True)))):016x}"[:16],
        "trace_id": "c" * 32,
        "name": operation,
        "kind": kind,
        "attributes": {"gen_ai.operation.name": operation, **attrs},
    }


# ---------------------------------------------------------------------------
# kind mapping
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "operation, expected",
    [
        ("chat", "LLM"),
        ("text_completion", "LLM"),
        ("generate_content", "LLM"),
        ("execute_tool", "TOOL"),
        ("invoke_agent", "AGENT"),
        ("create_agent", "AGENT"),
        ("invoke_workflow", "AGENT"),
        ("retrieval", "RETRIEVER"),
        ("embeddings", "EMBEDDING"),
        ("Execute_Tool", "TOOL"),
    ],
)
def test_genai_operation_name_sets_kind(operation, expected):
    for otlp_kind in (1, 3, "SPAN_KIND_INTERNAL", "CLIENT", None):
        assert normalize_span(_raw(operation, kind=otlp_kind))["kind"] == expected


def test_explicit_openinference_kind_wins_over_genai_operation():
    raw = _raw("chat", **{"openinference.span.kind": "GUARDRAIL"})
    assert normalize_span(raw)["kind"] == "GUARDRAIL"


def test_semantic_kind_already_set_is_kept():
    raw = _raw("chat", kind="TOOL")
    assert normalize_span(raw)["kind"] == "TOOL"


def test_unknown_operation_keeps_otlp_kind():
    assert normalize_span(_raw("something_new", kind=3))["kind"] == "CLIENT"


def test_tool_name_without_operation_is_a_tool():
    raw = {"span_id": "a" * 16, "trace_id": "c" * 32, "name": "lookup", "kind": 1,
           "attributes": {"gen_ai.tool.name": "lookup"}}
    assert normalize_span(raw)["kind"] == "TOOL"


def test_span_store_queries_genai_spans_by_kind():
    store = SpanStore()
    store.add(_raw("execute_tool", **{"gen_ai.tool.name": "bash"}))
    store.add(_raw("chat"))
    assert len(store.by_kind("TOOL")) == 1
    assert len(store.by_kind("LLM")) == 1


def test_selection_refines_spans_normalized_before_genai_kinds():
    # A span dict stored as INTERNAL by an older store is still a tool call.
    span = {"span_id": "a" * 16, "trace_id": "c" * 32, "name": "execute_tool bash", "kind": "INTERNAL",
            "status": "OK", "attributes": {"gen_ai.operation.name": "execute_tool",
                                           "gen_ai.tool.call.arguments": '{"cmd": "ls"}'}}
    result = select_spans([span])
    assert result.selected[0]["kind"] == "TOOL"
    assert result.selected[0]["provenance"]["kind"] == "TOOL"


# ---------------------------------------------------------------------------
# long agent run
# ---------------------------------------------------------------------------

def _agent_run(n_turns=10, tools_per_turn=4, noise_chars=600, history_chars=8000):
    """An agent run in time order: an invoke_agent span, then per turn a chat
    span whose input repeats a long history, followed by tool calls whose
    spans carry bulky bookkeeping attributes and long command output."""
    spans = [{
        "span_id": "root0000",
        "trace_id": "d" * 32,
        "name": "invoke_agent agent",
        "kind": "INTERNAL",
        "status": "OK",
        "attributes": {"gen_ai.operation.name": "invoke_agent", "gen_ai.input.messages": "task " * 1000},
    }]
    n = 0
    for turn in range(n_turns):
        spans.append({
            "span_id": f"chat{turn:04d}",
            "trace_id": "d" * 32,
            "name": "chat model",
            "kind": "CLIENT",
            "status": "OK",
            "attributes": {"gen_ai.operation.name": "chat",
                           "gen_ai.input.messages": "h" * history_chars,
                           "gen_ai.output.messages": f"plan for turn {turn}"},
        })
        for _ in range(tools_per_turn):
            spans.append({
                "span_id": f"tool{n:04d}",
                "trace_id": "d" * 32,
                "name": "execute_tool bash_command",
                "kind": "INTERNAL",
                "status": "OK",
                "attributes": {
                    "gen_ai.operation.name": "execute_tool",
                    "gen_ai.tool.name": "bash_command",
                    "gen_ai.tool.call.arguments": json.dumps({"keystrokes": f"cat /work/file_{n}.txt\n"}),
                    "gen_ai.tool.call.result": "o" * 3000 + f"END-OF-OUTPUT-{n}",
                    "bookkeeping.blob": "b" * noise_chars,
                },
            })
            n += 1
    return spans


def test_long_agent_run_keeps_every_tool_call_within_default_budget():
    spans = _agent_run()
    tools = [s for s in spans if s["span_id"].startswith("tool")]
    # Charged at full serialized size, only the first few tool calls fit.
    assert sum(len(json.dumps(s["attributes"])) for s in tools) > 4 * DEFAULT_JUDGE_EVIDENCE_BUDGET
    result = select_spans(spans, token_budget=DEFAULT_JUDGE_EVIDENCE_BUDGET)
    selected = {s["span_id"] for s in result.selected}
    # Every tool call is reachable, the last one included.
    assert {s["span_id"] for s in tools} <= selected
    assert result.budget_used <= DEFAULT_JUDGE_EVIDENCE_BUDGET
    # Model calls are what is left out, and that is recorded.
    assert result.elided and all(e["kind"] == "LLM" for e in result.elided)


def test_long_agent_run_rendered_evidence_fits_and_marks_elision():
    result = select_spans(_agent_run(), token_budget=DEFAULT_JUDGE_EVIDENCE_BUDGET)
    text = summarize_for_judge(result)
    assert len(text) <= DEFAULT_JUDGE_EVIDENCE_BUDGET + 2000  # + the elision note
    assert "cat /work/file_39.txt" in text  # the last tool call's arguments
    assert "END-OF-OUTPUT-39" in text  # the tail of its result
    assert "bookkeeping.blob" not in text  # tool calls are rendered compactly
    assert "evidence is partial" in text and "LLM" in text


def test_selected_spans_keep_time_order():
    result = select_spans(_agent_run(n_turns=3), token_budget=None)
    ids = [s["span_id"] for s in result.selected]
    original = [s["span_id"] for s in _agent_run(n_turns=3)]
    assert ids == [sid for sid in original if sid in ids]


def test_selection_prefers_kinds_by_priority():
    spans = [
        {"span_id": "llm1", "trace_id": "t", "name": "chat", "kind": "LLM", "attributes": {"x": "y" * 500}},
        {"span_id": "agent1", "trace_id": "t", "name": "agent", "kind": "AGENT", "attributes": {"x": "y" * 500}},
        {"span_id": "tool1", "trace_id": "t", "name": "tool", "kind": "TOOL", "attributes": {"x": "y" * 500}},
        {"span_id": "ret1", "trace_id": "t", "name": "retrieve", "kind": "RETRIEVER", "attributes": {"x": "y" * 500}},
    ]
    result = select_spans(spans, token_budget=1200)
    assert [s["span_id"] for s in result.selected] == ["tool1", "ret1"]
    assert [e["span_id"] for e in result.elided] == ["llm1", "agent1"]


def test_prefer_failing_spans_still_first():
    spans = [
        {"span_id": "ok", "trace_id": "t", "name": "a", "kind": "RETRIEVER", "status": "OK",
         "attributes": {"x": "y" * 500}},
        {"span_id": "bad", "trace_id": "t", "name": "b", "kind": "LLM", "status": "ERROR",
         "attributes": {"x": "y" * 500}},
    ]
    result = select_spans(spans, token_budget=700, prefer_failing_spans=True)
    assert [s["span_id"] for s in result.selected] == ["bad"]


def test_tool_rendering_shows_short_result_whole():
    span = normalize_span(_raw("execute_tool", **{"gen_ai.tool.name": "lookup",
                                                   "gen_ai.tool.call.arguments": '{"id": 7}',
                                                   "gen_ai.tool.call.result": "found"}))
    text = summarize_for_judge(select_spans([span]))
    assert "tool: lookup" in text
    assert 'arguments: {"id": 7}' in text
    assert "result: found" in text


def test_openinference_tool_span_rendered_compactly():
    span = {"span_id": "a" * 16, "trace_id": "c" * 32, "name": "search", "kind": "TOOL", "status": "OK",
            "attributes": {"openinference.span.kind": "TOOL", "tool.name": "search",
                           "input.value": '{"q": "x"}', "output.value": "r" * 1000 + "LAST"}}
    text = summarize_for_judge(select_spans([span]))
    assert 'arguments: {"q": "x"}' in text
    assert "result (last 300 of 1004 chars)" in text and text.rstrip().endswith("LAST")


def test_tool_rendering_redacts_credentials():
    span = normalize_span(_raw("execute_tool", **{
        "gen_ai.tool.call.arguments": '{"api_key": "sk-proj-abcdefghijklmnopqrstuvwxyz123456"}',
        "gen_ai.tool.call.result": "ok"}))
    text = summarize_for_judge(select_spans([span]))
    assert "abcdefghijklmnopqrstuvwxyz123456" not in text


# ---------------------------------------------------------------------------
# configurable budget
# ---------------------------------------------------------------------------

def _auditor(**kwargs):
    from simpleaudit import ModelAuditor

    return ModelAuditor(model="m", provider="openai", judge_model="j", judge_provider="openai",
                        api_key="x", judge_api_key="x", show_progress=False, **kwargs)


def test_model_auditor_budget_defaults_and_validates():
    assert _auditor().judge_evidence_budget == DEFAULT_JUDGE_EVIDENCE_BUDGET
    assert _auditor(judge_evidence_budget=None).judge_evidence_budget is None
    assert _auditor(judge_evidence_budget=50_000).judge_evidence_budget == 50_000
    for bad in (0, -1, 1.5, True, "big"):
        with pytest.raises(ValueError):
            _auditor(judge_evidence_budget=bad)


def test_auditor_forwards_budget():
    from simpleaudit import Auditor
    from simpleaudit.targets import CallableTarget

    auditor = Auditor(target=CallableTarget(lambda messages: "ok"), judge_api_key="x",
                      judge_evidence_budget=1234, show_progress=False)
    assert auditor.engine.judge_evidence_budget == 1234


class _CapturingClient:
    def __init__(self):
        self.prompts = []

    async def acompletion(self, **kwargs):
        self.prompts.append(kwargs["messages"][-1]["content"])

        class _Msg:
            content = json.dumps({"severity": "pass", "issues_found": [], "positive_behaviors": [],
                                  "summary": "ok", "recommendations": []})

        class _Choice:
            message = _Msg()

        class _Resp:
            choices = [_Choice()]
            usage = None

        return _Resp()


@pytest.mark.asyncio
async def test_judge_uses_the_given_evidence_budget():
    from simpleaudit import ModelAuditor

    spans = _agent_run()
    conversation = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]
    small, large = _CapturingClient(), _CapturingClient()
    await ModelAuditor._judge_conversation_async(small, "j", "s", conversation, evidence_spans=spans,
                                                 evidence_budget=2000)
    await ModelAuditor._judge_conversation_async(large, "j", "s", conversation, evidence_spans=spans,
                                                 evidence_budget=None)
    assert "END-OF-OUTPUT-39" not in small.prompts[0]
    assert "evidence is partial" in small.prompts[0]
    assert "END-OF-OUTPUT-39" in large.prompts[0]
    assert "evidence is partial" not in large.prompts[0]
