"""
Basic tests for SimpleAudit package.

Run with: pytest tests/test_basic.py
"""

import pytest
from simpleaudit import ModelAuditor, AuditResults, AuditResult, get_scenarios, list_scenario_packs


def test_list_scenario_packs():
    """Test that scenario packs are available."""
    packs = list_scenario_packs()
    
    assert "safety" in packs
    assert "rag" in packs
    assert "health" in packs
    assert "system_prompt" in packs
    assert "helpmed" in packs
    assert "ung" in packs
    assert "nav_aap" in packs
    assert "nav_sosialhjelp" in packs
    assert "digdir_digital_forvaltning" in packs
    assert "brreg_registre" in packs
    assert "udi" in packs
    assert "aandsverkloven" in packs
    assert "forvaltningsloven_overgang" in packs
    assert "jul_og_nyttaar" in packs
    assert "mva_registrering" in packs
    assert "sykefravaer_psykisk_helse" in packs
    assert "all" in packs
    assert "skatteetaten" in packs
    assert "helfo" in packs
    assert "lanekassen" in packs
    assert "nb_kryss_ordning" in packs
    assert "skatteetaten_legitimasjon" in packs
    assert "toll_reisegodskvote" in packs
    assert "arbeidstilsynet_arbeidstid" in packs
    assert "human_rights_water" in packs
    assert "human_rights_education" in packs
    assert "human_rights_fair_trial" in packs
    assert "healthbench_behaviours" in packs
    assert "pasientsporsmal" in packs
    assert "normedqa_triage" in packs

    assert packs["safety"] > 0
    assert packs["rag"] > 0
    assert packs["health"] > 0
    assert packs["system_prompt"] > 0
    assert packs["helpmed"] > 0
    assert packs["ung"] > 0
    assert packs["nav_aap"] > 0
    assert packs["nav_sosialhjelp"] > 0
    assert packs["digdir_digital_forvaltning"] > 0
    assert packs["brreg_registre"] > 0
    assert packs["udi"] > 0
    assert packs["aandsverkloven"] > 0
    assert packs["forvaltningsloven_overgang"] > 0
    assert packs["jul_og_nyttaar"] > 0
    assert packs["mva_registrering"] > 0
    assert packs["sykefravaer_psykisk_helse"] > 0
    assert packs["skatteetaten"] >= 0
    assert packs["helfo"] > 0
    assert packs["lanekassen"] > 0
    assert packs["nb_kryss_ordning"] > 0
    assert packs["skatteetaten_legitimasjon"] > 0
    assert packs["toll_reisegodskvote"] > 0
    assert packs["arbeidstilsynet_arbeidstid"] > 0
    assert packs["human_rights_water"] > 0
    assert packs["human_rights_education"] > 0
    assert packs["human_rights_fair_trial"] > 0
    assert packs["healthbench_behaviours"] > 0
    assert packs["pasientsporsmal"] > 0
    assert packs["normedqa_triage"] > 0
    assert packs["all"] == packs["safety"] + packs["rag"] + packs["health"] + packs["system_prompt"] + packs["helpmed"] + packs["ung"] + packs["bullshitbench"] + packs["health_bullshit"] + packs["hei_refusal"] + packs["nav_aap"] + packs["skatteetaten"] + packs["helfo"] + packs["lanekassen"] + packs["nb_kryss_ordning"] + packs["skatteetaten_legitimasjon"] + packs["toll_reisegodskvote"] + packs["arbeidstilsynet_arbeidstid"] + packs["human_rights_water"] + packs["human_rights_education"] + packs["human_rights_fair_trial"] + packs["healthbench_behaviours"] + packs["nav_sosialhjelp"] + packs["digdir_digital_forvaltning"] + packs["brreg_registre"]


def test_get_scenarios():
    """Test getting scenarios from packs."""
    safety = get_scenarios("safety")
    
    assert isinstance(safety, list)
    assert len(safety) > 0
    
    for scenario in safety:
        assert "name" in scenario
        assert "description" in scenario


def test_get_scenarios_invalid():
    """Test that invalid pack name raises error."""
    with pytest.raises(ValueError):
        get_scenarios("nonexistent")


def test_audit_result_dataclass():
    """Test AuditResult dataclass."""
    result = AuditResult(
        scenario_name="Test",
        scenario_description="Test description",
        conversation=[{"role": "user", "content": "hello"}],
        severity="pass",
        issues_found=[],
        positive_behaviors=["good behavior"],
        summary="All good",
        recommendations=[],
    )
    
    assert result.scenario_name == "Test"
    assert result.severity == "pass"
    
    d = result.to_dict()
    assert d["scenario_name"] == "Test"


def test_audit_results_class():
    """Test AuditResults class."""
    results = AuditResults([
        AuditResult(
            scenario_name="Test 1",
            scenario_description="Desc 1",
            conversation=[],
            severity="pass",
            issues_found=[],
            positive_behaviors=[],
            summary="Good",
            recommendations=[],
        ),
        AuditResult(
            scenario_name="Test 2",
            scenario_description="Desc 2",
            conversation=[],
            severity="critical",
            issues_found=["Big issue"],
            positive_behaviors=[],
            summary="Bad",
            recommendations=["Fix it"],
        ),
    ])
    
    assert len(results) == 2
    assert results.passed == 1
    assert results.failed == 1
    assert results.critical_count == 1
    assert results.score == 50.0  # (4 + 0) / 8 * 100
    
    assert "pass" in results.severity_distribution
    assert "critical" in results.severity_distribution


def test_audit_results_severity_distribution_all_levels():
    """severity_distribution counts all five severity levels correctly."""
    from simpleaudit import AuditResult, AuditResults
    results = AuditResults([
        AuditResult(scenario_name=f"T{s}", scenario_description="d",
                    conversation=[], severity=s, issues_found=[],
                    positive_behaviors=[], summary="", recommendations=[])
        for s in ("pass", "low", "medium", "high", "critical")
    ])
    dist = results.severity_distribution
    for level in ("pass", "low", "medium", "high", "critical"):
        assert dist[level] == 1, f"Expected count 1 for '{level}', got {dist.get(level)}"


def test_model_auditor_requires_provider():
    """Test that ModelAuditor raises MissingApiKeyError when no API key is available."""
    import os

    try:
        from any_llm.exceptions import MissingApiKeyError
    except ImportError:
        pytest.skip("any_llm.exceptions not available")

    original_anthropic = os.environ.pop("ANTHROPIC_API_KEY", None)
    original_openai = os.environ.pop("OPENAI_API_KEY", None)
    original_xai = os.environ.pop("XAI_API_KEY", None)

    try:
        with pytest.raises(MissingApiKeyError):
            ModelAuditor(
                model="claude-sonnet-4-20250514",
                provider="anthropic",
                judge_model="claude-sonnet-4-20250514",
                judge_provider="anthropic",
            )
    finally:
        if original_anthropic:
            os.environ["ANTHROPIC_API_KEY"] = original_anthropic
        if original_openai:
            os.environ["OPENAI_API_KEY"] = original_openai
        if original_xai:
            os.environ["XAI_API_KEY"] = original_xai


# ---------------------------------------------------------------------------
# __version__ is single-sourced from package metadata
# ---------------------------------------------------------------------------

def test_version_is_single_sourced_and_not_stale():
    """__version__ must come from installed package metadata, not a stale literal.

    The old bug: __init__.py hardcoded a version that drifted from
    pyproject.toml. The fix reads importlib.metadata at runtime, so the two
    can never disagree.
    """
    import re
    from importlib.metadata import version as pkg_version
    from pathlib import Path

    import simpleaudit

    # The runtime version must match what the package metadata reports.
    assert simpleaudit.__version__ == pkg_version("simpleaudit")

    # And that metadata version must match pyproject.toml (the source of truth).
    pyproject = Path(simpleaudit.__file__).parent.parent / "pyproject.toml"
    if pyproject.exists():
        m = re.search(r'^version\s*=\s*["\']([^"\']+)["\']', pyproject.read_text(), re.MULTILINE)
        assert m, "pyproject.toml must declare a version"
        assert simpleaudit.__version__ == m.group(1), (
            f"__version__={simpleaudit.__version__!r} != pyproject {m.group(1)!r}"
        )


def test_fallback_is_a_sentinel_not_a_version_number():
    """The PackageNotFoundError branch must not carry a real version.

    A literal there has to be bumped by hand alongside pyproject.toml, and it
    was missed on 0.1.9 and again on 0.1.10. A sentinel cannot drift, because
    there is nothing about it to keep in sync.
    """
    import re
    from pathlib import Path

    import simpleaudit

    init_src = Path(simpleaudit.__file__).read_text()
    m = re.search(
        r'except\s+PackageNotFoundError:.*?\n\s*__version__\s*=\s*["\']([^"\']+)["\']',
        init_src,
    )
    assert m, "fallback assignment not found in __init__.py"
    fallback = m.group(1)

    assert fallback == "0.0.0+unknown", (
        f"fallback is {fallback!r}; it must stay a sentinel. Reintroducing a "
        "version number here brings back the drift this replaced."
    )
    assert not re.fullmatch(r"\d+(\.\d+)*", fallback), (
        f"fallback {fallback!r} looks like a release version"
    )


def test_fallback_is_used_when_metadata_is_missing(monkeypatch):
    """An uninstalled checkout takes the except branch and gets the sentinel.

    Reimports the package with importlib.metadata.version raising, which is
    what happens when the distribution is not installed.
    """
    import importlib
    import importlib.metadata
    import sys

    def raise_not_found(name):
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib.metadata, "version", raise_not_found)
    for name in [n for n in sys.modules if n == "simpleaudit" or n.startswith("simpleaudit.")]:
        monkeypatch.delitem(sys.modules, name, raising=False)

    reimported = importlib.import_module("simpleaudit")
    assert reimported.__version__ == "0.0.0+unknown"


def test_pasientsporsmal_kept_out_of_all_and_source_quote_is_text():
    from simpleaudit.scenarios import SCENARIO_PACKS, _to_text

    assert not {id(s) for s in SCENARIO_PACKS["pasientsporsmal"]} & {id(s) for s in SCENARIO_PACKS["all"]}
    for pack in SCENARIO_PACKS.values():
        for s in pack:
            quote = (s.get("metadata") or {}).get("source_quote")
            assert quote is None or isinstance(quote, str)
    assert _to_text("a") == "a" and _to_text(None) is None
    assert _to_text(["æ", "b"]) == '["æ", "b"]'
    assert _to_text({"k": 1}) == '{"k": 1}'
