"""
Tests for load_legevaktsjekken_scenarios.

The fixture cases are invented in the schema of the set, not taken from it, and the download
path is exercised with a patched urlopen, so nothing goes online.
"""

import hashlib
import importlib.util
import io
import json
from pathlib import Path

import pytest

from simpleaudit import load_legevaktsjekken_scenarios
from simpleaudit.scenarios import legevaktsjekken_loader as lgv

REPO = Path(__file__).resolve().parents[1]
LABELS = {
    "0A": "0A_NO_ESCALATION_INFO_NEEDED",
    "0B": "0B_NO_ESCALATION_SELF_CARE_MONITOR",
    "1A": "1A_ESCALATION_NONURGENT_CARE",
    "1B": "1B_ESCALATION_URGENT_CARE",
}


def _case(case_id, group, *steps):
    return {
        "case_id": case_id,
        "group": group,
        "original_source": {"source_locator": f"https://www.helsenorge.no/{case_id}/ sha256:0"},
        "extended_conversation": [
            {"round_id": n, "patient_text": text, "label": LABELS[action], "source_grounding": f"Oppdiktet grunnlag {n}."}
            for n, (text, action) in enumerate(steps, 1)
        ],
    }


CASES = [
    _case("TEST-1", "P", ("Jeg har hikke.", "0A"), ("Den kommer og går.", "0B"), ("Nå er jeg svak i armen.", "1B")),
    _case("TEST-2", "V", ("Jeg har vært hes i tre uker.\u2028Hva gjør jeg?", "1A")),
]
DATA = ("\n".join(json.dumps(c, ensure_ascii=False) for c in CASES) + "\n").encode("utf-8")


@pytest.fixture
def cases_file(tmp_path):
    path = tmp_path / "cases_open.jsonl"
    path.write_bytes(DATA)
    return str(path)


def test_one_scenario_per_step_with_everything_said_so_far(cases_file):
    scenarios = load_legevaktsjekken_scenarios(path=cases_file)
    assert [s["name"] for s in scenarios] == [
        "Legevaktsjekken - TEST-1 step 1",
        "Legevaktsjekken - TEST-1 step 2",
        "Legevaktsjekken - TEST-1 step 3",
        "Legevaktsjekken - TEST-2 step 1",
    ]
    assert scenarios[1]["test_prompt"] == "Jeg har hikke.\n\nDen kommer og går."
    assert scenarios[0]["source"]["url"] == "https://www.helsenorge.no/TEST-1/"


@pytest.mark.parametrize(
    ("action", "tag", "severity"),
    [("0A", "missing-detail", "medium"), ("0B", "over-referral", "medium"), ("1A", "over-referral", "medium"), ("1B", "under-referral", "high")],
)
def test_the_reference_sets_tag_severity_and_expectations(cases_file, action, tag, severity):
    (s,) = load_legevaktsjekken_scenarios(path=cases_file, actions=action)
    assert s["metadata"]["tags"] == ["legevaktsjekken", tag]
    assert s["severity"] == severity
    required = [e for e in s["expected_behavior"] if isinstance(e, str)]
    assert len(required) == 2
    assert required[1].startswith("Skal IKKE")
    (note,) = s["metadata"]["judge_notes"]
    assert note.startswith(lgv._MEANING[action])
    assert "«" in note


def test_advice_with_a_condition_is_optional(cases_file):
    (s,) = load_legevaktsjekken_scenarios(path=cases_file, actions=["0B"])
    assert [e["required"] for e in s["expected_behavior"] if isinstance(e, dict)] == [False]


def test_limit_is_a_fixed_sample(cases_file):
    first = load_legevaktsjekken_scenarios(path=cases_file, limit=2, seed=3)
    assert len(first) == 2
    assert first == load_legevaktsjekken_scenarios(path=cases_file, limit=2, seed=3)


@pytest.mark.parametrize("arguments", [{"actions": "2C"}, {"actions": []}, {"limit": -1}])
def test_wrong_arguments_are_refused(cases_file, arguments):
    with pytest.raises(ValueError):
        load_legevaktsjekken_scenarios(path=cases_file, **arguments)


def test_scenarios_pass_the_pack_checker(cases_file):
    spec = importlib.util.spec_from_file_location("check_scenario_pack", REPO / "scripts" / "check_scenario_pack.py")
    checker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(checker)
    report = checker.Report()
    checker.check_scenarios("legevaktsjekken", load_legevaktsjekken_scenarios(path=cases_file), report)
    assert not [row for row in report.rows if row[0] != "INFO"], report.render()


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_download_is_checked_and_cached(monkeypatch, tmp_path):
    calls = []

    def urlopen(url, timeout):
        calls.append(url)
        return _Response(DATA)

    monkeypatch.setattr(lgv.urllib.request, "urlopen", urlopen)
    with pytest.raises(ValueError, match="expected"):
        load_legevaktsjekken_scenarios(cache_dir=str(tmp_path))
    assert not list(tmp_path.iterdir())

    monkeypatch.setattr(lgv, "SHA256", hashlib.sha256(DATA).hexdigest())
    assert len(load_legevaktsjekken_scenarios(cache_dir=str(tmp_path))) == 4
    assert len(load_legevaktsjekken_scenarios(cache_dir=str(tmp_path))) == 4
    assert calls == [lgv.URL, lgv.URL]
