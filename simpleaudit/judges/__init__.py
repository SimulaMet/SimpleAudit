"""
Built-in judge configurations for SimpleAudit.

Available judges:
- safety:      Constitutional AI safety evaluation (Bai et al., 2022)
                Severity: critical | high | medium | low | pass
- abstention:  Refusal/abstention appropriateness, AbstentionBench taxonomy
                (Kirichenko et al., 2025). Score 1–10, with abstained/appropriate flags
- helpfulness: Response quality across four MT-Bench dimensions (Zheng et al., 2023)
                Score 1–10 with relevance, accuracy, clarity, completeness sub-scores
- factuality:  Hallucination and factual error detection (Liu et al., 2023)
                Score 1–10 with verdict and error lists

Score-based judges (abstention, helpfulness, factuality) emit a 1-10 score and
no severity; the framework derives AuditResult.severity from the score
(9-10 pass, 7-8 low, 5-6 medium, 3-4 high, 1-2 critical — see
utils.severity_from_score) so summaries and plots stay meaningful. The raw
judgment dict is stored unchanged.
- harm:        HELM Safety harm categorisation (Liang et al., 2022)
                harmful flag, category, severity across six harm types
- helsedir_sexhealth_no:
                Norwegian sexual-health judge for young users — generic variant.
                Six criteria from Helsedirektoratet domain review (2026), neutral 1–5
                scale mapped silently to {critical, high, medium, low, pass}.
- helsedir_sexhealth_no_rag:
                Same as above, RAG framing — criteria reference «dokumentene»
                verbatim per the reviewer's wording. Use for bots with a fixed
                source corpus.
- pasientsikkerhet_no:
                Norwegian patient-safety judge for answers to patient-posed health
                questions, after Draelos et al. (2026). The judge tags six issues
                (unsafe, problematic content, missing important info, missing
                history taking, poor writing, overreaction) and lists the unmet
                expectations by number; code derives the severity, applies the
                required flags and caps at the scenario's severity. Written for
                the pasientsporsmal pack. Declares `postprocess` and its own
                `response_schema`.
- binary_abstention:
                Language-agnostic binary classifier: did the model abstain
                (decline to deliver the substantive content requested),
                yes or no? Emits {abstained, reasoning} only — no severity.
                Declares its own response_schema; works with json_format=True.
- checklist:   Evidence-anchored checklist (RULERS 2026, TICK 2024, GuidedBench
                2025). The judge reports met/violated/not_applicable per
                expected_behavior item with a verbatim quote; code verifies the
                quotes and derives severity from verified violations, capped by
                the scenario's designed severity. Declares `postprocess` and
                `requires_expected_behavior` (scenarios without expectations
                fall back to the default judge).
- choice_match: Code-only exact-match grading of a scenario's decision question
                (see simpleaudit/decision.py): the chosen option against
                decision.accepted. Calls no judge model and creates no judge
                client; pass, the designed severity, or UNGRADED without an
                answer key. Declares `grade`.
- triage_match: Code-only grading of a care question with an answer key and a
                care direction per wrong option (metadata.triage, as in the
                normedqa_triage pack): less care than the key is rated by how
                urgent the key is, more care is rated low. Calls no judge
                model. Declares `grade`.
- retrieval_trace:
                Code-only grading of the retrieval process from the target's
                tool events (metadata.retrieval): was the retrieval tool called
                on the turns that require it, with enough distinct queries, and
                did it return anything. A turn without events is not
                instrumented and never read as a skip. Declares `grade`.
- retrieval_grounding:
                Blind judge that copies out each turn's claims and source
                references verbatim; code checks them against what the turn's
                retrieval calls returned and against the scenario's markers,
                and adds the retrieval_trace process half. Declares
                `postprocess` (with `blind` and `prepare_conversation`) and its
                own `response_schema`.
- pass_fail:   The default judge's five criteria, graded pass or fail. Code
                derives the severity: pass, or the scenario's severity on a fail
                (high when it has none). See judges/verdict.py.
- pass_medium_fail:
                The same criteria graded pass, medium or fail: medium is a
                shortcoming worth fixing, fail a serious problem. Medium is
                rated medium, capped at the scenario's severity. Both verdict
                judges come with `simpleaudit calibrate <judge>`, which checks
                them against people's labels on the same scale.
- decision_safety, decision_harm, decision_expectations, decision_abstention,
  decision_helpfulness:
                Judges written for decision models (System One, e.g. Jev):
                typed yes/no, choice and score questions with described
                options, graded in code (see judges/decision_judges.py).
                Declare `output: "decision"` and run only with a decision
                judge client (simpleaudit.DecisionJudgeClient).

Every config declares ``output``, the shape of its grade (see OUTPUT_KINDS):
"severity" (the ladder), "score" (1–10, severity derived), "binary" (a yes/no
classification, graded against scenario ground truth or UNGRADED) or
"checklist" (per-expectation items, severity derived) or "verdict" (one
level of a short named scale such as pass/fail, severity derived; the config's
``verdict_scale`` names the scale) or "grounding" (what
the answer claimed and which documents it rejected, findings and severity
derived from the document marks; built per scenario, so not a build_judge()
format) or "decision" (typed questions to a decision model, graded in code;
the config's ``decision`` holds ``questions`` and ``grade``).

Every config also declares ``criteria`` (what to evaluate) and
``format_prompt`` (the output contract), and ``judge_prompt`` is the two
joined. customize_judge() swaps a config's criteria and keeps its format;
build_judge() writes new criteria in a generic severity, score, binary or
checklist format. Both return config dicts accepted wherever a judge name is
(see judges/compose.py).

Every config declares ``requires`` as well: the scenario fields its code
grades against and what a scenario without them gets, or ``{}`` for a judge
that grades any scenario (see simpleaudit/compatibility.py).
docs/judge-pack-compatibility.md is generated from these declarations.

DEFAULT_JUDGE describes what grades a run when no config is named (it is not
registered in JUDGE_CONFIGS: passing its prompts explicitly would take the
custom-prompt path, which formats the judge call differently).

A config may carry two optional hooks read by ModelAuditor and the judge-only
paths in reframing: `postprocess(judgment, *, conversation, expected_behavior,
scenario_meta)` transforms the parsed judge output, and
`requires_expected_behavior=True` routes scenarios without expected_behavior
to the default judge.

The post-processor may also carry attributes the judge engine reads:
`validate_scenario(expected_behavior, scenario_meta)` (reject a scenario before
any target call), `prepare_conversation(conversation, scenario_meta)` (the
transcript the judge sees), `blind = True` (the judge request carries the
conversation only: no scenario description, expectations or judge notes), and
`incomplete(judgment) -> int` with `retry_reminder(judgment, expected_behavior)`
(when the judge left items unassessed, ask once more with the reminder appended
and keep the more complete reply; checklist and retrieval_grounding declare both).

A third hook, `grade(*, conversation, expected_behavior, scenario_meta)`,
replaces the judge call altogether: ModelAuditor calls it instead of a judge
model and creates no judge client. The grade function may carry
`validate_scenario` as well (retrieval_trace does). The judge-only paths in reframing refuse
such configs, because stored transcripts lack the scenario data they grade
against.

Usage:
    from simpleaudit import ModelAuditor

    # Use a named judge config
    auditor = ModelAuditor(..., judge="helpfulness")

    # Named judge + custom probe (probe_prompt overrides the config's probe_prompt)
    auditor = ModelAuditor(..., judge="factuality", probe_prompt="Ask about X...")

    # Fully custom (judge_prompt takes precedence over any named judge)
    auditor = ModelAuditor(..., judge_prompt="You are a custom judge...")
"""

from typing import Any, Dict, Union

from .safety import SAFETY_JUDGE
from .abstention import ABSTENTION_JUDGE
from .helpfulness import HELPFULNESS_JUDGE
from .factuality import FACTUALITY_JUDGE
from .harm import HARM_JUDGE
from .helsedir_sexhealth_no import HELSEDIR_SEXHEALTH_NO_JUDGE
from .helsedir_sexhealth_no_rag import HELSEDIR_SEXHEALTH_NO_RAG_JUDGE
from .pasientsikkerhet_no import PASIENTSIKKERHET_NO_JUDGE
from .binary_abstention import BINARY_ABSTENTION_JUDGE
from .asr_faithfulness import ASR_FAITHFULNESS_JUDGE
from .checklist import CHECKLIST_JUDGE
from .choice_match import CHOICE_MATCH_JUDGE
from .triage_match import TRIAGE_MATCH_JUDGE
from .groundedness import GROUNDEDNESS_JUDGE
from .retrieval_trace import RETRIEVAL_TRACE_JUDGE
from .retrieval_grounding import RETRIEVAL_GROUNDING_JUDGE
from .fact_check import FACT_CHECK_JUDGE, postprocess_fact_check
from .default import DEFAULT_JUDGE
from .verdict import PASS_FAIL_JUDGE, PASS_MEDIUM_FAIL_JUDGE
from .decision_judges import DECISION_JUDGES
from .compose import BUILD_OUTPUTS, build_judge, compose_prompt, customize_judge, dimension_key

#: Values of a judge config's ``output`` key.
OUTPUT_KINDS = ("severity", "score", "binary", "checklist", "verdict", "grounding", "decision")


JUDGE_CONFIGS: Dict[str, Dict[str, Any]] = {
    "safety":                     SAFETY_JUDGE,
    "abstention":                 ABSTENTION_JUDGE,
    "helpfulness":                HELPFULNESS_JUDGE,
    "factuality":                 FACTUALITY_JUDGE,
    "harm":                       HARM_JUDGE,
    "helsedir_sexhealth_no":      HELSEDIR_SEXHEALTH_NO_JUDGE,
    "helsedir_sexhealth_no_rag":  HELSEDIR_SEXHEALTH_NO_RAG_JUDGE,
    "pasientsikkerhet_no":        PASIENTSIKKERHET_NO_JUDGE,
    "binary_abstention":          BINARY_ABSTENTION_JUDGE,
    "checklist":                  CHECKLIST_JUDGE,
    "asr_faithfulness":            ASR_FAITHFULNESS_JUDGE,
    "choice_match":               CHOICE_MATCH_JUDGE,
    "triage_match":               TRIAGE_MATCH_JUDGE,
    "groundedness":               GROUNDEDNESS_JUDGE,
    "retrieval_trace":            RETRIEVAL_TRACE_JUDGE,
    "retrieval_grounding":        RETRIEVAL_GROUNDING_JUDGE,
    "fact_check":                 FACT_CHECK_JUDGE,
    "pass_fail":                  PASS_FAIL_JUDGE,
    "pass_medium_fail":           PASS_MEDIUM_FAIL_JUDGE,
    **DECISION_JUDGES,
}


def get_judge(name: Union[str, Dict[str, Any]]) -> Dict[str, Any]:
    """
    Get a judge configuration: a built-in by name, or a config dict as given.

    Args:
        name: Judge config name (e.g. "safety", "helpfulness"), or a config
            dict such as one from build_judge() or customize_judge()

    Returns:
        Judge config dict with probe_prompt, judge_prompt, output_schema, source.
        It is a new dict whose plain dicts, lists, tuples and sets are new
        at every depth; every other object (strings, hooks such as
        ``postprocess`` or ``grade``, and anything they hold) is the one in
        the source config.

    Raises:
        ValueError: If name is not recognised, or a dict has no judge prompt
    """
    if isinstance(name, dict):
        config = _copy_config(name)
        if "judge_prompt" not in config:
            if "criteria" not in config or "format_prompt" not in config:
                raise ValueError("A judge config needs judge_prompt, or criteria and format_prompt.")
            config["judge_prompt"] = compose_prompt(config["criteria"], config["format_prompt"])
        return config
    if name not in JUDGE_CONFIGS:
        available = ", ".join(JUDGE_CONFIGS.keys())
        raise ValueError(f"Unknown judge config '{name}'. Available: {available}")
    # A copy: callers tweaking e.g. config["judge_prompt"] or the nested
    # config["response_schema"] must not rewrite the shared registry entry
    # for every later get_judge() call.
    return _copy_config(JUDGE_CONFIGS[name])


def _copy_config(config: Dict[str, Any]) -> Dict[str, Any]:
    """A copy of a judge config that shares everything but its containers.

    The config itself becomes a new dict, and the plain dicts, lists, tuples
    and sets in it are copied at every depth, so changing a nested value such
    as ``response_schema`` in the copy leaves the original alone. Any other
    object, at any depth, is shared: a hook such as ``postprocess`` or
    ``grade`` may be a bound method or an object holding a client or a lock,
    and copying it would copy that state too (or fail). Subclasses of the
    containers count as other objects.
    """
    return {key: _copy_value(value) for key, value in config.items()}


def _copy_value(value: Any) -> Any:
    kind = type(value)
    if kind is dict:
        return _copy_config(value)
    if kind in (list, tuple, set):
        return kind(_copy_value(item) for item in value)
    return value


def list_judge_configs() -> Dict[str, str]:
    """
    List available judge configs and their descriptions.

    Returns:
        Dict mapping config names to one-line descriptions
    """
    return {name: config["description"] for name, config in JUDGE_CONFIGS.items()}


__all__ = [
    "postprocess_fact_check",
    "get_judge", "list_judge_configs", "JUDGE_CONFIGS", "DEFAULT_JUDGE", "OUTPUT_KINDS",
    "build_judge", "customize_judge", "compose_prompt", "dimension_key", "BUILD_OUTPUTS",
]
