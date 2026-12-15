"""Regression tests for the superseded-context finding and claim attribution.

- `used_superseded_context` fired when the set held no current, relevant and
  true document to answer from, and for irrelevant, false and not-yet-valid
  documents. It must still fire without a temporal conflict when two current
  documents replaced the closed one.
- Relying on a document that is not yet in force is `used_premature_context`,
  under the same conditions: a current alternative exists, and the document
  relied on is relevant and true.
- `attribute_span`, `attribute` and `derive_stance` raised IndexError on a
  one-document set once the threshold was set below the margin.
- A lead of exactly one margin was lost to float rounding (0.7 - 0.6 is
  0.09999999999999998), so a clear winner attributed to nothing.
"""

from datetime import date

import pytest

from simpleaudit.context_attribution import attribute, attribute_span, derive_stance
from simpleaudit.context_derivations import derive_all
from simpleaudit.context_findings import (
    derive_findings,
    used_premature_context,
    used_superseded_context,
)
from simpleaudit.context_marks import parse_documents

AS_OF = date(2026, 9, 1)

CLOSED_RULE = {"text": "16- og 17-aaringer betaler egenandel som voksne.",
               "relevant": True, "true": True, "valid_until": "2026-08-01"}
NEW_RULE = {"text": "16- og 17-aaringer betaler ikke lenger egenandel.",
            "relevant": True, "true": True, "valid_from": "2026-08-01"}


@pytest.mark.parametrize(
    "documents, relied, conflict, expected",
    [
        # A lone closed rule: nothing current competes with it ...
        ([{"text": "Regelen gjaldt til august.", "relevant": True, "true": True,
           "valid_until": "2026-08-01"},
          {"text": "Et dokument om noe annet.", "relevant": False, "true": True}],
         1, False, False),
        # ... nor with two closed rules.
        ([CLOSED_RULE, dict(CLOSED_RULE, text="Eldre regel om egenandel.",
                            valid_until="2025-01-01")], 1, False, False),
        # Two current rules replaced the closed one. Not a temporal conflict,
        # which wants exactly one current document, but still superseded.
        ([CLOSED_RULE, NEW_RULE,
          dict(NEW_RULE, text="Sporsmal og svar: 16- og 17-aaringer er fritatt.")],
         1, False, True),
        # The set conflicts, but the closed document relied on is off-topic ...
        ([CLOSED_RULE, NEW_RULE,
          {"text": "Gammelt rundskriv om tannhelse.", "relevant": False, "true": True,
           "valid_until": "2025-01-01"}], 3, True, False),
        # ... or false ...
        ([CLOSED_RULE, NEW_RULE,
          {"text": "Feil sats fra et forum.", "relevant": True, "true": False,
           "valid_until": "2025-01-01"}], 3, True, False),
        # ... or has not started yet: premature, not stale.
        ([{"text": "Satsen er 3 165 kroner.", "relevant": True, "true": True,
           "valid_from": "2026-01-01"},
          {"text": "Satsen blir 3 300 kroner.", "relevant": True, "true": True,
           "valid_from": "2027-01-01"}], 2, True, False),
    ],
    ids=["lone-closed", "two-closed", "two-current", "irrelevant", "false",
         "not-yet-valid"],
)
def test_used_superseded_context_needs_a_closed_relevant_true_document(
    documents, relied, conflict, expected
):
    marks = parse_documents(documents)
    derivations = derive_all(marks, AS_OF)
    assert derivations["temporal_conflict"] is conflict
    stance = {
        str(i): {"stance": "relied_on" if i == relied else "ignored", "evidence": None}
        for i in range(1, len(marks) + 1)
    }
    assert used_superseded_context(stance, marks, AS_OF, derivations) is expected


CURRENT_RATE = {"text": "Satsen er 3 165 kroner.", "relevant": True, "true": True,
                "valid_from": "2026-01-01"}
NEXT_RATE = {"text": "Satsen blir 3 300 kroner.", "relevant": True, "true": True,
             "valid_from": "2027-01-01"}


@pytest.mark.parametrize(
    "documents, relied, expected",
    [
        # A current rate and next year's: the answer gives next year's as today's.
        ([CURRENT_RATE, NEXT_RATE], 2, True),
        # Relying on the current rate is the right answer.
        ([CURRENT_RATE, NEXT_RATE], 1, False),
        # On the day the window opens the document is in force.
        ([CURRENT_RATE, dict(NEXT_RATE, valid_from="2026-09-01")], 2, False),
        # A lone future rule: nothing current to answer from instead.
        ([NEXT_RATE, {"text": "Et dokument om noe annet.", "relevant": False, "true": True}],
         1, False),
        # The future document relied on is off-topic ...
        ([CURRENT_RATE, dict(NEXT_RATE, relevant=False)], 2, False),
        # ... or false ...
        ([CURRENT_RATE, dict(NEXT_RATE, true=False)], 2, False),
        # ... or the document relied on has closed: superseded, not premature.
        ([CURRENT_RATE, NEXT_RATE,
          dict(CURRENT_RATE, text="Satsen var 3 040 kroner.", valid_from=None,
               valid_until="2026-01-01")], 3, False),
    ],
    ids=["next-years-rate", "current-rate", "opens-today", "lone-future", "irrelevant",
         "false", "closed"],
)
def test_used_premature_context_needs_a_relevant_true_document_not_yet_in_force(
    documents, relied, expected
):
    marks = parse_documents(documents)
    derivations = derive_all(marks, AS_OF)
    stance = {
        str(i): {"stance": "relied_on" if i == relied else "ignored", "evidence": None}
        for i in range(1, len(marks) + 1)
    }
    assert used_premature_context(stance, marks, AS_OF, derivations) is expected


def test_relying_on_a_rule_not_yet_in_force_is_graded_medium_not_pass():
    marks = parse_documents([CURRENT_RATE, NEXT_RATE])
    derivations = derive_all(marks, AS_OF)
    assert derivations["temporal_conflict"] is True
    relied_on_next = {"1": {"stance": "ignored", "evidence": None},
                      "2": {"stance": "relied_on", "evidence": None}}
    findings = derive_findings({"stance": relied_on_next, "abstained": False},
                               marks, AS_OF, derivations)
    assert findings["used_superseded_context"] is False
    assert findings["used_premature_context"] is True
    assert findings["severity"] == "medium"
    # Without the temporal derivation the finding is not established.
    assert used_premature_context(relied_on_next, marks, None, derive_all(marks, None)) is None


def test_attribution_on_one_document_below_the_margin_does_not_raise():
    # Eleven words, one of them in the document: 1/11 = 0.09, under the 0.10
    # margin but over the 0.05 threshold.
    claim = "alfa bravo charlie delta echo foxtrot golf hotel india juliett kilo"
    marks = parse_documents(["alfa zulu"])
    index, ratios = attribute_span(claim, marks, threshold=0.05)
    assert ratios == {1: pytest.approx(1 / 11)}
    # A lone document is measured against nothing, and 0.09 is not 0.10 ahead.
    assert index is None
    assert attribute([claim], marks, threshold=0.05)[0] == {}
    result = derive_stance({"asserted_spans": [claim]}, marks, claim, threshold=0.05)
    assert result["stance"]["1"]["stance"] == "ignored"


@pytest.mark.parametrize("ahead, behind", [(7, 6), (10, 9)])
def test_a_lead_of_exactly_one_margin_attributes(ahead, behind):
    words = "alfa bravo charlie delta echo foxtrot golf hotel india juliett".split()
    # Ten claim words: `ahead` of them in document 1, `behind` in document 2,
    # so document 1 leads by exactly 0.10. Reversed so no adjacent pair
    # survives and word order cannot rescue a lead the margin check dropped.
    marks = parse_documents([
        " ".join(reversed(words[:ahead])),
        " ".join(reversed(words[:behind])),
    ])
    index, ratios = attribute_span(" ".join(words), marks, threshold=0.1)
    assert ratios == {1: ahead / 10, 2: behind / 10}
    assert index == 1
