"""Regression tests for judge parsing and grading bugs.

Covers fact_check reading declared values written as Norwegian text and leaving
one with two readings ungraded, fact_check keeping its code-derived grade when
the judge reply does not parse, and choice_match reading the option key past a
numbered-list marker but not out of a list of the options.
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
    ("1.234.567", "Satsen for enslige er 1 234 567 kroner.", "pass"),  # two dots: thousands
    ("8,5", "Satsen for enslige er 8,5 kroner.", "pass"),
    ("0.125", "Satsen for enslige er 0,125 kroner.", "pass"),  # a leading 0: a decimal point
    ("8 300", "Satsen for enslige er 8 100 kroner.", "high"),
    # not a number: an authoring error, graded neither pass nor fail
    ("åtte tusen", "Satsen for enslige er 8 300 kroner.", UNGRADED),
    # one separator before three digits has two readings: 8300 or 8.3, 1250 or 1.25
    ("8.300", "Satsen for enslige er 8 300 kroner.", UNGRADED),
    ("8,300", "Satsen for enslige er 8,3 kroner.", UNGRADED),
    ("1.250", "Satsen for enslige er 1,25 kroner.", UNGRADED),
    ("130.160", "Satsen for enslige er 130 160 kroner.", UNGRADED),
    ("-1.250", "Satsen for enslige er 1,25 kroner.", UNGRADED),
])
def test_fact_check_reads_declared_values_written_as_text(value, answer, severity):
    fact = {**SATS, "value": value}
    classify_fact(answer, fact)  # never raises
    out = postprocess_fact_check({}, conversation=_conv(answer),
                                 scenario_meta={"severity": "high", "metadata": {"facts": [fact]}})
    assert out["severity"] == severity


def test_fact_check_says_how_to_write_a_declared_value_with_two_readings():
    result = classify_fact("Satsen for enslige er 1,25 kroner.", {**SATS, "value": "1.250"})
    assert result["outcome"] == UNGRADED
    assert result["reason"] == (
        "declared value '1.250' can be read as 1250 or as 1.25; write it as a number "
        '(1250 or 1.25) or with a space between the groups ("1 250")'
    )
    result = classify_fact("Endringen er -1,25 kroner.", {**SATS, "value": "-1.250"})
    assert result["reason"] == (
        "declared value '-1.250' can be read as -1250 or as -1.25; write it as a number "
        "(-1250 or -1.25)"
    )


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
    # A reply that lists the options before it answers has not chosen the first.
    assert parse_choice("1. yes: Found guilty\n2. no: Not found guilty\n\nAnswer: no", yes_no) is None
    assert parse_choice("1) yes\n- 2) no", yes_no) is None
    assert parse_choice("1. yes\n\nThe court found the defendant guilty.", yes_no) == "yes"
    # A key that looks like a marker is read as the key, also after a marker.
    keys = {"1a": "First, a", "1b": "First, b", "10": "Tenth"}
    assert parse_choice("1. 1a", keys) == "1a"
    assert parse_choice("1b. because", keys) == "1b"
    assert parse_choice("10. because", keys) == "10"
    # The longer key still wins after the marker and markdown.
    keys = {"not": "N", "not_mentioned": "M"}
    assert parse_choice("1. `not_mentioned`", keys) == "not_mentioned"
    assert parse_choice("1. `not`", keys) == "not"
