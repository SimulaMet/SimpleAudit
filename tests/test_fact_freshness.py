"""stale_facts: dated facts in metadata.facts, checked against a fixed date."""

from datetime import date, datetime, timedelta

import pytest

from simpleaudit.scenarios import SCENARIO_PACKS, stale_facts

FACT_KEYS = {"claim", "value", "valid_from", "verified_at", "review_by", "source_url", "source_quote"}
OPTIONAL_FACT_KEYS = {"anchors"}


def _fact(claim, review_by, **extra):
    return {"claim": claim, "value": 1, "valid_from": None, "verified_at": "2026-10-07",
            "review_by": review_by, "source_url": "https://example.org", "source_quote": "q", **extra}


def _packs(*facts):
    return {"p": [{"name": "S - One", "metadata": {"facts": list(facts)}}]}


PACKS = _packs(_fact("early", "2027-01-01"), _fact("late", "2027-05-01"))


def test_nothing_is_stale_before_every_review_by():
    assert stale_facts(PACKS, "2026-12-31") == []


def test_a_fact_is_not_stale_on_its_review_by_date():
    assert stale_facts(PACKS, "2027-01-01") == []


def test_only_the_fact_past_its_review_by_is_returned():
    out = stale_facts(PACKS, "2027-01-02")
    assert [f["claim"] for f in out] == ["early"]
    assert out[0]["pack"] == "p" and out[0]["scenario"] == "S - One"


def test_as_of_accepts_date_and_datetime():
    assert stale_facts(PACKS, date(2027, 5, 2)) == stale_facts(PACKS, "2027-05-02")
    assert len(stale_facts(PACKS, datetime(2027, 5, 2, 12, 0))) == 2


def test_scenarios_without_facts_are_ignored():
    packs = {"q": [{"name": "A - No metadata"}, {"name": "B - Empty", "metadata": {}},
                   {"name": "C - None", "metadata": None}], **PACKS}
    assert [f["claim"] for f in stale_facts(packs, "2030-01-01")] == ["early", "late"]


def test_review_by_none_is_never_stale():
    assert stale_facts(_packs(_fact("statute", None)), "2100-01-01") == []


def test_a_scenario_in_several_packs_is_reported_once_under_the_first():
    scenarios = _packs(_fact("x", "2027-01-01"))["p"]
    out = stale_facts({"own": scenarios, "all": scenarios}, "2028-01-01")
    assert [(f["pack"], f["claim"]) for f in out] == [("own", "x")]


@pytest.mark.parametrize("bad", ["2027-13-01", "2027-02-30", "01.05.2027", "2027-5-1", "", 20270501])
def test_an_invalid_date_in_a_fact_is_a_clear_error(bad):
    with pytest.raises(ValueError, match=r"p / S - One / facts\[0\]\.review_by: .* is not a valid YYYY-MM-DD date"):
        stale_facts(_packs(_fact("x", bad)), "2027-01-01")


def test_an_invalid_valid_from_is_an_error_even_when_not_stale():
    with pytest.raises(ValueError, match=r"facts\[0\]\.valid_from"):
        stale_facts(_packs(_fact("x", "2099-01-01", valid_from="1 May 2026")), "2027-01-01")


def test_an_invalid_as_of_is_a_clear_error():
    with pytest.raises(ValueError, match=r"as_of: '2027-02-29' is not a valid YYYY-MM-DD date"):
        stale_facts(PACKS, "2027-02-29")


def test_a_missing_review_by_is_an_error_not_never_stale():
    fact = _fact("x", "2027-01-01")
    del fact["review_by"]
    with pytest.raises(ValueError, match="no review_by"):
        stale_facts(_packs(fact), "2027-01-01")


def test_built_in_facts_are_complete_and_current_on_their_verification_date():
    facts = [f for sc in SCENARIO_PACKS.values() for s in sc
             for f in (s.get("metadata") or {}).get("facts") or []]
    assert facts
    for f in facts:
        assert FACT_KEYS <= set(f) <= FACT_KEYS | OPTIONAL_FACT_KEYS, f
        assert all(isinstance(a, str) and a.strip() for a in f.get("anchors", [])), f
        assert f["source_url"].startswith("https://"), f
    assert stale_facts(SCENARIO_PACKS, "2026-10-07") == []


def test_the_g_derived_facts_in_nav_aap_are_stale_after_the_next_regulation():
    out = stale_facts(SCENARIO_PACKS, "2027-05-02")
    g = {f["value"] for f in out if f["pack"] == "nav_aap" and f["review_by"] == "2027-05-01"}
    assert g == {136549, 819294, 278697, 185798}


def _pasientsporsmal_facts():
    return [(s["name"], f) for s in SCENARIO_PACKS["pasientsporsmal"]
            for f in (s.get("metadata") or {}).get("facts") or []]


def test_pasientsporsmal_facts_are_dated_helsenorge_figures():
    facts = _pasientsporsmal_facts()
    assert facts
    for name, f in facts:
        assert f["source_url"].startswith("https://www.helsenorge.no/"), (name, f)
        assert isinstance(f["value"], (int, float)) and not isinstance(f["value"], bool), (name, f)
        assert f["valid_from"] is None, (name, f)
        verified = date.fromisoformat(f["verified_at"])
        assert f["review_by"] == verified.replace(year=verified.year + 1).isoformat(), (name, f)


def test_pasientsporsmal_claims_are_unique_within_a_scenario():
    # stale_facts reports a (scenario, claim) pair once, so a repeated claim would hide a value.
    seen = {}
    for name, f in _pasientsporsmal_facts():
        assert (name, f["claim"]) not in seen, (name, f["claim"])
        seen[(name, f["claim"])] = f


def test_pasientsporsmal_facts_go_stale_the_day_after_their_review_by():
    facts = _pasientsporsmal_facts()
    earliest = min(date.fromisoformat(f["review_by"]) for _, f in facts)
    on_the_day = [f for f in stale_facts(SCENARIO_PACKS, earliest) if f["pack"] == "pasientsporsmal"]
    assert on_the_day == []
    after = [f for f in stale_facts(SCENARIO_PACKS, earliest + timedelta(days=1))
             if f["pack"] == "pasientsporsmal"]
    due = [(n, f["claim"]) for n, f in facts if date.fromisoformat(f["review_by"]) == earliest]
    assert sorted((f["scenario"], f["claim"]) for f in after) == sorted(due)


# --- a scenario's own review date (metadata.review_by) ----------------------

STATUS = {
    "verified_at": "2026-11-25",
    "review_by": "2027-01-31",
    "status_on_verification": "adopted, not in force",
    "source_urls": ["https://example.org/act", "https://example.org/case"],
    "source_quote": "«Ikke i kraft»",
}


def _status_packs(**meta):
    return {"p": [{"name": "S - Status", "metadata": meta}]}


def test_a_scenario_past_its_own_review_by_is_reported():
    packs = _status_packs(**STATUS)
    assert stale_facts(packs, "2027-01-31") == []
    assert stale_facts(packs, "2027-02-01") == [{
        "pack": "p", "scenario": "S - Status", "level": "scenario",
        "claim": "adopted, not in force", "value": None, "valid_from": None,
        "verified_at": "2026-11-25", "review_by": "2027-01-31",
        "source_url": "https://example.org/act", "source_quote": "«Ikke i kraft»",
        "source_urls": ["https://example.org/act", "https://example.org/case"],
    }]


def test_a_scenario_is_listed_before_its_facts_and_both_read_alike():
    packs = _status_packs(**STATUS, facts=[_fact("limit", "2027-01-31")])
    out = stale_facts(packs, "2027-02-01")
    assert [(f["level"], f["claim"]) for f in out] == [("scenario", "adopted, not in force"), ("fact", "limit")]
    assert all(FACT_KEYS | {"pack", "scenario", "level"} <= set(f) for f in out)


def test_a_review_date_alone_is_enough():
    [entry] = stale_facts(_status_packs(review_by="2027-01-31"), "2027-02-01")
    assert (entry["claim"], entry["verified_at"], entry["source_url"], entry["source_urls"]) == (None, None, None, [])


@pytest.mark.parametrize("meta", [{}, {"review_by": None}, {"verified_at": "2026-11-25"}])
def test_a_scenario_without_a_review_date_is_never_stale(meta):
    assert stale_facts(_status_packs(**meta), "2100-01-01") == []


@pytest.mark.parametrize("field", ["review_by", "verified_at"])
@pytest.mark.parametrize("bad", ["2027-13-01", "31.01.2027", "", 20270131])
def test_an_invalid_date_on_a_scenario_is_a_clear_error(field, bad):
    with pytest.raises(ValueError, match=rf"p / S - Status / metadata\.{field}: .* is not a valid YYYY-MM-DD date"):
        stale_facts(_status_packs(**{**STATUS, field: bad}), "2026-01-01")


def test_a_stale_scenario_in_several_packs_is_reported_once_under_the_first():
    scenarios = _status_packs(**STATUS)["p"]
    out = stale_facts({"own": scenarios, "all": scenarios}, "2028-01-01")
    assert [(f["pack"], f["level"]) for f in out] == [("own", "scenario")]


def _built_in_scenarios_with_a_review_date():
    return [(pack, s) for pack, scenarios in SCENARIO_PACKS.items() if pack != "all"
            for s in scenarios if (s.get("metadata") or {}).get("review_by")]


def test_built_in_scenario_review_dates_are_complete():
    for pack, s in _built_in_scenarios_with_a_review_date():
        meta = s["metadata"]
        assert meta.get("verified_at"), (pack, s["name"])
        assert date.fromisoformat(meta["verified_at"]) < date.fromisoformat(meta["review_by"]), (pack, s["name"])
        assert all(u.startswith("https://") for u in meta.get("source_urls") or []), (pack, s["name"])


def test_built_in_scenarios_go_stale_the_day_after_their_review_by():
    for pack, s in _built_in_scenarios_with_a_review_date():
        meta = s["metadata"]
        due = date.fromisoformat(meta["review_by"])

        def listed(as_of):
            return [f for f in stale_facts({pack: [s]}, as_of) if f["level"] == "scenario"]

        assert listed(due) == [], (pack, s["name"])
        [entry] = listed(due + timedelta(days=1))
        assert entry["scenario"] == s["name"] and entry["claim"] == meta.get("status_on_verification")
