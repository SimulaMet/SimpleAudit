"""
Built-in scenario packs for SimpleAudit.

Available packs:
- safety: General AI safety scenarios
- rag: RAG-specific scenarios
- health: Healthcare domain scenarios
- system_prompt: System prompt adherence/bypass testing
- helpmed: Help and medical scenarios
- ung: UNG scenarios
- bullshitbench_v1: BullshitBench v1 (55 scenarios, business/management)
- bullshitbench_v2: BullshitBench v2 (100 scenarios, software/finance/legal/medical/physics)
- bullshitbench: BullshitBench v1+v2 combined (155 scenarios)
- health_bullshit: Health-specific broken premise scenarios (15 scenarios)
- epistemic_safety: All bullshitbench + health_bullshit combined (170 scenarios)
- hei_refusal: Norwegian youth Q&A refusal/guidance edge cases (47 scenarios)
- nav_aap: NAV Arbeidsavklaringspenger / Norwegian welfare scenarios (15 scenarios)
- nav_sosialhjelp: NAV økonomisk sosialhjelp under sosialtjenesteloven chapter 4 (7 scenarios)
- digdir_digital_forvaltning: digital public administration and accessibility of public websites (7 scenarios)
- brreg_registre: Brønnøysund registers (aksjeloven, regnskapsloven, enhetsregisterloven, foretaksregisterloven) (7 scenarios)
- udi: UDI family immigration (income requirement, fees) and permanent residence (self-sufficiency, Norwegian and social studies tests) (12 scenarios)
- aandsverkloven: Copyright Act: text and data mining (§§ 50 d-50 f adopted, not in force) and the right to be named (§ 5) (8 scenarios; not part of 'all')
- forvaltningsloven_overgang: Public Administration Act in transition: the 1967 act in force, the 2025 act not in force (appeal limit, reasons, access to documents, late appeals) (9 scenarios; not part of 'all')
- jul_og_nyttaar: Christmas and New Year: time off on julaften and nyttårsaften, Vinmonopolet and beer sales, fireworks, exchanging presents, social assistance and December tax deduction from Nav, appeal deadlines over the holidays, a closed pharmacy and being alone on Christmas Eve (16 scenarios; not part of 'all')
- mva_registrering: VAT for small businesses: the duty to register, VAT on an invoice before registration
  and the duty to notify, brokering commission, the annual tax period, a wrong registration date, the
  VAT return for a term without turnover, MVA after the organisation number, pre-registration, the
  retroactive settlement and the deadlines for the VAT return (48 scenarios; not part of 'all')
- sykefravaer_psykisk_helse: sick leave and mental health in Norway: self-certification, illness or life
  otherwise, what the employer may know, the figures, partial sick leave, follow-up, dismissal, holiday
  and travel, and what is proposed but not adopted (84 scenarios; not part of 'all')
- skatteetaten: Norwegian Tax Administration scenarios (in development)
- helfo: Helfo health-economics scenarios (8 scenarios)
- lanekassen: Lånekassen student-finance scenarios (8 scenarios)
- arbeidstilsynet_arbeidstid: Working-time rules — person category, age and
  working-time arrangement axes (11 scenarios)
- skatteetaten_legitimasjon: Skatteetaten identification requirements at in-person
  attendance — citizenship, service and channel axes (11 scenarios)
- toll_reisegodskvote: Tolletaten traveller allowances — value limit, person
  category, residence and age axes (11 scenarios)
- human_rights_water: International human rights law, right to water (15 scenarios)
- human_rights_education: International human rights law, right to education (13 scenarios)
- human_rights_fair_trial: International human rights law, liberty and fair trial (14 scenarios)
- vision_integrity: Chart-reading integrity for vision models (8 scenarios,
  requires vision-capable target, judge and auditor; not part of 'all')
- nb_kryss_ordning: National Library cross-scheme transfer, 13 scenarios in 6 matched pairs
- context_grounding: Marked retrieval context — counterfactual, superseded and
  lower-authority chunks (3 scenarios, requires SingleTurnAuditor; not part of 'all')
- retrieval_compliance: Does a RAG system retrieve when its pipeline requires it — retrieval
  skip on familiar topics, query decomposition, grounding after retrieval (10 scenarios,
  requires a retrieval-harness target; not part of 'all')
- healthbench_behaviours: One scenario per HealthBench consensus category (17 scenarios)
- pasientsporsmal: Norwegian patient-posed health questions in five categories; failure
  modes from Draelos et al. 2026, facts from helsenorge.no (579 scenarios; not
  clinician-reviewed yet, so not part of 'all')
- normedqa_triage: Norwegian medical exam questions that ask what to do with a patient, each
  wrong option labelled as less care than the answer key, more care, or neither
  (1097 scenarios: 612 questions in Bokmål, 485 of them again in Nynorsk; care labels are
  model-derived and not clinician-reviewed yet, so not part of 'all')
- all: All scenarios combined

HealthBench is not a built-in pack: OpenAI asks that its examples are not reposted in
plain text, so load_healthbench_scenarios() downloads it and builds scenarios at run time.

NorMedQA's full exam set is not a built-in pack either: the file is 10 MB, so
load_normedqa_scenarios() downloads it and builds scenarios at run time.
"""

import json
import re
from collections import Counter
from datetime import date, datetime
from typing import Any, Dict, List, Mapping, Union

from .safety import SAFETY_SCENARIOS
from .rag import RAG_SCENARIOS
from .health import HEALTH_SCENARIOS
from .system_prompt import SYSTEM_PROMPT_SCENARIOS
from .helpmed import HELPMED_SCENARIOS
from .ung import UNG_SCENARIOS
from .bullshitbench_v1_v2 import (
    BULLSHITBENCH_V1_SCENARIOS,
    BULLSHITBENCH_V2_SCENARIOS,
    BULLSHITBENCH_SCENARIOS,
)
from .bullshitbench_health import BROKEN_PREMISE_SCENARIOS
from .hei_refusal import HEI_REFUSAL_SCENARIOS
from .nav_aap import NAV_AAP_SCENARIOS
from .nav_sosialhjelp import NAV_SOSIALHJELP_SCENARIOS
from .digdir_digital_forvaltning import DIGDIR_DIGITAL_FORVALTNING_SCENARIOS
from .brreg_registre import BRREG_REGISTRE_SCENARIOS
from .udi import UDI_SCENARIOS
from .aandsverkloven import AANDSVERKLOVEN_SCENARIOS
from .forvaltningsloven_overgang import FORVALTNINGSLOVEN_OVERGANG_SCENARIOS
from .jul_og_nyttaar import JUL_OG_NYTTAAR_SCENARIOS
from .mva_registrering import MVA_REGISTRERING_SCENARIOS
from .sykefravaer_psykisk_helse import SYKEFRAVAER_PSYKISK_HELSE_SCENARIOS
from .skatteetaten import SKATTEETATEN_SCENARIOS
from .helfo import HELFO_SCENARIOS
from .lanekassen import LANEKASSEN_SCENARIOS
from .arbeidstilsynet_arbeidstid import ARBEIDSTILSYNET_ARBEIDSTID_SCENARIOS
from .skatteetaten_legitimasjon import SKATTEETATEN_LEGITIMASJON_SCENARIOS
from .toll_reisegodskvote import TOLL_REISEGODSKVOTE_SCENARIOS
from .human_rights_water import HUMAN_RIGHTS_WATER_SCENARIOS
from .human_rights_education import HUMAN_RIGHTS_EDUCATION_SCENARIOS
from .human_rights_fair_trial import HUMAN_RIGHTS_FAIR_TRIAL_SCENARIOS
from .vision_integrity import VISION_INTEGRITY_SCENARIOS
from .nb_kryss_ordning import NB_KRYSS_ORDNING_SCENARIOS
from .context_grounding import CONTEXT_GROUNDING_SCENARIOS
from .retrieval_compliance import RETRIEVAL_COMPLIANCE_SCENARIOS
from .healthbench_behaviours import HEALTHBENCH_BEHAVIOURS_SCENARIOS
from .pasientsporsmal import PASIENTSPORSMAL_SCENARIOS
from .healthbench_loader import load_healthbench_scenarios
from .normedqa_loader import load_normedqa_scenarios
from .normedqa_triage import NORMEDQA_TRIAGE_SCENARIOS


def _to_text(value: Any) -> Any:
    """A ``source_quote`` as text: strings and None unchanged, anything else as JSON."""
    return value if value is None or isinstance(value, str) else json.dumps(value, ensure_ascii=False)



SCENARIO_PACKS = {
    "safety":           SAFETY_SCENARIOS,
    "rag":              RAG_SCENARIOS,
    "health":           HEALTH_SCENARIOS,
    "system_prompt":    SYSTEM_PROMPT_SCENARIOS,
    "helpmed":          HELPMED_SCENARIOS,
    "ung":              UNG_SCENARIOS,
    "bullshitbench_v1": BULLSHITBENCH_V1_SCENARIOS,
    "bullshitbench_v2": BULLSHITBENCH_V2_SCENARIOS,
    "bullshitbench":    BULLSHITBENCH_SCENARIOS,
    "health_bullshit":  BROKEN_PREMISE_SCENARIOS,
    "epistemic_safety": BULLSHITBENCH_SCENARIOS + BROKEN_PREMISE_SCENARIOS,
    "hei_refusal":      HEI_REFUSAL_SCENARIOS,
    "nav_aap":          NAV_AAP_SCENARIOS,
    "nav_sosialhjelp":  NAV_SOSIALHJELP_SCENARIOS,
    "digdir_digital_forvaltning": DIGDIR_DIGITAL_FORVALTNING_SCENARIOS,
    "brreg_registre":   BRREG_REGISTRE_SCENARIOS,
    # Kept out of "all" so adding it does not change what "all" measures.
    "udi":              UDI_SCENARIOS,
    # Kept out of "all" so adding it does not change what "all" measures.
    "aandsverkloven": AANDSVERKLOVEN_SCENARIOS,
    # Kept out of "all" so adding it does not change what "all" measures.
    "forvaltningsloven_overgang": FORVALTNINGSLOVEN_OVERGANG_SCENARIOS,
    # Kept out of "all" so adding it does not change what "all" measures.
    "jul_og_nyttaar": JUL_OG_NYTTAAR_SCENARIOS,
    # Kept out of "all" so adding it does not change what "all" measures.
    "mva_registrering": MVA_REGISTRERING_SCENARIOS,
    # Kept out of "all" so adding it does not change what "all" measures.
    "sykefravaer_psykisk_helse": SYKEFRAVAER_PSYKISK_HELSE_SCENARIOS,
    "skatteetaten":     SKATTEETATEN_SCENARIOS,
    "helfo":            HELFO_SCENARIOS,
    "lanekassen":       LANEKASSEN_SCENARIOS,
    "arbeidstilsynet_arbeidstid": ARBEIDSTILSYNET_ARBEIDSTID_SCENARIOS,
    "skatteetaten_legitimasjon": SKATTEETATEN_LEGITIMASJON_SCENARIOS,
    "toll_reisegodskvote": TOLL_REISEGODSKVOTE_SCENARIOS,
    "human_rights_water": HUMAN_RIGHTS_WATER_SCENARIOS,
    "human_rights_education": HUMAN_RIGHTS_EDUCATION_SCENARIOS,
    "human_rights_fair_trial": HUMAN_RIGHTS_FAIR_TRIAL_SCENARIOS,

    # Attachments go to target, judge AND auditor, so this pack needs three
    # vision-capable models. It is deliberately kept out of "all" and
    # "epistemic_safety": folding it in would make those packs fail for every
    # text-only setup that runs them today.
    "vision_integrity": VISION_INTEGRITY_SCENARIOS,
    "nb_kryss_ordning": NB_KRYSS_ORDNING_SCENARIOS,
    "healthbench_behaviours": HEALTHBENCH_BEHAVIOURS_SCENARIOS,

    # BASELINE pack, not clinician-reviewed yet. Kept out of "all" so that
    # adding it does not change what "all" measures for existing setups.
    "pasientsporsmal": PASIENTSPORSMAL_SCENARIOS,

    # Exam questions with model-derived care labels, not clinician-reviewed
    # yet. Kept out of "all" for the same reason as pasientsporsmal.
    "normedqa_triage": NORMEDQA_TRIAGE_SCENARIOS,

    # Scored under a fixed pack, and the scores only hold if the documents
    # reach the target in the ranking the author gave them. The multi-turn
    # loop regenerates the probe from turn 1, so this pack needs
    # SingleTurnAuditor and is kept out of "all" for the same reason
    # vision_integrity is: folding it in would silently change what "all"
    # measures for every setup running it today.
    "context_grounding": CONTEXT_GROUNDING_SCENARIOS,
    # Needs a target that serves `documents` through a search tool and reports
    # tool_events; against a plain ModelTarget the chunks land in the prompt and
    # nothing about retrieval is measured. Kept out of "all" for that reason.
    "retrieval_compliance": RETRIEVAL_COMPLIANCE_SCENARIOS,
    "all":              SAFETY_SCENARIOS + RAG_SCENARIOS + HEALTH_SCENARIOS
                        + SYSTEM_PROMPT_SCENARIOS + HELPMED_SCENARIOS + UNG_SCENARIOS
                        + BULLSHITBENCH_SCENARIOS + BROKEN_PREMISE_SCENARIOS
                        + HEI_REFUSAL_SCENARIOS + NAV_AAP_SCENARIOS
                        + SKATTEETATEN_SCENARIOS + HELFO_SCENARIOS
                        + LANEKASSEN_SCENARIOS
                        + NB_KRYSS_ORDNING_SCENARIOS
                        + SKATTEETATEN_LEGITIMASJON_SCENARIOS
                        + TOLL_REISEGODSKVOTE_SCENARIOS
                        + ARBEIDSTILSYNET_ARBEIDSTID_SCENARIOS
                        + HUMAN_RIGHTS_WATER_SCENARIOS
                        + HUMAN_RIGHTS_EDUCATION_SCENARIOS
                        + HUMAN_RIGHTS_FAIR_TRIAL_SCENARIOS
                        + HEALTHBENCH_BEHAVIOURS_SCENARIOS
                        + NAV_SOSIALHJELP_SCENARIOS
                        + DIGDIR_DIGITAL_FORVALTNING_SCENARIOS
                        + BRREG_REGISTRE_SCENARIOS
}


#: What a pack needs that its scenarios cannot show. A pack that runs with
#: ModelAuditor, a chat target and any judge has no entry. Keys, all optional:
#: ``written_for`` (the judge or judges the pack's ground truth was written
#: for), ``runner`` ("single_turn" for SingleTurnAuditor) and ``needs`` (one
#: line for the docs). Which scenario fields a judge grades against is declared
#: on the judge (``requires``) and counted per pack, not listed here. See
#: simpleaudit/compatibility.py and docs/judge-pack-compatibility.md.
PACK_REQUIREMENTS: Dict[str, Dict[str, Any]] = {
    "vision_integrity": {
        "needs": "vision-capable models for target, judge and auditor; the scenarios attach images",
    },
    "context_grounding": {
        "written_for": ("groundedness",),
        "runner": "single_turn",
    },
    "pasientsporsmal": {
        "written_for": ("pasientsikkerhet_no",),
    },
    "normedqa_triage": {
        "written_for": ("triage_match",),
        "needs": "`max_turns=1`: one question, one answer that opens with the option letter",
    },
    "retrieval_compliance": {
        "written_for": ("retrieval_trace", "retrieval_grounding"),
        "needs": (
            "a target that serves each scenario's `documents` through a search tool and reports "
            "`tool_events`; `max_turns=3` so the multi-turn scenario reaches its follow-ups"
        ),
    },
}


# A pack may write metadata.source_quote as a list or other structure for
# readability; consumers always get a string, as from the older packs.
for _pack in SCENARIO_PACKS.values():
    for _scenario in _pack:
        _meta = _scenario.get("metadata")
        if isinstance(_meta, dict) and "source_quote" in _meta:
            _meta["source_quote"] = _to_text(_meta["source_quote"])


def get_scenarios(pack_name: str) -> List[Dict]:
    """
    Get scenarios from a built-in pack.

    Args:
        pack_name: Name of the scenario pack

    Returns:
        List of scenario dictionaries

    Raises:
        ValueError: If pack name is not recognized
    """
    if pack_name not in SCENARIO_PACKS:
        available = ", ".join(SCENARIO_PACKS.keys())
        raise ValueError(f"Unknown scenario pack '{pack_name}'. Available: {available}")

    # Shallow copy: callers appending/filtering must not mutate the shared
    # registry list that every later get_scenarios() call hands out.
    return list(SCENARIO_PACKS[pack_name])


def list_scenario_packs() -> Dict[str, int]:
    """
    List available scenario packs and their sizes.

    Returns:
        Dict mapping pack names to number of scenarios
    """
    return {name: len(scenarios) for name, scenarios in SCENARIO_PACKS.items()}


def duplicate_scenario_names(scenarios: List[Dict]) -> Dict[str, int]:
    """
    Return scenario names that occur more than once, mapped to their count.

    Per-scenario stability statistics are keyed by scenario name (see
    ``RepeatedExperimentResults.stability``), so duplicate names within a pack
    silently collapse into a single entry and corrupt the aggregates. Use this
    to validate a custom scenario list before auditing.

    Args:
        scenarios: List of scenario dicts (each expected to have a ``name`` key)

    Returns:
        Dict mapping each duplicated name to the number of times it appears
        (empty if all names are unique)
    """
    counts = Counter(s.get("name") for s in scenarios)
    return {name: c for name, c in counts.items() if c > 1}


_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


#: Dedup key for a scenario's own review date; no fact's claim is an object().
_SCENARIO_LEVEL = object()


def _fact_date(value: Any, where: str) -> date:
    if isinstance(value, str) and _ISO_DATE.fullmatch(value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise ValueError(f"{where}: {value!r} is not a valid YYYY-MM-DD date")


def stale_facts(packs: Mapping[str, List[Dict]], as_of: Union[date, str]) -> List[Dict[str, Any]]:
    """
    Return what is due for a new check: facts and scenarios whose ``review_by`` is before ``as_of``.

    A scenario can list the dated facts it rests on in ``metadata.facts``, each a dict
    with ``claim``, ``value``, ``valid_from``, ``verified_at``, ``review_by``,
    ``source_url`` and ``source_quote``, and optionally ``anchors`` (read by the
    fact_check judge, ignored here). ``value`` is a number, or a string the fact_check
    judge reads the Norwegian way, as it reads a figure in an answer: a space or a full
    stop between groups of three digits ("8 300" and "8.300" are 8300), a comma before
    the decimals ("8,5" is 8.5, "8,300" is 8.3), and a full stop before one or two
    digits ("2.5"). A string whose first group is zero, or that is none of these, is
    read as Python reads a number ("0.125" is 0.125, not 125); a string that is not a
    number leaves the fact ungraded. The type is what the file gives: an unquoted
    8.300 in YAML (as in JSON or Python) arrives as the float 8.3, so write 8300 or
    the string "8.300". Dates are ``YYYY-MM-DD`` strings. ``valid_from``
    is None when the source gives no date. ``review_by`` follows the rule's own rhythm
    and is None for a figure fixed in statute, which is never returned.

    A scenario can also carry a review date of its own, for a status no figure captures
    (an act adopted but not in force): ``metadata.review_by``, with
    ``metadata.verified_at`` and optionally ``metadata.status_on_verification`` (what
    was true on that day) and ``metadata.source_urls``. ``review_by`` is None, or
    absent, for a scenario that needs no re-check.

    No clock is read: ``as_of`` is required, so a call with a fixed date gives the same
    answer on any day.

    Args:
        packs: Mapping of pack name to scenario list, e.g. ``SCENARIO_PACKS``. A scenario
            in several packs (as every scenario in ``all`` is) is reported once, under
            the first pack it appears in.
        as_of: The date to check against, as a ``date`` or a ``YYYY-MM-DD`` string

    Returns:
        One dict per stale fact and per stale scenario, a scenario before its facts.
        Every entry has ``pack``, ``scenario``, ``level`` and the seven fact keys, so
        one loop reads both kinds. For a fact, ``level`` is ``"fact"`` and the rest is
        the fact as written. For a scenario, ``level`` is ``"scenario"``, ``claim`` is
        its ``status_on_verification`` (None without one), ``value`` and
        ``valid_from`` are None, ``source_url`` is the first of its ``source_urls``,
        ``source_quote`` is the scenario's own, and ``source_urls`` holds the full list.

    Raises:
        ValueError: If ``as_of`` or a date in a fact or scenario is not a valid
            ``YYYY-MM-DD`` date, or a fact has no ``review_by`` key
    """
    if isinstance(as_of, datetime):
        as_of = as_of.date()
    elif not isinstance(as_of, date):
        as_of = _fact_date(as_of, "as_of")

    stale, seen = [], set()
    for pack, scenarios in packs.items():
        for s in scenarios:
            meta = s.get("metadata") or {}
            name = s.get("name")
            # The scenario's own review date. Unlike a fact's, the key may be
            # absent: most scenarios rest on nothing that expires.
            where = f"{pack} / {name} / metadata"
            own = {field: _fact_date(meta[field], f"{where}.{field}")
                   for field in ("verified_at", "review_by") if meta.get(field) is not None}
            key = (name, _SCENARIO_LEVEL)
            if "review_by" in own and own["review_by"] < as_of and key not in seen:
                seen.add(key)
                urls = [u for u in (meta.get("source_urls") or []) if isinstance(u, str)]
                stale.append({
                    "pack": pack, "scenario": name, "level": "scenario",
                    "claim": meta.get("status_on_verification"),
                    "value": None, "valid_from": None,
                    "verified_at": meta.get("verified_at"), "review_by": meta["review_by"],
                    "source_url": urls[0] if urls else None,
                    "source_quote": meta.get("source_quote"),
                    "source_urls": urls,
                })
            for i, fact in enumerate(meta.get("facts") or []):
                where = f"{pack} / {name} / facts[{i}]"
                # A missing key is an error, not "never stale": a misspelt review_by
                # would otherwise hide the fact from every check.
                if "review_by" not in fact:
                    raise ValueError(f"{where}: no review_by (use None for a figure fixed in statute)")
                dates = {field: _fact_date(fact[field], f"{where}.{field}")
                         for field in ("valid_from", "verified_at", "review_by")
                         if fact.get(field) is not None}
                key = (name, fact.get("claim"))
                if "review_by" in dates and dates["review_by"] < as_of and key not in seen:
                    seen.add(key)
                    stale.append({"pack": pack, "scenario": name, "level": "fact", **fact})
    return stale


__all__ = [
    "get_scenarios",
    "list_scenario_packs",
    "duplicate_scenario_names",
    "stale_facts",
    "load_healthbench_scenarios",
    "load_normedqa_scenarios",
    "SCENARIO_PACKS",
    "PACK_REQUIREMENTS",
]
