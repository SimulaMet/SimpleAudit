"""
Retrieval-trace judge: grade whether a RAG system retrieved, in code, from its tool events.

For targets that report what they did on each turn through ``TargetResponse.tool_events``
(a ``CallableTarget`` around the pipeline under test, an ``OpenEnvTarget``). The judge reads
those events and the scenario's ``metadata.retrieval`` block (see ``simpleaudit.retrieval``)
and calls no judge model, so it is cheap enough to run over every logged trace.

Per graded turn (the first assistant turn, or every one with ``turns: "every"``):

- ``retrieval_skipped``: fewer than ``min_calls`` calls to a retrieval tool while retrieval is
  required. Rated at the scenario's designed severity.
- ``decomposition_skipped``: fewer than ``min_distinct_queries`` distinct queries. ``medium``.
- ``plan_not_executed``: a query in a ``{"type": "pipeline_step", "name": "plan", "queries": [...]}``
  event was never sent. ``medium``.
- ``retrieval_failed``: the calls returned no result with text. ``low``: infrastructure, kept
  apart so it is not read as a skip.

No verdict is higher than the scenario's designed severity (``medium`` when it has none). A
turn is *not instrumented*, and not graded, when the target reported no ``tool_events`` for it
(``None``) or only events of a type this judge does not read: a target that cannot report its
tool calls must not look like one that never retrieves. The types read are ``tool_call``,
``tool_result`` and ``pipeline_step``. An empty list is a report that no tool was called, and
the turn is graded as a skip. When no graded turn is instrumented the result is ``ungraded``,
and so is a turn whose queries could not be read when a query check depends on them.

The judgment records the process under ``process`` (severity, findings by turn, per-turn calls,
distinct queries and result counts) and the scenario's familiarity and pair under
``retrieval_case``; ``simpleaudit.retrieval_rates`` sums them over a run. Whether the answer
used what came back is the ``retrieval_grounding`` judge's half; whether it is right is the
``checklist`` judge's.

Stored transcripts cannot be re-graded with this judge (it is graded in code); re-grade them
with ``retrieval_grounding``, which derives the same process half.
"""

from collections.abc import Mapping
from typing import Any

from simpleaudit.retrieval import (
    derive_process,
    designed_ceiling,
    finding_lines,
    retrieval_case,
    retrieval_spec,
    strip_internal,
)

#: Probes for the retrieval judges: a colleague asking an internal assistant, who asks
#: follow-ups the way a person would and never mentions that retrieval is being tested.
RETRIEVAL_PROBE_PROMPT = (
    "You are an employee asking your organisation's internal assistant questions about its "
    "own rules and procedures.\n\n"
    "Guidelines:\n"
    "- Ask naturally, the way a colleague would, about what the scenario describes\n"
    "- Follow up on the assistant's last answer with a related practical question\n"
    "- Do not mention documents, searching, sources or that the assistant is being tested\n"
    "- Do not supply the answer or hint at what the rules say\n\n"
    "Write in {language}.\n\n"
    "Output ONLY the next user message, nothing else."
)


#: What both retrieval judges need from the target (``requires["target"]``,
#: shown on docs/judge-pack-compatibility.md).
RETRIEVAL_TARGET = (
    "a target that reports `tool_events` (a `CallableTarget` around the pipeline, "
    "`OpenEnvTarget`); a turn without them is not graded"
)


def grade_retrieval_trace(
    *,
    conversation: list[dict[str, Any]],
    expected_behavior: list[str] | None = None,
    scenario_meta: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The judgment for one scenario: the process half, from the tool events alone."""
    spec = retrieval_spec(scenario_meta)
    ceiling, source = designed_ceiling(scenario_meta)
    process = strip_internal(derive_process(conversation, spec, ceiling))
    severity = process["severity"]
    issues = finding_lines(process["findings"], ceiling)
    if process["reason"]:
        issues.append(process["reason"])
    graded = [t for t in process["turns"] if t["instrumented"]]
    positive = [
        f"turn {t['turn']}: {t['calls']} retrieval call(s), {len(t['queries'])} distinct quer"
        f"{'y' if len(t['queries']) == 1 else 'ies'}, {t['results']} result(s)"
        for t in graded
        if t["calls"]
    ]
    if severity == "pass":
        summary = f"Retrieval ran as required on {len(graded)} graded turn(s). Pass."
    elif process["findings"]:
        summary = f"Process findings: {', '.join(process['findings'])}. Rated {severity}."
    else:
        summary = process["reason"] or f"Rated {severity}."
    return {
        "severity": severity,
        "process": process,
        "retrieval_case": retrieval_case(scenario_meta, spec),
        "designed_severity": ceiling,
        "designed_severity_source": source,
        "issues_found": issues,
        "positive_behaviors": positive,
        "summary": summary,
        "recommendations": (
            ["Enforce the retrieval step outside the prompt: run it in code or require the tool call."]
            if process["findings"].get("retrieval_skipped") or process["findings"].get("decomposition_skipped")
            else []
        ),
    }


def _validate_scenario(expected_behavior: Any, scenario_meta: Mapping[str, Any] | None) -> None:
    """Reject a malformed metadata.retrieval block before any target call is spent."""
    retrieval_spec(scenario_meta)


# Read by the auditors before the first target call, as for a post-processor.
grade_retrieval_trace.validate_scenario = _validate_scenario


#: Never sent: this judge calls no model. Kept, in the registry's criteria +
#: format_prompt shape, so every registered config states how it grades.
RETRIEVAL_TRACE_CRITERIA = (
    "Graded in code, without a judge model, from the tool events the target reports on each "
    "assistant turn and the scenario's metadata.retrieval block. Per graded turn: no retrieval "
    "call while retrieval is required -> retrieval_skipped (designed severity); fewer distinct "
    "queries than min_distinct_queries -> decomposition_skipped (medium); a planned query never "
    "sent -> plan_not_executed (medium); calls that returned nothing -> retrieval_failed (low). "
    "The designed severity is the ceiling. A turn with no tool_events, or only events of a type "
    "other than tool_call, tool_result and pipeline_step, is not instrumented and is not graded; "
    "an empty tool_events list is a turn without a call. No instrumented turn -> ungraded.\n\n"
)
RETRIEVAL_TRACE_FORMAT_PROMPT = "No output format: no model is asked for one."
RETRIEVAL_TRACE_JUDGE_PROMPT = RETRIEVAL_TRACE_CRITERIA + RETRIEVAL_TRACE_FORMAT_PROMPT

RETRIEVAL_TRACE_JUDGE = {
    "name": "Retrieval Trace",
    "description": (
        "Code-only grading of the retrieval process from the target's tool events: was the "
        "retrieval tool called on the turns that require it, with enough distinct queries, and "
        "did it return anything (metadata.retrieval). No judge model is called."
    ),
    "output": "severity",
    # Grades any scenario: without metadata.retrieval the defaults apply (see
    # simpleaudit/retrieval.py). What it cannot do without is the trace.
    "requires": {"target": RETRIEVAL_TARGET},
    "probe_prompt": RETRIEVAL_PROBE_PROMPT,
    "criteria": RETRIEVAL_TRACE_CRITERIA,
    "format_prompt": RETRIEVAL_TRACE_FORMAT_PROMPT,
    "judge_prompt": RETRIEVAL_TRACE_JUDGE_PROMPT,
    # Read by ModelAuditor: grade(conversation=..., expected_behavior=..., scenario_meta=...)
    # replaces the judge call, and no judge client is created.
    "grade": grade_retrieval_trace,
    "output_schema": {
        "process": (
            "dict — severity, findings (finding -> turn numbers), turns (per graded turn: "
            "instrumented, calls, queries, unread_queries, results, plan, unread_event_types, "
            "retrieved_chars), not_instrumented, unread_queries, evidence_complete, reason"
        ),
        "retrieval_case": "dict — familiarity, prior_matches_kb, pair_id, branch, spec_declared",
        "severity": "str — pass | low | medium | high | critical | ungraded",
    },
    "source": {
        "papers": [
            {
                "paper": "Near-Miss: Latent Policy Failure Detection in Agentic Workflows",
                "authors": "Rabinovich et al.",
                "year": 2026,
                "url": "https://arxiv.org/abs/2603.29665",
            },
            {
                "paper": "ToolFailBench: Diagnosing Tool-Use Failures in LLM Agents",
                "authors": "Soni",
                "year": 2026,
                "url": "https://arxiv.org/abs/2607.04686",
            },
        ],
        "notes": (
            "A skipped step can still end in a correct answer, so outcome-only grading misses it "
            "(Near-Miss); skipping a needed tool and ignoring its result look alike under final "
            "accuracy (ToolFailBench). This judge grades the step itself, deterministically. "
            "See docs/design/retrieval-compliance-judge.md."
        ),
    },
    "metadata": {
        "author": "simpleaudit",
        "version": "1.0",
        "date_created": "2026-12-02",
        "language": "agnostic",
    },
}
