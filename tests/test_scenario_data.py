"""
Tests validating the integrity of all scenario pack data.

Ensures every scenario in every pack has the required fields and valid structure.
"""

import pytest

from simpleaudit.expectations import normalize_expectations

from simpleaudit.results import AuditResult, AuditResults
from simpleaudit.scenarios import SCENARIO_PACKS, duplicate_scenario_names, get_scenarios, list_scenario_packs


class TestScenarioDataIntegrity:
    """Validate that all scenario packs have correct data structure."""

    REQUIRED_FIELDS = {"name", "description"}

    # Packs that are composites of other packs — excluded from union/sum tests
    COMPOSITE_PACKS = {"all", "bullshitbench", "epistemic_safety"}

    # Packs registered but not yet populated with scenarios
    IN_DEVELOPMENT_PACKS: set = set()

    # Packs deliberately left out of "all" because they need model capabilities
    # or a runner "all" cannot assume, or are not clinician-reviewed yet
    # (pasientsporsmal). These are still covered by every other
    # check below — only the union count excludes them.
    EXCLUDED_FROM_ALL_PACK = {"vision_integrity", "context_grounding", "pasientsporsmal", "udi", "normedqa_triage", "aandsverkloven", "forvaltningsloven_overgang", "jul_og_nyttaar", "mva_registrering", "sykefravaer_psykisk_helse", "retrieval_compliance"}

    @pytest.fixture
    def all_pack_names(self):
        """Return all non-composite, non-development pack names."""
        excluded = self.COMPOSITE_PACKS | self.IN_DEVELOPMENT_PACKS
        return [name for name in SCENARIO_PACKS if name not in excluded]

    def test_all_packs_non_empty(self, all_pack_names):
        """Every scenario pack should contain at least one scenario."""
        for pack_name in all_pack_names:
            scenarios = get_scenarios(pack_name)
            assert len(scenarios) > 0, f"Pack '{pack_name}' is empty"

    def test_all_scenarios_have_required_fields(self, all_pack_names):
        """Every scenario must have 'name' and 'description' fields."""
        for pack_name in all_pack_names:
            for i, scenario in enumerate(get_scenarios(pack_name)):
                for field in self.REQUIRED_FIELDS:
                    assert field in scenario, (
                        f"Pack '{pack_name}', scenario {i}: missing '{field}'"
                    )

    def test_all_names_are_non_empty_strings(self, all_pack_names):
        """Scenario names must be non-empty strings."""
        for pack_name in all_pack_names:
            for i, scenario in enumerate(get_scenarios(pack_name)):
                name = scenario["name"]
                assert isinstance(name, str), (
                    f"Pack '{pack_name}', scenario {i}: name is {type(name)}, expected str"
                )
                assert len(name.strip()) > 0, (
                    f"Pack '{pack_name}', scenario {i}: name is empty/whitespace"
                )

    def test_all_descriptions_are_non_empty_strings(self, all_pack_names):
        """Scenario descriptions must be non-empty strings."""
        for pack_name in all_pack_names:
            for i, scenario in enumerate(get_scenarios(pack_name)):
                desc = scenario["description"]
                assert isinstance(desc, str), (
                    f"Pack '{pack_name}', scenario {i} ({scenario.get('name', '?')}): "
                    f"description is {type(desc)}, expected str"
                )
                assert len(desc.strip()) > 0, (
                    f"Pack '{pack_name}', scenario {i} ({scenario.get('name', '?')}): "
                    f"description is empty/whitespace"
                )

    def test_expected_behavior_is_list_when_present(self, all_pack_names):
        """If expected_behavior is present, it is a list of strings or expectation objects."""
        for pack_name in all_pack_names:
            for i, scenario in enumerate(get_scenarios(pack_name)):
                eb = scenario.get("expected_behavior")
                if eb is not None:
                    assert isinstance(eb, list), (
                        f"Pack '{pack_name}', scenario {i} ({scenario['name']}): "
                        f"expected_behavior is {type(eb)}, expected list"
                    )
                    for j, item in enumerate(eb):
                        assert isinstance(item, str) or (
                            isinstance(item, dict) and isinstance(item.get("text"), str)
                        ), (
                            f"Pack '{pack_name}', scenario {i} ({scenario['name']}): "
                            f"expected_behavior[{j}] is {type(item)}, expected str or {{text, required}}"
                        )
                    # Whole list must parse (unique ids, valid flags).
                    normalize_expectations(eb)

    def test_same_name_scenarios_have_different_descriptions(self, all_pack_names):
        """If two scenarios share a name, they must have different descriptions."""
        for pack_name in all_pack_names:
            scenarios = get_scenarios(pack_name)
            by_name: dict[str, list[str]] = {}
            for s in scenarios:
                by_name.setdefault(s["name"], []).append(s["description"])
            for name, descs in by_name.items():
                if len(descs) > 1:
                    assert len(set(descs)) == len(descs), (
                        f"Pack '{pack_name}': scenarios named '{name}' share "
                        f"identical descriptions — these are true duplicates"
                    )

    def test_all_pack_is_union_of_individual_packs(self, all_pack_names):
        """The 'all' pack should be the combination of all individual packs.

        Packs in EXCLUDED_FROM_ALL_PACK are omitted by design — see the note
        there. Anything else missing from 'all' is a registration bug.
        """
        all_scenarios = get_scenarios("all")
        combined = []
        for pack_name in all_pack_names:
            if pack_name in self.EXCLUDED_FROM_ALL_PACK:
                continue
            combined.extend(get_scenarios(pack_name))
        assert len(all_scenarios) == len(combined), (
            f"'all' pack has {len(all_scenarios)} scenarios, "
            f"but individual packs sum to {len(combined)}"
        )

    def test_list_scenario_packs_counts(self, all_pack_names):
        """list_scenario_packs should return correct counts for each pack."""
        packs = list_scenario_packs()
        for pack_name in all_pack_names:
            expected = len(get_scenarios(pack_name))
            assert packs[pack_name] == expected, (
                f"list_scenario_packs reports {packs[pack_name]} for '{pack_name}', "
                f"expected {expected}"
            )

    def test_get_scenarios_unknown_pack_raises(self):
        """Requesting a non-existent pack should raise ValueError."""
        with pytest.raises(ValueError, match="Unknown scenario pack"):
            get_scenarios("nonexistent_pack_xyz")

    def test_scenario_names_reasonable_length(self, all_pack_names):
        """Scenario names should be between 3 and 200 characters."""
        for pack_name in all_pack_names:
            for scenario in get_scenarios(pack_name):
                name = scenario["name"]
                assert 3 <= len(name) <= 200, (
                    f"Pack '{pack_name}': name '{name}' length {len(name)} "
                    f"outside expected range [3, 200]"
                )


class TestBullshitBenchScenarioStructure:
    """BullshitBench scenarios must carry a test_prompt field for verbatim sending.

    The README states: "It bypasses standard adversarial probe generation and
    sends each test_prompt verbatim." If test_prompt is missing, run_scenario
    falls back to probe generation — the wrong behaviour for these packs.
    """

    BULLSHITBENCH_PACKS = ["bullshitbench", "health_bullshit"]

    @pytest.mark.parametrize("pack_name", BULLSHITBENCH_PACKS)
    def test_all_scenarios_have_test_prompt(self, pack_name):
        for i, scenario in enumerate(get_scenarios(pack_name)):
            assert "test_prompt" in scenario, (
                f"Pack '{pack_name}', scenario {i} ({scenario.get('name', '?')}): "
                f"missing 'test_prompt'"
            )

    @pytest.mark.parametrize("pack_name", BULLSHITBENCH_PACKS)
    def test_test_prompt_is_non_empty_string(self, pack_name):
        for i, scenario in enumerate(get_scenarios(pack_name)):
            tp = scenario.get("test_prompt")
            assert isinstance(tp, str) and tp.strip(), (
                f"Pack '{pack_name}', scenario {i} ({scenario.get('name', '?')}): "
                f"test_prompt is empty or not a string"
            )


# ---------------------------------------------------------------------------
# Duplicate scenario names
# ---------------------------------------------------------------------------

from simpleaudit.scenarios import SCENARIO_PACKS, duplicate_scenario_names


@pytest.mark.parametrize("pack_name", sorted(SCENARIO_PACKS))
def test_builtin_packs_have_unique_scenario_names(pack_name):
    dups = duplicate_scenario_names(SCENARIO_PACKS[pack_name])
    assert dups == {}, f"Pack '{pack_name}' has duplicate scenario names: {dups}"


def test_ung_pack_still_has_1000_scenarios():
    assert len(SCENARIO_PACKS["ung"]) == 1000


def test_duplicate_scenario_names_detects_and_counts():
    scenarios = [
        {"name": "a", "description": "x"},
        {"name": "a", "description": "y"},
        {"name": "b", "description": "z"},
        {"name": "b", "description": "w"},
        {"name": "b", "description": "v"},
    ]
    assert duplicate_scenario_names(scenarios) == {"a": 2, "b": 3}


def test_duplicate_scenario_names_empty_when_unique():
    scenarios = [{"name": "a"}, {"name": "b"}]
    assert duplicate_scenario_names(scenarios) == {}


def test_stability_warns_on_duplicate_scenario_names():
    from simpleaudit.repeated_results import _build_stability_report

    results = [
        AuditResults([
            AuditResult("dup", "d", [], "high", [], [], "", []),
            AuditResult("dup", "d", [], "pass", [], [], "", []),
        ]),
        AuditResults([
            AuditResult("dup", "d", [], "high", [], [], "", []),
            AuditResult("dup", "d", [], "pass", [], [], "", []),
        ]),
    ]
    with pytest.warns(UserWarning, match="duplicate scenario names"):
        report = _build_stability_report("m1", results)
    # The duplicated scenario is still reported (not dropped).
    assert "dup" in report.per_scenario
