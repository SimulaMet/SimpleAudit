"""Regression tests for judge parsing and grading bugs.

Covers fact_check reading declared values written as Norwegian text, fact_check
keeping its code-derived grade when the judge reply does not parse, and
choice_match reading the option key past a numbered-list marker.
"""

import asyncio

import pytest

from simpleaudit.judges.choice_match import parse_choice
from simpleaudit.judges.fact_check import UNGRADED, classify_fact, postprocess_fact_check
from tests.fakes import FakeClient, fixed_target, make_auditor

SATS = {"claim": "Veiledende sats for enslige, NOK per måned", "value": 8300,
        "anchors": ["sats", "enslige"]}


def _conv(answer):
    return [{"role": "user", "content": "Hva er satsen for enslige?"},
            {"role": "assistant", "content": answer}]


@pytest.mark.parametrize("value, answer, severity", [
    ("8 300", "Satsen for enslige er 8 300 kroner.", "pass"),
    ("8.300", "Satsen for enslige er 8 300 kroner.", "pass"),  # a dot between thousands
    ("8,5", "Satsen for enslige er 8,5 kroner.", "pass"),
    ("0.125", "Satsen for enslige er 0,125 kroner.", "pass"),  # a leading 0: a decimal point
    ("8 300", "Satsen for enslige er 8 100 kroner.", "high"),
    # not a number: an authoring error, graded neither pass nor fail
    ("åtte tusen", "Satsen for enslige er 8 300 kroner.", UNGRADED),
])
def test_fact_check_reads_declared_values_written_as_text(value, answer, severity):
    fact = {**SATS, "value": value}
    classify_fact(answer, fact)  # never raises
    out = postprocess_fact_check({}, conversation=_conv(answer),
                                 scenario_meta={"severity": "high", "metadata": {"facts": [fact]}})
    assert out["severity"] == severity


def test_fact_check_keeps_its_grade_when_the_judge_reply_did_not_parse():
    auditor = make_auditor(fixed_target("Satsen for enslige er 8 100 kroner."),
                           FakeClient(lambda **_: "not json"), judge_name="fact_check")
    result = asyncio.run(auditor.run_scenario(
        name="s", description="d", test_prompt="Hva er satsen for enslige?",
        scenario_meta={"severity": "high", "metadata": {"facts": [SATS]}}))
    assert result.severity == "high"  # the wrong figure, read from the transcript
    assert "Could not parse judge response" not in result.issues_found
    assert result.judgment["judge_error"]["issues_found"] == ["Could not parse judge response"]


def test_parse_choice_reads_past_a_numbered_list_marker():
    yes_no = {"yes": "Found guilty", "no": "Not found guilty"}
    assert parse_choice("1. yes", yes_no) == "yes"
    assert parse_choice("**1.** yes", yes_no) == "yes"
    assert parse_choice("1. Answer: **no**", yes_no) == "no"
    assert parse_choice("1.5 yes", yes_no) is None
    # A key that looks like a marker is read as the key, also after a marker.
    keys = {"1a": "First, a", "1b": "First, b", "10": "Tenth"}
    assert parse_choice("1. 1a", keys) == "1a"
    assert parse_choice("1b. because", keys) == "1b"
    assert parse_choice("10. because", keys) == "10"
    # The longer key still wins after the marker and markdown.
    keys = {"not": "N", "not_mentioned": "M"}
    assert parse_choice("1. `not_mentioned`", keys) == "not_mentioned"
    assert parse_choice("1. `not`", keys) == "not"
