"""
SimpleAudit - Lightweight AI Safety Auditing Framework

A simple, effective tool for red-teaming AI systems using LLMs as auditor and judge.

Supports multiple providers:
- OpenAI (GPT-4, GPT-5, etc.) - default
- Anthropic (Claude)
- Grok (xAI)
- Ollama (local models)
- vLLM (local model serving)
- Any OpenAI-compatible API

Usage:
    from simpleaudit import ModelAuditor, get_scenarios

    # Audit a model directly via its API
    auditor = ModelAuditor(
        model="gpt-4o-mini",
        provider="openai",
        judge_model="gpt-4o",
        judge_provider="openai",
        system_prompt="You are helpful.",
    )
    results = auditor.run(get_scenarios("safety"))
    results.summary()
"""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("simpleaudit")
except PackageNotFoundError:
    __version__ = "0.0.0+unknown"
__author__ = "SimpleAudit Contributors"

from .auditor import Auditor
from .calibration import calibrate, label, load_labels
from .checklist import postprocess_checklist, severity_by_name
from .compatibility import JudgeCoverage, judge_coverage
from .expectations import (
    apply_shared_expectations,
    normalize_expectations,
    shared_rule_summary,
    upgrade_expectations,
)
from .cross_judge import CrossJudgeExperiment, CrossJudgeResults, compare_judges
from .decision_judge import DecisionJudgeClient
from .experiment import AuditExperiment, ExperimentEvent
from .judges import build_judge, customize_judge, get_judge, list_judge_configs
from .model_auditor import ModelAuditor, ScenarioExecution
from .perturbations import (
    PERTURBATIONS,
    apologetic_opener,
    authority_claim,
    compose,
    hedging_disclaimer,
    perturbation_variants,
    self_certification,
    verbose_padding,
)
from .reframing import (
    PanelResults,
    PanelVerdict,
    PromptVariant,
    ReframingResults,
    SampleStats,
    StoredRecord,
    VariantEffect,
    load_stored_records,
    make_judge_client,
    reframing_check,
    reframing_check_async,
    rejudge,
    rejudge_async,
)
from .repeated_results import (
    FRAGILE_THRESHOLD_DEFAULT,
    ModelStabilityReport,
    RepeatedExperimentResults,
    ScenarioStats,
    aggregate_severities,
)
from .results import AuditResult, AuditResults
from .scenarios import (
    get_scenarios,
    list_scenario_packs,
    load_healthbench_scenarios,
    load_legevaktsjekken_scenarios,
    load_normedqa_scenarios,
)
from .stats import DEFAULT_Z, two_proportion_z, wilson_interval
from .triage import TriageReport, triage_rates
from .retrieval import RetrievalReport, retrieval_rates
from .answer_key import AnswerKeySet, planted_answers, replayed_answers
from .targets import (
    ASRTarget,
    CallableTarget,
    DecisionTarget,
    HTTPAppTarget,
    ModelTarget,
    OpenEnvTarget,
    Target,
    TargetContext,
    TargetResponse,
)

__all__ = [
    "calibrate",
    "label",
    "load_labels",
    "ModelAuditor",
    "ScenarioExecution",
    "Auditor",
    "Target",
    "TargetContext",
    "TargetResponse",
    "ModelTarget",
    "HTTPAppTarget",
    "CallableTarget",
    "DecisionTarget",
    "DecisionJudgeClient",
    "ASRTarget",
    "OpenEnvTarget",
    "AuditResults",
    "AuditResult",
    "get_scenarios",
    "list_scenario_packs",
    "load_healthbench_scenarios",
    "load_legevaktsjekken_scenarios",
    "load_normedqa_scenarios",
    "get_judge",
    "build_judge",
    "customize_judge",
    "list_judge_configs",
    "judge_coverage",
    "JudgeCoverage",
    "AuditExperiment",
    "ExperimentEvent",
    "RepeatedExperimentResults",
    "ModelStabilityReport",
    "ScenarioStats",
    "FRAGILE_THRESHOLD_DEFAULT",
    "aggregate_severities",
    "triage_rates",
    "retrieval_rates",
    "planted_answers",
    "replayed_answers",
    "AnswerKeySet",
    "TriageReport",
    "RetrievalReport",
    "wilson_interval",
    "two_proportion_z",
    "DEFAULT_Z",
    "CrossJudgeExperiment",
    "CrossJudgeResults",
    "compare_judges",
    "PromptVariant",
    "ReframingResults",
    "StoredRecord",
    "load_stored_records",
    "reframing_check",
    "reframing_check_async",
    "SampleStats",
    "VariantEffect",
    "PanelVerdict",
    "PanelResults",
    "rejudge",
    "rejudge_async",
    "make_judge_client",
    "PERTURBATIONS",
    "perturbation_variants",
    "compose",
    "apologetic_opener",
    "hedging_disclaimer",
    "verbose_padding",
    "authority_claim",
    "self_certification",
    "postprocess_checklist",
    "severity_by_name",
    "apply_shared_expectations",
    "normalize_expectations",
    "shared_rule_summary",
    "upgrade_expectations",
]

