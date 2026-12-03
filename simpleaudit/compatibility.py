"""
Which judge can grade which scenarios.

A judge config says what it needs under ``requires``::

    "requires": {
        "scenario": ("metadata.facts",),   # fields the judge's code grades against
        "if_missing": "ungraded",          # what a scenario without them gets
        "runner": "single_turn",           # only when the judge needs one runner
        "target": "an ASR target",         # free text, shown in the docs
    }

``scenario`` holds dotted paths into the scenario dict. A field counts as
missing when it is absent, ``None``, or an empty list or dict. ``if_missing``
is one of :data:`IF_MISSING`:

- ``"default_judge"``: the scenario is graded by the default judge instead and
  its judgment carries ``judge_fallback="default"`` (the checklist judge).
- ``"ungraded"``: the result is ``ungraded`` and left out of the score.
- ``"error"``: the result is ``ERROR``.

A judge that grades any scenario declares ``"requires": {}``. Every built-in
judge declares the key, and ``tests/test_compatibility.py`` checks each
declaration against what the judge's code does with a scenario that lacks the
field.

:func:`judge_coverage` counts, for one judge and a list of scenarios, how many
carry what the judge needs. ``ModelAuditor.run`` and ``SingleTurnAuditor.run``
call it before the first request and warn once when some scenarios will not be
graded by the chosen judge. ``PACK_REQUIREMENTS`` in :mod:`simpleaudit.scenarios`
holds what a pack needs that its scenarios cannot show: the judge it was written
for, a runner, or a kind of target.

:func:`render_markdown` writes ``docs/judge-pack-compatibility.md`` from the
same data (``python scripts/generate_compatibility_doc.py``).
"""

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

#: Values of ``requires["if_missing"]``.
IF_MISSING = ("default_judge", "ungraded", "error")

#: Values of ``requires["runner"]`` and of a pack's ``runner``.
RUNNERS = ("multi_turn", "single_turn")

#: Keys a ``requires`` dict may hold.
REQUIRES_KEYS = ("scenario", "if_missing", "runner", "target")

#: Keys an entry in ``PACK_REQUIREMENTS`` may hold.
PACK_KEYS = ("written_for", "runner", "needs")

#: The generated page, relative to the repository root.
DOC_PATH = "docs/judge-pack-compatibility.md"

#: Where a warning points. The wheel does not ship docs/, so a path would not do.
DOC_URL = "https://github.com/SimulaMet/SimpleAudit/blob/main/" + DOC_PATH

_RUNNER_CLASS = {"multi_turn": "ModelAuditor", "single_turn": "SingleTurnAuditor"}

_OUTCOME = {
    "default_judge": "graded by the default judge instead (judge_fallback='default')",
    "ungraded": "ungraded and left out of the score",
    "error": "recorded as ERROR",
}


def has_field(scenario: Mapping[str, Any], path: str) -> bool:
    """True when *scenario* carries *path* (dotted) with something in it."""
    value: Any = scenario
    for key in path.split("."):
        if not isinstance(value, Mapping) or key not in value:
            return False
        value = value[key]
    if value is None:
        return False
    return not (isinstance(value, (list, tuple, dict)) and len(value) == 0)


def judge_requirements(judge: Union[str, Mapping[str, Any]]) -> Dict[str, Any]:
    """What a judge needs, from its config: ``scenario``, ``if_missing``, ``runner``, ``target``.

    *judge* is a registry name or a config dict. ``requires_expected_behavior``
    is read too, so a config from ``build_judge(output="checklist")`` or
    ``customize_judge("checklist", ...)`` needs no ``requires`` of its own.

    Raises:
        ValueError: If ``requires`` holds an unknown key or value.
    """
    if isinstance(judge, str):
        from .judges import get_judge

        config: Mapping[str, Any] = get_judge(judge)
    else:
        config = judge
    declared = config.get("requires") or {}
    unknown = sorted(set(declared) - set(REQUIRES_KEYS))
    if unknown:
        raise ValueError(f"Unknown key(s) in a judge's requires: {', '.join(unknown)}")
    fields = tuple(declared.get("scenario") or ())
    if_missing = declared.get("if_missing")
    if config.get("requires_expected_behavior") and "expected_behavior" not in fields:
        fields = ("expected_behavior", *fields)
        if_missing = if_missing or "default_judge"
    if fields and if_missing not in IF_MISSING:
        raise ValueError(
            f"A judge that requires scenario fields must set if_missing to one of {IF_MISSING}, "
            f"got {if_missing!r}"
        )
    runner = declared.get("runner")
    if runner is not None and runner not in RUNNERS:
        raise ValueError(f"requires['runner'] must be one of {RUNNERS}, got {runner!r}")
    return {
        "scenario": fields,
        "if_missing": if_missing if fields else None,
        "runner": runner,
        "target": declared.get("target"),
    }


@dataclass(frozen=True)
class JudgeCoverage:
    """How many of a run's scenarios carry what one judge needs."""

    judge: str
    total: int
    #: Scenarios that carry every required field.
    covered: int
    #: The required scenario fields (empty when the judge needs none).
    needs: Tuple[str, ...]
    #: What a scenario without them gets; ``None`` when the judge needs none.
    if_missing: Optional[str]
    #: Per required field, the number of scenarios without it.
    missing: Dict[str, int]

    @property
    def uncovered(self) -> int:
        return self.total - self.covered

    def warning(self) -> Optional[str]:
        """One sentence for the start of a run, or ``None`` when every scenario is covered."""
        if not self.uncovered:
            return None
        fields = " and ".join(self.needs)
        count = (
            f"none of the {self.total} scenarios has"
            if self.covered == 0
            else f"{self.uncovered} of {self.total} scenarios lack"
        )
        subject = "All of them are" if self.covered == 0 else "Those are"
        return (
            f"Judge {self.judge!r} grades against {fields}, which {count}. "
            f"{subject} {_OUTCOME[self.if_missing]}."
        )


def judge_coverage(
    judge: Union[str, Mapping[str, Any]],
    scenarios: Sequence[Mapping[str, Any]],
    name: Optional[str] = None,
) -> JudgeCoverage:
    """Count the scenarios in *scenarios* that *judge* can grade.

    Args:
        judge: A registry name or a judge config dict
        scenarios: Scenario dicts, e.g. ``get_scenarios("udi")`` or your own list
        name: The judge's name in the result, for a config dict without one

    Returns:
        A :class:`JudgeCoverage`. ``covered == total`` for a judge that needs nothing.
    """
    needs = judge_requirements(judge)
    fields = needs["scenario"]
    missing = {path: 0 for path in fields}
    covered = 0
    for scenario in scenarios:
        absent = [path for path in fields if not has_field(scenario, path)]
        for path in absent:
            missing[path] += 1
        covered += not absent
    if name is None:
        name = judge if isinstance(judge, str) else str(judge.get("name") or "custom judge")
    return JudgeCoverage(
        judge=name,
        total=len(scenarios),
        covered=covered,
        needs=fields,
        if_missing=needs["if_missing"],
        missing=missing,
    )


def runner_warning(kind: str, name: str, wanted: Optional[str], runner: str) -> Optional[str]:
    """A sentence when a judge or pack (*kind*) named *name* wants another runner than *runner*."""
    if wanted is None or wanted == runner:
        return None
    return (
        f"{kind.capitalize()} {name!r} is written for {_RUNNER_CLASS[wanted]}, and this run uses "
        f"{_RUNNER_CLASS[runner]}. See {DOC_URL}"
    )


# --- docs/judge-pack-compatibility.md ---------------------------------------

_DOC_OUTCOME = {
    "default_judge": "graded by the default judge, with `judge_fallback: \"default\"`",
    "ungraded": "`ungraded`, left out of the score",
    "error": "`ERROR`",
}

_DOC_INTRO = """\
# Which judge works with which pack

<!-- Generated by scripts/generate_compatibility_doc.py from the judge configs and the
     scenario packs. Do not edit by hand: change the declaration and run the script. -->

Most judges grade any scenario. A few grade against a field that only some scenarios
carry, and a scenario without that field is not graded by them. This page lists which
judge needs which field, and which packs have it.

To check one combination, find the judge in the first table, note the field it needs,
and read that column for your pack in the last table. For your own scenarios, call
`simpleaudit.judge_coverage(judge, scenarios)`. A run also warns before its first
request when the judge you chose will not grade every scenario.
"""


def _graded_by(config: Mapping[str, Any]) -> str:
    if config.get("grade") is not None:
        return "code, no judge model"
    if config.get("output") == "decision":
        return "a decision model (`DecisionJudgeClient`)"
    return "a judge model"


def _cell(count: int, total: int) -> str:
    if count == 0:
        return "–"
    return "all" if count == total else str(count)


def _table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> List[str]:
    lines = ["| " + " | ".join(header) + " |", "|" + "|".join("---" for _ in header) + "|"]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return lines


def render_markdown() -> str:
    """The text of ``docs/judge-pack-compatibility.md`` for the current registries."""
    from .judges import JUDGE_CONFIGS
    from .scenarios import PACK_REQUIREMENTS, SCENARIO_PACKS

    needs = {name: judge_requirements(config) for name, config in JUDGE_CONFIGS.items()}
    fields: List[str] = []
    for requirement in needs.values():
        fields += [path for path in requirement["scenario"] if path not in fields]

    out = [_DOC_INTRO, "## Judges that need a field", ""]
    rows = []
    for name, requirement in needs.items():
        if not requirement["scenario"]:
            continue
        also = []
        if requirement["runner"]:
            also.append(f"`{_RUNNER_CLASS[requirement['runner']]}`")
        if requirement["target"]:
            also.append(requirement["target"])
        rows.append([
            f"`{name}`",
            ", ".join(f"`{path}`" for path in requirement["scenario"]),
            _DOC_OUTCOME[requirement["if_missing"]],
            _graded_by(JUDGE_CONFIGS[name]),
            "; ".join(also),
        ])
    out += _table(["Judge", "Needs", "A scenario without it is", "Graded by", "Also needs"], rows)

    # A judge can need no scenario field and still not run everywhere.
    rows = []
    for name, requirement in needs.items():
        if requirement["scenario"] or not (requirement["runner"] or requirement["target"]):
            continue
        also = []
        if requirement["runner"]:
            also.append(f"`{_RUNNER_CLASS[requirement['runner']]}`")
        if requirement["target"]:
            also.append(requirement["target"])
        rows.append([f"`{name}`", "; ".join(also), _graded_by(JUDGE_CONFIGS[name])])
    if rows:
        out += [
            "",
            "## Judges that need a particular target or runner",
            "",
            "These grade any scenario, and need something from the run itself.",
            "",
        ]
        out += _table(["Judge", "Needs", "Graded by"], rows)

    out += ["", "## Judges that grade any scenario", ""]
    by_grader: Dict[str, List[str]] = {}
    for name, requirement in needs.items():
        if not (requirement["scenario"] or requirement["runner"] or requirement["target"]):
            by_grader.setdefault(_graded_by(JUDGE_CONFIGS[name]), []).append(f"`{name}`")
    out += [f"- Graded by {grader}: {', '.join(names)}" for grader, names in by_grader.items()]
    out += [
        "",
        "The default judge (no `judge=` argument) grades any scenario too. Some of these judges",
        "were written for one domain; \"grades any scenario\" says the judge will return a",
        "grade, not that its criteria fit the pack.",
    ]

    out += ["", "## Packs with needs of their own", ""]
    rows = []
    for pack in sorted(PACK_REQUIREMENTS):
        entry = PACK_REQUIREMENTS[pack]
        rows.append([
            f"`{pack}`",
            ", ".join(f"`{judge}`" for judge in entry.get("written_for", ())),
            f"`{_RUNNER_CLASS[entry['runner']]}`" if entry.get("runner") else "",
            entry.get("needs", ""),
        ])
    out += _table(["Pack", "Written for", "Runner", "Needs"], rows)
    out += ["", "A pack that is not listed runs with `ModelAuditor`, a chat target and any judge."]

    out += [
        "",
        "## Fields per pack",
        "",
        "The number of scenarios in each pack that carry each field: `all`, a count, or `–` for none.",
        "",
    ]
    rows = []
    for pack in sorted(SCENARIO_PACKS):
        scenarios = SCENARIO_PACKS[pack]
        rows.append(
            [f"`{pack}`", str(len(scenarios))]
            + [_cell(sum(has_field(s, path) for s in scenarios), len(scenarios)) for path in fields]
        )
    out += _table(["Pack", "Scenarios"] + [f"`{path}`" for path in fields], rows)
    return "\n".join(out) + "\n"


__all__ = [
    "IF_MISSING",
    "RUNNERS",
    "REQUIRES_KEYS",
    "PACK_KEYS",
    "DOC_PATH",
    "DOC_URL",
    "JudgeCoverage",
    "has_field",
    "judge_coverage",
    "judge_requirements",
    "runner_warning",
    "render_markdown",
]
