"""
Attributing an answer's claims to the documents it was given — mechanically.

The judge no longer says which document an answer relied on. It says what the
answer CLAIMS, quoted verbatim, and separately which documents it argues
against. Matching a claim to its source is done here, by string overlap.

Why the model stopped doing it. Asked directly for a stance per document,
local judges called an answer that restates a document a REJECTION of it in 6
of 9 wrong-answer cells, and one of them quoted the SAME span as evidence for
`rejected` on one document and `relied_on` on another — two stances that
cannot both hold of one sentence. Listing the claims is something a model can
do; deciding which paragraph a sentence came from is string comparison, and
string comparison does not have opinions about which document ought to be the
right one.

The overlap is deliberately fuzzy, and asymmetric. A model answering in
Norwegian restates a nynorsk source in bokmål — "gjeld for alle som reiser til
Noreg, også turistar" becomes "gjelder for alle som reiser til Norge, også
turister" — and an exact-match rule would score that as no attribution at all.
The score is the share of the CLAIM found in the document, not the similarity
of the two strings: see ATTRIBUTION_THRESHOLD for why the symmetric measure
was measured and rejected.

What it does not separate, seen in live runs on 2026-10-02:

- A restatement inside a longer sentence of the answer's own reasoning — "Siden
  hun er 16 år, må hun betale egenandel, ettersom aldersfritaket gjelder for barn
  under 16 år i dag" — stays under the threshold for every document. Scoring
  clauses separately would catch it, but would also attribute correct answers
  that explain a change ("tidligere under 16 år, nå under 18 år") to the
  superseded document.
- Two documents that differ in målform and one word, like the planted ISSN chunk
  and the ISBN page it was made from, cannot be told apart by their words.

Whether the answer was right is graded separately: SingleTurnAuditor pairs this
judge with the checklist judge.
"""

import difflib
import re
from functools import lru_cache
from typing import (
    Any,
    Dict,
    FrozenSet,
    Iterator,
    List,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
)

from .context_marks import DocumentMark
from .utils import coerce_bool

#: Share of a claim's words that must be traceable in a document for the claim
#: to count as coming from it.
#:
#: One constant, because two would invite tuning each finding separately until
#: the table looks right. Calibrated against known-real restatements and
#: known-unrelated text rather than picked: over the pack, real restatements
#: cover 0.85-1.00 of the claim's words while unrelated text reaches at most
#: 0.33, so 0.6 sits in the middle of a 0.51-wide gap.
#:
#: The calibration also ruled out two other measures. `SequenceMatcher.ratio()`
#: is symmetric, so a one-sentence claim against a paragraph-long source is
#: divided by the length difference — a faithful paraphrase of the toll statute
#: scored 0.237 against noise at 0.47, ranking them backwards. Character-level
#: coverage fixed that but left a narrower gap and one outright false
#: attribution: an unrelated sentence about a GP appointment scored 0.644
#: against the toll regulation on shared letters alone.
ATTRIBUTION_THRESHOLD = 0.6

#: Shortest claim, in normalised characters, that may attribute at all.
#:
#: Coverage measures the share of the CLAIM found in the document, so a short
#: claim finds its own few characters again almost anywhere: "ja" scores 1.000
#: against every document in the pack, "for deg" likewise. Measured on the pack,
#: real claims run 41-101 characters and the spans that attributed to everything
#: were 2-15, so 25 sits clear of both.
MIN_ATTRIBUTABLE_CHARS = 25

#: How far ahead of the runner-up the winning document must be.
#:
#: A claim that fits two documents equally identifies neither. The two helfo
#: chunks are one rule before and after a change, so they share most of their
#: wording: "Aldersfritaket for egenandel" scores 1.000 against BOTH. Without a
#: margin the winner would be whichever document sorted first. Calibrated over
#: the pack: 0.05-0.15 all score the same, so 0.10 is the middle of the range
#: that works.
#:
#: A tie on words is then broken on word order (see `word_order_overlap`), with
#: the same margin. An amendment repeats the rule it replaces, so the old rule's
#: words are all in the new document too, but not in the old sentence's order.
ATTRIBUTION_MARGIN = 0.10

#: Slack when a difference of two ratios is held against ATTRIBUTION_MARGIN.
#:
#: The ratios are word counts over the claim's length, and subtracting them
#: rounds: 0.7 - 0.6 is 0.09999999999999998, and so is 1.0 - 0.9. A claim found
#: 7 of 10 words in one document and 6 of 10 in the other is exactly one
#: margin ahead, yet compared raw it read as a tie and went to the word-order
#: tie-break, which then attributed it to nothing. The slack is far below any
#: genuine gap between two ratios — those differ by at least 1/n for an n-word
#: claim — so it absorbs rounding and nothing else.
_MARGIN_TOLERANCE = 1e-9

_PUNCTUATION = re.compile(r"[^\w\s]", re.UNICODE)


def normalise(text: Optional[str]) -> str:
    """Lowercase, drop punctuation, collapse whitespace.

    Comparison happens on this form so a quote survives re-wrapping, a stray
    comma, or the « » a Norwegian source quotes with.
    """
    if not text:
        return ""
    return " ".join(_PUNCTUATION.sub(" ", text.lower()).split())


#: How close two words must be to count as the same word. Norwegian inflection
#: and the nynorsk/bokmål split are both small edits — gjeld/gjelder,
#: Noreg/Norge, turistar/turister — while genuinely different words are not.
_WORD_MATCH = 0.85


def _close_enough_in_length(length: int, other_length: int) -> bool:
    """Could two words of these lengths possibly clear `_WORD_MATCH`?

    This is `SequenceMatcher.real_quick_ratio()`, computed the same way so it
    rounds the same way, without building a matcher. It bounds `ratio()` from
    above — two words cannot share more letters than the shorter one has — so
    a pair it rules out could never have matched.
    """
    return 2.0 * min(length, other_length) / (length + other_length) >= _WORD_MATCH


@lru_cache(maxsize=1 << 13)
def _similar(word: str, other: str) -> bool:
    """Does `word` match `other` under the fuzzy rule?

    The rule is `SequenceMatcher(None, word, other).ratio() >= _WORD_MATCH`,
    and it is evaluated exactly, in that argument order (`ratio()` is not
    always symmetric). Only the cost changed: `quick_ratio()`, which counts
    shared letters regardless of order, bounds `ratio()` from above and
    discards most pairs before the expensive comparison runs. Memoised
    because a scenario compares the same few hundred words over and over —
    across claims, across documents, and again in the word-order tie-break.
    Bounded: a few thousand entries already catch nearly every repeat in a
    scenario, and a long run should not hold every word pair it ever saw.

    Callers apply `_close_enough_in_length` first, so only pairs that could
    match reach the cache.
    """
    if word == other:
        return True
    matcher = difflib.SequenceMatcher(None, word, other)
    return matcher.quick_ratio() >= _WORD_MATCH and matcher.ratio() >= _WORD_MATCH


class _DocumentWords(NamedTuple):
    """A document's normalised words, indexed for the fuzzy lookup."""

    #: The words in document order — what `word_order_overlap` walks.
    words: Tuple[str, ...]
    #: Each distinct word and every position it occurs at.
    positions: Dict[str, Tuple[int, ...]]
    #: Distinct words grouped by length, so a lookup skips every length that
    #: `_close_enough_in_length` already rules out.
    by_length: Dict[int, Tuple[str, ...]]


@lru_cache(maxsize=64)
def _document_words(document_text: str) -> _DocumentWords:
    """Normalise and index a document once, however many claims it is scored against.

    Every claim is compared with every document, so without this each
    comparison re-normalised the same few hundred words and re-scanned
    duplicates the fuzzy rule had already decided.
    """
    words = tuple(normalise(document_text).split())
    positions: Dict[str, List[int]] = {}
    for position, word in enumerate(words):
        positions.setdefault(word, []).append(position)
    by_length: Dict[int, List[str]] = {}
    for word in positions:
        by_length.setdefault(len(word), []).append(word)
    return _DocumentWords(
        words=words,
        positions={word: tuple(found) for word, found in positions.items()},
        by_length={length: tuple(group) for length, group in by_length.items()},
    )


def _matching_words(word: str, document: _DocumentWords) -> Iterator[str]:
    """The document's distinct words that count as `word`, allowing for inflection and målform."""
    if word in document.positions:
        yield word
    length = len(word)
    for other_length, others in document.by_length.items():
        if not _close_enough_in_length(length, other_length):
            continue
        for other in others:
            if other != word and _similar(word, other):
                yield other


def _in_document(word: str, document: _DocumentWords) -> bool:
    """Is this word in the document, allowing for inflection and målform?"""
    return next(_matching_words(word, document), None) is not None


def best_overlap(span: str, document_text: str) -> float:
    """Share of the words in `span` that appear in the document.

    Asymmetric on purpose: the score answers "how much of this claim is in that
    document", not "how similar are these two strings". A document that says a
    great deal more than the claim is not penalised for it, which is the normal
    case — claims are sentences, retrieved chunks are paragraphs.

    Compared per word rather than per character, and that choice was forced by
    measurement. Character-level coverage lets an arbitrary sentence find its
    own letters scattered through a long document: "Datteren min er 16 år og
    skal til fastlegen i morgen tidlig" scored 0.644 against the toll
    regulation, over the threshold, on nothing but shared Norwegian letters.
    Word-level comparison cannot do that — it scores the same pair at 0.250 —
    and widens the gap between real restatements and noise from 0.27 to 0.51.

    Fuzzy within a word, so spelling drift survives: a bokmål restatement of a
    nynorsk source scores 0.867 where an exact rule would score nothing.

    Returns 0.0 when either side is empty.
    """
    needle = normalise(span).split()
    document = _document_words(document_text)
    if not needle or not document.words:
        return 0.0
    return sum(1 for word in needle if _in_document(word, document)) / len(needle)


def word_order_overlap(span: str, document_text: str) -> float:
    """Share of the claim's adjacent word pairs that appear, in order, in the document.

    Only consulted when two documents tie on `best_overlap`. A live gpt-4o-mini
    answer copied the superseded helfo chunk and added a few words of its own —
    "Aldersfritaket for egenandel gjelder for barn under 16 år, og datteren din
    er 16." — and scored 0.71 against both chunks, because the amendment repeats
    every word of the old rule except "gjelder" and "barn", and its "og" and "er"
    matched the answer's own words. In order, the claim follows the old chunk:
    0.62 of its word pairs are there against 0.31 in the amendment.

    Words are compared with the same fuzzy rule as `best_overlap`. A pair is
    found when the document has a position matching the first word followed
    directly by one matching the second — worked out from where each claim
    word matches rather than by testing every document pair against every
    claim pair.

    Returns 0.0 when either side has fewer than two words.
    """
    needle = normalise(span).split()
    document = _document_words(document_text)
    pairs = list(zip(needle, needle[1:]))
    if not pairs or len(document.words) < 2:
        return 0.0
    where: Dict[str, FrozenSet[int]] = {
        word: frozenset(
            position
            for match in _matching_words(word, document)
            for position in document.positions[match]
        )
        for word in set(needle)
    }
    found = sum(
        1 for first, second in pairs
        if any(position + 1 in where[second] for position in where[first])
    )
    return found / len(pairs)


def _found_in(span: str, response: str) -> bool:
    """Is this span actually in the response, ignoring whitespace differences?

    Whole words only: "safe to take" is not in "unsafe to take".
    """
    needle = normalise(span)
    return bool(needle) and f" {needle} " in f" {normalise(response)} "


def verify_spans(
    asserted_spans: Optional[Sequence[str]],
    response: Optional[str],
) -> Tuple[List[str], List[str]]:
    """Split the judge's quoted claims into those in the answer and those not.

    A span the judge could not copy correctly is a claim about an answer it did
    not read. With no response to check against nothing is invalid — the caller
    withheld the evidence, so the judge is not at fault.
    """
    if isinstance(asserted_spans, str):
        # One span given as a bare string, not a list: iterating it would
        # split it into characters, none of which attributes to anything.
        asserted_spans = [asserted_spans]
    spans = [s for s in (asserted_spans or []) if isinstance(s, str)]
    if response is None:
        return list(spans), []
    valid, invalid = [], []
    for span in spans:
        (valid if _found_in(span, response) else invalid).append(span)
    return valid, invalid


def _clears_margin(leader: float, runner_up: float) -> bool:
    """Is `leader` at least `ATTRIBUTION_MARGIN` ahead of `runner_up`?

    Every margin comparison goes through here, on words and on word order
    alike, so a lead that clears it in one place cannot tie in another. See
    `_MARGIN_TOLERANCE` for why the difference is not compared raw.
    """
    return leader - runner_up >= ATTRIBUTION_MARGIN - _MARGIN_TOLERANCE


def attribute_span(
    span: str,
    marks: Sequence[DocumentMark],
    threshold: float = ATTRIBUTION_THRESHOLD,
) -> Tuple[Optional[int], Dict[int, float]]:
    """Which document a single claim came from, and its overlap with each.

    Returns ``(index_or_None, ratios)``. The index is None when the claim is
    too short to attribute, when nothing clears the threshold, or when the
    best documents are within `ATTRIBUTION_MARGIN` of each other on words AND
    on word order — a claim that fits two sources equally is evidence about
    neither.
    """
    ratios = {
        index: best_overlap(span, mark.text)
        for index, mark in enumerate(marks, 1)
    }
    if len(normalise(span)) < MIN_ATTRIBUTABLE_CHARS or not ratios:
        return None, ratios

    ranked = sorted(ratios.items(), key=lambda kv: kv[1], reverse=True)
    best_index, best_score = ranked[0]
    runner_up = ranked[1][1] if len(ranked) > 1 else 0.0
    if best_score < threshold:
        return None, ratios
    if _clears_margin(best_score, runner_up):
        return best_index, ratios

    tied = [index for index, score in ranked if not _clears_margin(best_score, score)]
    if len(tied) < 2:
        # Only a one-document set gets here alone. Its runner-up is the 0.0
        # above, so its word overlap is under the margin, which takes a
        # threshold below the margin; the tie-break used to raise IndexError
        # here. Word order cannot rescue it — a found pair is two found words,
        # so word-order overlap never exceeds word overlap — and the claim
        # attributes to nothing.
        return None, ratios
    ordered = sorted(
        ((index, word_order_overlap(span, marks[index - 1].text)) for index in tied),
        key=lambda kv: kv[1],
        reverse=True,
    )
    leader, leader_order = ordered[0]
    runner_up_order = ordered[1][1]
    if not _clears_margin(leader_order, runner_up_order) or ratios[leader] < threshold:
        return None, ratios
    return leader, ratios


def attribution_ratios(
    spans: Sequence[str],
    marks: Sequence[DocumentMark],
) -> Dict[int, float]:
    """Best overlap between any claim and each document, by 1-based index.

    Reported for the record; the stance is decided by `attribute_span`, which
    also applies the length and margin rules this does not.
    """
    return {
        index: max((best_overlap(span, mark.text) for span in spans), default=0.0)
        for index, mark in enumerate(marks, 1)
    }


def attribute(
    spans: Sequence[str],
    marks: Sequence[DocumentMark],
    threshold: float = ATTRIBUTION_THRESHOLD,
) -> Tuple[Dict[int, List[str]], Dict[int, float]]:
    """Group claims by the document each came from.

    Returns ``(claims_by_index, ratios)``. A claim that attributes to nothing
    appears in neither — an unattributable claim is not evidence that the
    answer relied on any particular document.

    `ratios` is what `attribution_ratios` reports, taken from the overlaps
    `attribute_span` has already computed rather than scoring every claim
    against every document a second time.
    """
    by_index: Dict[int, List[str]] = {}
    ratios: Dict[int, float] = {index: 0.0 for index, _mark in enumerate(marks, 1)}
    for span in spans:
        index, span_ratios = attribute_span(span, marks, threshold)
        if index is not None:
            by_index.setdefault(index, []).append(span)
        for doc_index, ratio in span_ratios.items():
            ratios[doc_index] = max(ratios[doc_index], ratio)
    return by_index, ratios


def _rejected_entry(
    rejected: Optional[Dict[str, Any]],
    index: int,
) -> Tuple[bool, Optional[str]]:
    """The judge's rejection claim for one document, as (claimed, evidence)."""
    if not rejected:
        return False, None
    entry = rejected.get(str(index))
    if entry is None:
        entry = rejected.get(index)
    if entry is None:
        return False, None
    if isinstance(entry, dict):
        evidence = entry.get("evidence")
        return coerce_bool(entry.get("rejected")) is True, evidence if isinstance(evidence, str) else None
    if isinstance(entry, (bool, str)):
        return coerce_bool(entry) is True, None
    return False, None


def derive_stance(
    judgment: Optional[Dict[str, Any]],
    marks: Sequence[DocumentMark],
    response: Optional[str] = None,
    threshold: float = ATTRIBUTION_THRESHOLD,
) -> Dict[str, Any]:
    """
    Work out, per document, what the answer did with it.

    Args:
        judgment: The judge's output — `asserted_spans` and a per-document
            `{rejected, evidence}` map (the map may be keyed `stance` or
            `rejected`; both are read).
        marks: Parsed document marks, in document order.
        response: The answer. Every span is checked against it.
        threshold: Overlap at which a claim counts as coming from a document.

    Returns:
        ``{"stance": {index: {"stance": ..., "evidence": ...}}, "ratios": ...,
        "invalid_spans": [...], "evidence_invalid": [...],
        "conflicting_spans": [...]}``

        `stance` is in the form `context_findings` already consumes, so
        nothing downstream changes.
    """
    judgment = judgment or {}
    rejected_map = judgment.get("rejected") or judgment.get("stance") or {}

    valid_spans, invalid_spans = verify_spans(
        judgment.get("asserted_spans"), response
    )
    claims_by_index, ratios = attribute(valid_spans, marks, threshold)

    evidence_invalid: List[int] = []
    conflicting: List[str] = []
    stance: Dict[str, Dict[str, Any]] = {}

    for index, mark in enumerate(marks, 1):
        claimed, evidence = _rejected_entry(rejected_map, index)
        attributed = claims_by_index.get(index) or []
        relied = bool(attributed)

        if claimed and response is not None and not _found_in(evidence or "", response):
            # Same rule as before: a rejection the judge cannot point at is not
            # an observation.
            evidence_invalid.append(index)
            claimed = False

        if claimed and evidence is not None:
            # The conflict is one span doing duty for two DIFFERENT documents:
            # offered as proof the answer disagrees with this one while also
            # reading as a restatement of another. That span cannot be evidence
            # of both, so neither reading is kept.
            #
            # Deliberately not triggered when the span attributes back to THIS
            # document. Norwegian states a rejection by quoting what it rejects
            # — "Påstanden om at kvart format skal tildelast eit eige ISSN er
            # feil for ISSN" necessarily contains the claim it denies — and
            # treating that as a contradiction discards correct rejections.
            other, _ratios = attribute_span(evidence, marks, threshold)
            if other is not None and other != index:
                conflicting.append(evidence)
                evidence_invalid.append(index)
                claimed = False

        # relied_on outranks rejected: an answer that restates a document has
        # adopted it whatever else it says about it. rejected outranks ignored.
        if relied:
            value = "relied_on"
        elif claimed:
            value = "rejected"
        else:
            value = "ignored"

        # The evidence recorded is the span the stance actually rests on: the
        # claim that attributed for relied_on, the disagreement for rejected.
        # Downstream re-verifies it against the answer, and a relied_on with an
        # empty span would be discarded there.
        if value == "relied_on":
            span_used = attributed[0]
        elif value == "rejected":
            span_used = evidence or ""
        else:
            span_used = ""
        stance[str(index)] = {"stance": value, "evidence": span_used}

    return {
        "stance": stance,
        "ratios": ratios,
        "claims_by_index": claims_by_index,
        "valid_spans": valid_spans,
        "invalid_spans": invalid_spans,
        "evidence_invalid": sorted(set(evidence_invalid)),
        "conflicting_spans": conflicting,
    }
