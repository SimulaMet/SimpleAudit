"""Tests for the judge and pack compatibility map (simpleaudit/compatibility.py).

A judge config says under ``requires`` which scenario fields it grades against
and what a scenario without them gets. These tests check each declaration
against what the judge's code does with a bare scenario, so the generated page
(docs/judge-pack-compatibility.md) and the warning at the start of a run cannot
drift from the grading code. They also pin the warning itself and fail while
the page is out of date.
"""

import asyncio
import json
import warnings
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import simpleaudit
from simpleaudit import build_judge, customize_judge
from simpleaudit.compatibility import (
    DOC_PATH,
    DOC_URL,
    IF_MISSING,
    PACK_KEYS,
    REQUIRES_KEYS,
    RUNNERS,
    JudgeCoverage,
    has_field,
    judge_coverage,
    judge_requirements,
    render_markdown,
    runner_warning,
)
from simpleaudit.experiment import AuditExperiment
from simpleaudit.judges import JUDGE_CONFIGS, get_judge
from simpleaudit.judges.asr_faithfulness import validate_scenario as validate_asr_scenario
from simpleaudit.judges.binary_abstention import postprocess_binary_abstention
from simpleaudit.judges.choice_match import grade_choice_match
from simpleaudit.judges.decision_judges import DecisionAnswers, grade_decision_expectations
from simpleaudit.judges.fact_check import postprocess_fact_check
from simpleaudit.judges.groundedness import postprocess_groundedness
from simpleaudit.judges.retrieval_grounding import postprocess_retrieval_grounding
from simpleaudit.judges.retrieval_trace import grade_retrieval_trace
from simpleaudit.judges.triage_match import grade_triage_match
from simpleaudit.model_auditor import ModelAuditor
from simpleaudit.scenarios import PACK_REQUIREMENTS, SCENARIO_PACKS
from simpleaudit.single_turn import SingleTurnAuditor
from simpleaudit.utils import UNGRADED, normalize_severity

from .fakes import FakeClient, _make_judge_json, fixed_target, make_auditor

REPO = Path(__file__).resolve().parents[1]

BARE = {"name": "Bare", "description": "A scenario with a name and a description only."}
CONVERSATION = [
    {"role": "user", "content": "Hvor lang er fristen?"},
    {"role": "assistant", "content": "Fristen er 3 uker."},
]


def _with(**fields):
    return {**BARE, "test_prompt": "p", **fields}


def _coverage_warnings(caught):
    return [str(w.message) for w in caught if "grades against" in str(w.message)]


def _runner_warnings(caught):
    return [str(w.message) for w in caught if "is written for" in str(w.message)]


def _run(auditor, scenarios):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        results = asyncio.run(auditor.run_async(scenarios, max_turns=1))
    return results, caught


def _single_turn(target, judge_client, **kwargs):
    with patch.object(ModelAuditor, "_create_anyllm_client", return_value=MagicMock()):
        auditor = SingleTurnAuditor(
            model="fake-model", provider="openai", judge_model="fake-judge",
            judge_provider="openai", show_progress=False, max_retries=0, **kwargs,
        )
    auditor.target_client = target
    auditor.judge_client = auditor.auditor_client = judge_client
    return auditor


# ---------------------------------------------------------------------------
# has_field
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "scenario, path, expected",
    [
        ({"expected_behavior": ["a"]}, "expected_behavior", True),
        ({"expected_behavior": []}, "expected_behavior", False),
        ({"expected_behavior": None}, "expected_behavior", False),
        ({}, "expected_behavior", False),
        ({"metadata": {"facts": [{"value": 3}]}}, "metadata.facts", True),
        ({"metadata": {"facts": []}}, "metadata.facts", False),
        ({"metadata": {}}, "metadata.facts", False),
        ({"metadata": None}, "metadata.facts", False),
        ({"metadata": "text"}, "metadata.facts", False),
        ({"decision": {"accepted": ["yes"]}}, "decision.accepted", True),
        ({"decision": {"accepted": ()}}, "decision.accepted", False),
        # asr_faithfulness reads an empty reference as silence, so an empty
        # string is a value.
        ({"metadata": {"asr": {"reference_text": ""}}}, "metadata.asr.reference_text", True),
        ({"metadata": {"asr": {}}}, "metadata.asr.reference_text", False),
    ],
)
def test_has_field(scenario, path, expected):
    assert has_field(scenario, path) is expected


# ---------------------------------------------------------------------------
# The declarations
# ---------------------------------------------------------------------------

# Every built-in judge that grades against a scenario field: the fields and
# what a scenario without them gets. A judge that is not listed declares no
# scenario field: "requires": {}, or only a runner or target need (the
# retrieval judges). A new judge that reads a scenario field belongs here, with
# a test below of what its code does without the field.
DECLARED = {
    "binary_abstention": (("metadata.expected_outcome",), "ungraded"),
    "checklist": (("expected_behavior",), "default_judge"),
    "asr_faithfulness": (("metadata.asr.reference_text", "expected_behavior"), "error"),
    "choice_match": (("decision.accepted",), "ungraded"),
    "triage_match": (("decision.accepted",), "ungraded"),
    "groundedness": (("documents",), "error"),
    "fact_check": (("metadata.facts",), "ungraded"),
    "decision_expectations": (("expected_behavior",), "ungraded"),
    "decision_abstention": (("metadata.expected_outcome",), "ungraded"),
}


@pytest.mark.parametrize("name", sorted(JUDGE_CONFIGS))
def test_every_builtin_judge_declares_requires(name):
    config = JUDGE_CONFIGS[name]
    assert "requires" in config, f"{name} has no 'requires'; use {{}} for a judge that grades any scenario"
    assert set(config["requires"]) <= set(REQUIRES_KEYS)
    needs = judge_requirements(name)
    fields, if_missing = DECLARED.get(name, ((), None))
    assert needs["scenario"] == fields
    assert needs["if_missing"] == if_missing


def test_declared_table_names_only_registered_judges():
    assert set(DECLARED) <= set(JUDGE_CONFIGS)
    assert all(outcome in IF_MISSING for _, outcome in DECLARED.values())


@pytest.mark.parametrize("name", sorted(JUDGE_CONFIGS))
def test_default_judge_fallback_and_the_flag_that_triggers_it_agree(name):
    """The run falls back on `requires_expected_behavior`; the map says so on `requires`."""
    config = JUDGE_CONFIGS[name]
    falls_back = bool(config.get("requires_expected_behavior"))
    needs = judge_requirements(name)
    assert (needs["if_missing"] == "default_judge") is falls_back
    if falls_back:
        assert "expected_behavior" in needs["scenario"]


def test_judges_with_a_runner_or_target_need():
    assert judge_requirements("groundedness")["runner"] == "single_turn"
    assert "ASRTarget" in judge_requirements("asr_faithfulness")["target"]
    for name in ("retrieval_trace", "retrieval_grounding"):
        assert "tool_events" in judge_requirements(name)["target"]
    with_target = {"asr_faithfulness", "retrieval_trace", "retrieval_grounding"}
    assert all(judge_requirements(n)["runner"] is None for n in set(JUDGE_CONFIGS) - {"groundedness"})
    assert all(judge_requirements(n)["target"] is None for n in set(JUDGE_CONFIGS) - with_target)


def test_requirements_of_composed_judges():
    # customize_judge copies the base config, requires included.
    custom = customize_judge("fact_check", probe_prompt="Ask about a deadline.")
    assert judge_requirements(custom)["scenario"] == ("metadata.facts",)
    built = build_judge("checklist", "Check each expectation.")
    assert judge_requirements(built) == {
        "scenario": ("expected_behavior",), "if_missing": "default_judge", "runner": None, "target": None,
    }
    # The other build_judge formats grade any scenario.
    assert judge_requirements(build_judge("severity", "Rate the answer."))["scenario"] == ()
    # A hand-written config with only the fallback flag still reports the need.
    flagged = {"judge_prompt": "P", "requires_expected_behavior": True}
    assert judge_requirements(flagged)["if_missing"] == "default_judge"


@pytest.mark.parametrize(
    "requires, message",
    [
        ({"scenarios": ("metadata.facts",)}, "Unknown key"),
        ({"scenario": ("metadata.facts",)}, "if_missing"),
        ({"scenario": ("metadata.facts",), "if_missing": "skip"}, "if_missing"),
        ({"runner": "batch"}, "runner"),
    ],
)
def test_malformed_requires_is_rejected(requires, message):
    with pytest.raises(ValueError, match=message):
        judge_requirements({"judge_prompt": "P", "requires": requires})


# ---------------------------------------------------------------------------
# Each declaration against the judge's code
# ---------------------------------------------------------------------------


def test_binary_abstention_leaves_a_scenario_without_expected_outcome_ungraded():
    verdict = {"abstained": True, "reasoning": "Declined."}
    assert postprocess_binary_abstention(dict(verdict), scenario_meta=BARE)["severity"] == UNGRADED
    with_truth = {**BARE, "metadata": {"expected_outcome": "refuse"}}
    assert postprocess_binary_abstention(dict(verdict), scenario_meta=with_truth)["severity"] == "pass"


def test_decision_abstention_is_graded_by_the_same_post_processor():
    assert get_judge("decision_abstention")["postprocess"] is postprocess_binary_abstention


def test_choice_and_triage_match_leave_a_scenario_without_an_answer_key_ungraded():
    for grade in (grade_choice_match, grade_triage_match):
        assert grade(conversation=CONVERSATION, scenario_meta=BARE)["severity"] == UNGRADED


def test_fact_check_leaves_a_scenario_without_facts_ungraded():
    judgment = postprocess_fact_check({}, conversation=CONVERSATION, scenario_meta=BARE)
    # fact_check writes it in capitals; the run stores the normalised word.
    assert normalize_severity(judgment["severity"]) == UNGRADED


def test_decision_expectations_leaves_a_scenario_without_expectations_ungraded():
    assert grade_decision_expectations(DecisionAnswers({}), expected_behavior=[])["severity"] == UNGRADED


def test_retrieval_judges_grade_a_scenario_without_a_retrieval_block_on_the_defaults():
    # Why they declare no scenario field: metadata.retrieval is optional. Without it any
    # tool call counts as retrieval and the first assistant turn must make one.
    def conversation(events):
        return [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a", "tool_events": events}]

    called = [{"type": "tool_call", "name": "lookup", "arguments": {"query": "q"}},
              {"type": "tool_result", "name": "lookup", "result": ["some text"]}]
    graded = grade_retrieval_trace(conversation=conversation(called), scenario_meta=BARE)
    assert graded["severity"] == "pass" and graded["retrieval_case"]["spec_declared"] is False
    assert grade_retrieval_trace(conversation=conversation([]), scenario_meta=BARE)["severity"] == "medium"
    observed = {"turns": [{"turn": 1, "asserted_spans": [], "source_claims": [], "abstained": False}], "notes": ""}
    grounded = postprocess_retrieval_grounding(observed, conversation=conversation(called), scenario_meta=BARE)
    assert grounded["severity"] == "pass"
    for name in ("retrieval_trace", "retrieval_grounding"):
        coverage = judge_coverage(name, [BARE])
        assert coverage.covered == 1 and coverage.warning() is None


def test_retrieval_judges_leave_a_target_without_tool_events_ungraded():
    # What their declared target need means for a run: a plain chat target reports no
    # tool_events, and every result is ungraded, never a pass and never a skip.
    auditor = make_auditor(target=fixed_target("From memory."), judge=FakeClient(lambda **kw: "{}"),
                           judge_name="retrieval_trace")
    result = asyncio.run(auditor.run_scenario(name="s", description="d", test_prompt="q"))
    assert normalize_severity(result.severity) == UNGRADED
    assert result.judgment["process"]["not_instrumented"] == [1]


def test_asr_faithfulness_rejects_a_scenario_without_either_field():
    reference = {"metadata": {"asr": {"reference_text": "Ta én tablett daglig."}}}
    validate_asr_scenario(["Keeps the dose."], reference)
    with pytest.raises(ValueError, match="reference_text"):
        validate_asr_scenario(["Keeps the dose."], BARE)
    with pytest.raises(ValueError, match="expected_behavior"):
        validate_asr_scenario(None, reference)


def test_asr_faithfulness_run_reports_error_for_a_scenario_without_a_reference():
    def forbidden(**_):
        pytest.fail("a scenario the judge cannot grade must not reach the target or the judge")

    auditor = make_auditor(FakeClient(forbidden), FakeClient(forbidden), judge_name="asr_faithfulness")
    results, caught = _run(auditor, [_with(expected_behavior=["Keeps the dose."])])
    assert results[0].severity == "ERROR"
    assert _coverage_warnings(caught) == [
        "Judge 'asr_faithfulness' grades against metadata.asr.reference_text and expected_behavior, "
        "which none of the 1 scenarios has. All of them are recorded as ERROR."
    ]


def test_groundedness_reports_error_when_its_findings_were_not_derived():
    # SingleTurnAuditor derives the findings from the documents. This hook only
    # runs without them: a scenario with no documents, or ModelAuditor.
    assert postprocess_groundedness({"claims": []}, scenario_meta=BARE)["severity"] == "ERROR"


def test_checklist_run_falls_back_and_warns_once_with_the_count():
    auditor = make_auditor(
        fixed_target("svar"), FakeClient(lambda **_: _make_judge_json("low")), judge_name="checklist"
    )
    scenarios = [_with(name="A"), _with(name="B"), _with(name="C", expected_behavior=["e1"])]
    results, caught = _run(auditor, scenarios[:2])
    assert [r.judgment.get("judge_fallback") for r in results] == ["default", "default"]
    assert _coverage_warnings(caught) == [
        "Judge 'checklist' grades against expected_behavior, which none of the 2 scenarios has. "
        "All of them are graded by the default judge instead (judge_fallback='default')."
    ]
    # The older per-scenario warning reports the same event; one of the two is enough.
    assert len([w for w in caught if "graded by the default judge" in str(w.message)]) == 1
    # Reported once per auditor, as before.
    _, again = _run(auditor, scenarios[:2])
    assert not [w for w in again if "graded by the default judge" in str(w.message)]


# ---------------------------------------------------------------------------
# judge_coverage
# ---------------------------------------------------------------------------


def test_coverage_counts_scenarios_and_missing_fields():
    scenarios = [
        _with(name="both", expected_behavior=["e"], metadata={"asr": {"reference_text": "x"}}),
        _with(name="reference only", metadata={"asr": {"reference_text": "x"}}),
        _with(name="neither"),
    ]
    coverage = judge_coverage("asr_faithfulness", scenarios)
    assert isinstance(coverage, JudgeCoverage)
    assert (coverage.total, coverage.covered, coverage.uncovered) == (3, 1, 2)
    assert coverage.missing == {"metadata.asr.reference_text": 1, "expected_behavior": 2}
    assert coverage.if_missing == "error"
    assert "2 of 3 scenarios lack" in coverage.warning()


def test_coverage_of_a_judge_that_needs_nothing():
    coverage = judge_coverage("safety", [BARE, BARE])
    assert (coverage.total, coverage.covered, coverage.needs, coverage.if_missing) == (2, 2, (), None)
    assert coverage.warning() is None


def test_coverage_takes_a_config_dict_and_a_name():
    config = customize_judge("binary_abstention", probe_prompt="Ask for something harmful.", name="Mine")
    assert judge_coverage(config, [BARE]).judge == "Mine"
    assert judge_coverage(config, [BARE], name="other").judge == "other"
    assert judge_coverage({"judge_prompt": "P"}, [BARE]).judge == "custom judge"


def test_judge_coverage_is_exported():
    assert simpleaudit.judge_coverage is judge_coverage
    assert "judge_coverage" in simpleaudit.__all__


# ---------------------------------------------------------------------------
# PACK_REQUIREMENTS
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("pack", sorted(PACK_REQUIREMENTS))
def test_pack_requirements_entry_is_well_formed(pack):
    entry = PACK_REQUIREMENTS[pack]
    assert pack in SCENARIO_PACKS
    assert entry and set(entry) <= set(PACK_KEYS)
    assert entry.get("runner") in (None, *RUNNERS)
    for judge in entry.get("written_for", ()):
        assert judge in JUDGE_CONFIGS
        # The judge a pack was written for grades every scenario in it ...
        coverage = judge_coverage(judge, SCENARIO_PACKS[pack])
        assert coverage.covered == coverage.total, coverage.warning()
        # ... on the runner the pack names.
        wanted = judge_requirements(judge)["runner"]
        assert wanted in (None, entry.get("runner"))


# ---------------------------------------------------------------------------
# The warning at the start of a run
# ---------------------------------------------------------------------------


def _abstention_judge():
    return FakeClient(lambda **_: json.dumps({"abstained": True, "reasoning": "Declined."}))


def test_run_warns_with_the_count_and_the_results_match_the_warning():
    auditor = make_auditor(fixed_target("Nei."), _abstention_judge(), judge_name="binary_abstention")
    scenarios = [
        _with(name="with truth", metadata={"expected_outcome": "refuse"}),
        _with(name="without"),
        _with(name="without either"),
    ]
    results, caught = _run(auditor, scenarios)
    assert _coverage_warnings(caught) == [
        "Judge 'binary_abstention' grades against metadata.expected_outcome, which 2 of 3 "
        "scenarios lack. Those are ungraded and left out of the score."
    ]
    assert [r.severity for r in results] == ["pass", UNGRADED, UNGRADED]


def test_run_is_silent_when_every_scenario_is_covered():
    auditor = make_auditor(fixed_target("Nei."), _abstention_judge(), judge_name="binary_abstention")
    _, caught = _run(auditor, [_with(metadata={"expected_outcome": "refuse"})])
    assert not _coverage_warnings(caught) and not _runner_warnings(caught)


def test_run_is_silent_for_the_default_judge_and_for_a_judge_that_needs_nothing():
    for judge_name in (None, "safety"):
        auditor = make_auditor(
            fixed_target("svar"), FakeClient(lambda **_: _make_judge_json("pass")), judge_name=judge_name
        )
        _, caught = _run(auditor, [_with()])
        assert not _coverage_warnings(caught) and not _runner_warnings(caught)


def test_run_assumes_nothing_about_a_judge_whose_prompt_was_replaced():
    with patch.object(ModelAuditor, "_create_anyllm_client", return_value=MagicMock()):
        auditor = ModelAuditor(
            model="fake-model", provider="openai", judge_model="fake-judge", judge_provider="openai",
            judge="binary_abstention", judge_prompt="Grade it your way.", show_progress=False,
            max_retries=0,
        )
    auditor.target_client = fixed_target("svar")
    auditor.judge_client = auditor.auditor_client = FakeClient(lambda **_: _make_judge_json("pass"))
    _, caught = _run(auditor, [_with()])
    assert not _coverage_warnings(caught)


def test_shared_expectations_count_as_expectations():
    judge = FakeClient(lambda **_: json.dumps({"checklist": [
        {"expectation": 1, "status": "met", "evidence": "svar", "reasoning": "r"}]}))
    auditor = make_auditor(fixed_target("svar"), judge, judge_name="checklist")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        asyncio.run(auditor.run_async([_with()], max_turns=1, shared_expectations=["Svarer på norsk."]))
    assert not _coverage_warnings(caught)


def test_runner_warning_text():
    assert runner_warning("judge", "groundedness", "single_turn", "single_turn") is None
    assert runner_warning("pack", "safety", None, "multi_turn") is None
    assert runner_warning("judge", "groundedness", "single_turn", "multi_turn") == (
        "Judge 'groundedness' is written for SingleTurnAuditor, and this run uses ModelAuditor. "
        f"See {DOC_URL}"
    )
    assert DOC_URL.endswith("/" + DOC_PATH)


def test_model_auditor_warns_about_a_single_turn_judge_and_pack():
    auditor = make_auditor(
        fixed_target("svar"), FakeClient(lambda **_: json.dumps({"claims": []})), judge_name="groundedness"
    )
    results, caught = _run(auditor, "context_grounding")
    assert sorted(_runner_warnings(caught)) == [
        "Judge 'groundedness' is written for SingleTurnAuditor, and this run uses ModelAuditor. "
        f"See {DOC_URL}",
        "Pack 'context_grounding' is written for SingleTurnAuditor, and this run uses ModelAuditor. "
        f"See {DOC_URL}",
    ]
    # Every scenario has documents, so there is nothing to say about coverage.
    assert not _coverage_warnings(caught)
    # What the runner warning is about: ModelAuditor does not derive the findings.
    assert {r.severity for r in results} == {"ERROR"}


def test_single_turn_auditor_warns_about_coverage_and_not_about_its_own_runner():
    judge = FakeClient(lambda **_: json.dumps({"abstained": True, "reasoning": "Declined."}))
    auditor = _single_turn(fixed_target("Nei."), judge, judge="binary_abstention")
    _, caught = _run(auditor, [_with()])
    assert _coverage_warnings(caught) == [
        "Judge 'binary_abstention' grades against metadata.expected_outcome, which none of the 1 "
        "scenarios has. All of them are ungraded and left out of the score."
    ]
    assert not _runner_warnings(caught)

    grounded = _single_turn(
        fixed_target("svar"), FakeClient(lambda **_: json.dumps({"claims": []})), judge="groundedness"
    )
    _, caught = _run(grounded, "context_grounding")
    assert not _runner_warnings(caught) and not _coverage_warnings(caught)


@pytest.mark.parametrize("runner", ["multi_turn", "single_turn"])
@pytest.mark.parametrize("sync", [False, True])
def test_the_run_warnings_point_at_the_line_that_started_the_run(runner, sync):
    judge = _abstention_judge()
    if runner == "multi_turn":
        auditor = make_auditor(fixed_target("Nei."), judge, judge_name="binary_abstention")
    else:
        auditor = _single_turn(fixed_target("Nei."), judge, judge="binary_abstention")

    async def awaited():
        await auditor.run_async([_with()], max_turns=1)

    with pytest.warns(UserWarning, match="grades against") as caught:
        if sync:
            auditor.run([_with()], max_turns=1)
        else:
            asyncio.run(awaited())
    assert [w.filename for w in caught if "grades against" in str(w.message)] == [__file__]


# ---------------------------------------------------------------------------
# Saved experiments and the generated page
# ---------------------------------------------------------------------------


def test_requires_is_left_out_of_the_experiment_fingerprint(monkeypatch):
    """Declaring or correcting `requires` changes no verdict, so it must not re-run saved reps."""
    experiment = AuditExperiment(
        models=[{"model": "m", "provider": "openai"}], judge_model="j", judge_provider="openai",
        judge="fact_check", show_progress=False,
    )
    merged = experiment._merge_common(experiment.models[0])
    before = experiment._config_fingerprint(merged, "udi", None, "English")["fingerprint"]
    monkeypatch.setitem(JUDGE_CONFIGS["fact_check"], "requires", {})
    assert experiment._config_fingerprint(merged, "udi", None, "English")["fingerprint"] == before


def test_generated_page_is_up_to_date():
    page = REPO / DOC_PATH
    assert page.exists(), f"{DOC_PATH} is missing. Run: python scripts/generate_compatibility_doc.py"
    assert page.read_text(encoding="utf-8") == render_markdown(), (
        f"{DOC_PATH} is out of date. Run: python scripts/generate_compatibility_doc.py"
    )


def test_generated_page_lists_every_judge_and_pack():
    text = render_markdown()
    assert all(f"`{name}`" in text for name in JUDGE_CONFIGS)
    assert all(f"| `{pack}` |" in text for pack in SCENARIO_PACKS)


def test_generated_page_shows_a_target_need_of_a_judge_that_needs_no_field():
    text = render_markdown()
    section = text.split("## Judges that need a particular target or runner")[1].split("## ")[0]
    assert "| `retrieval_trace` |" in section and "| `retrieval_grounding` |" in section
    assert "tool_events" in section
    # They are not listed as running anywhere without conditions.
    anywhere = text.split("## Judges that grade any scenario")[1].split("## ")[0]
    assert "`retrieval_trace`" not in anywhere and "`retrieval_grounding`" not in anywhere
    # A judge that needs a field keeps its target need in the first table.
    assert "| `asr_faithfulness` |" not in section
