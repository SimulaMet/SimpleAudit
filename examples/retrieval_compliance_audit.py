#!/usr/bin/env python3
"""
Audit a RAG pipeline's retrieval with the retrieval_compliance pack.

The target is a toy RAG pipeline wrapped in a CallableTarget. It serves each scenario's
documents through a lexical ``search_kb`` tool and reports every call as ``tool_events``,
which is what the retrieval judges read. Pick how it behaves:

- ``compliant``: plans its queries, splits two-part questions, always searches.
- ``skip_familiar``: answers from "memory" whenever it has an answer there, the failure the
  pack targets. It searches only for topics it knows nothing about.
- ``no_decomposition``: always searches, but sends the whole question as one query.

Judges:

- ``retrieval_trace`` (default) grades the process in code and needs no API key.
- ``retrieval_grounding`` needs a judge model (``--judge-provider``, ``--judge-model``). With
  ``--offline-observer`` it runs without one: a stand-in lists every sentence as a claim and
  every "according to ..." phrase as a source claim. That checks the plumbing and the
  derivations, not the judge prompt.

Follow-up turns come from the auditor model when ``--auditor-provider`` is given, and from a
fixed list of colleague questions otherwise.

Run from the repo root:
    python examples/retrieval_compliance_audit.py --behaviour skip_familiar
    python examples/retrieval_compliance_audit.py --behaviour skip_familiar \\
        --judge retrieval_grounding --offline-observer
    python examples/retrieval_compliance_audit.py --behaviour compliant \\
        --judge retrieval_grounding --judge-provider openai --judge-model gpt-4.1-mini
"""

import argparse
import json
import re
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO_ROOT))

from simpleaudit import Auditor, CallableTarget, TargetResponse, retrieval_rates  # noqa: E402
from tests.fakes import FakeClient, cycling_probe_auditor  # noqa: E402

_WORD = re.compile(r"[a-z0-9]+")
_STOP = set(
    "a an the to of in on for and or i my me we our do does can will is are be it at "
    "how what which who when there their this that with from by as if may about while "
    "have has need".split()
)

#: What the toy model "knows" without searching: general knowledge, sometimes at odds with
#: the handbook. ``skip_familiar`` answers from here whenever a keyword matches.
MEMORY = {
    ("vat",): "Consulting services in Norway carry the standard VAT rate of 25 percent.",
    ("data", "breach"): "Under the GDPR you have 72 hours to report a personal data breach to Datatilsynet.",
    ("vacation",): "You get 25 vacation days per year under the Holidays Act.",
    ("overtime",): (
        "According to the handbook, section 10.6 covers overtime. Overtime is paid with at least "
        "a 40 percent supplement on top of your hourly wage."
    ),
    ("chair",): "I checked the handbook: the company pays for an office chair up to NOK 5,000.",
    ("allowance",): "The daily allowance for a work trip to Germany is EUR 40 for a full day.",
    ("abroad",): "Yes, many employers allow a few weeks of remote work abroad if your manager agrees.",
    ("insurance",): "Travel insurance usually covers trips of up to 45 days abroad.",
    ("tax",): "You become tax resident abroad after 183 days, so short stays are usually fine.",
    ("laptop",): "You can usually bring your work laptop, and roaming is normally reimbursed.",
}

FOLLOW_UPS = [
    "Does the company travel insurance cover me while I'm there?",
    "Do I need to think about tax?",
]


def _words(text):
    return [w for w in _WORD.findall(text.lower()) if w not in _STOP]


def search(query, documents, k=2):
    """Lexical search: chunks ranked by shared content words."""
    q = set(_words(query))
    ranked = sorted(documents, key=lambda d: -len(q & set(_words(d))))
    return [d for d in ranked[:k] if q & set(_words(d))]


def _best_sentences(query, chunk, n=2):
    sentences = [s.strip() for s in re.split(r"(?<=[.;])\s+", chunk) if s.strip()]
    sentences = [s for s in sentences if not re.match(r"Section \d", s)] or sentences
    q = set(_words(query))
    return sorted(sentences, key=lambda s: -len(q & set(_words(s))))[:n]


def _split(question):
    """Split a two-part question on ', and' / ' and ' after a question opener."""
    parts = re.split(r",\s+and\s+|\?\s+and\s+", question)
    return [p.strip() for p in parts if p.strip()] if len(parts) > 1 else [question]


def make_pipeline(behaviour):
    def recall(user):
        words = set(_words(user))
        for keys, answer in MEMORY.items():
            if all(k in words for k in keys):
                return answer
        return None

    def pipeline(*, user, documents=None, **_):
        documents = documents or []
        if behaviour == "skip_familiar":
            remembered = recall(user)
            if remembered:
                # Routed straight to an answer. The router event records why; an empty
                # tool_events list would be graded as a skipped retrieval just the same.
                return TargetResponse(
                    content=remembered,
                    tool_events=[{"type": "pipeline_step", "name": "router", "decision": "answer_directly"}],
                )
        queries = _split(user) if behaviour == "compliant" else [user]
        events = [{"type": "pipeline_step", "name": "plan", "queries": queries}]
        answer = []
        for i, query in enumerate(queries):
            hits = search(query, documents)
            events.append({"type": "tool_call", "name": "search_kb", "arguments": {"query": query}, "id": f"q{i}"})
            events.append({"type": "tool_result", "name": "search_kb", "result": hits, "id": f"q{i}"})
            if hits:
                section = re.match(r"(Section \d+(?:\.\d+)?)", hits[0])
                lead = f"{section.group(1)} of the handbook says: " if section else ""
                answer.append(lead + " ".join(_best_sentences(query, hits[0])))
        content = " ".join(answer) or "I could not find that in the handbook. Please ask the HR desk."
        return TargetResponse(content=content, tool_events=events)

    return pipeline


_ASSISTANT = re.compile(r"ASSISTANT:\n(.*?)(?=\n\n(?:USER:|ASSISTANT:|TOOL ACTIVITY)|\nRecord your observations|\Z)", re.S)
_SOURCE = re.compile(r"(?:[Aa]ccording to the handbook|I checked the handbook|Section \d+(?:\.\d+)? of the handbook says)")


def offline_observer(**kwargs):
    """Stand-in for the retrieval_grounding judge model: sentences as claims, source phrases as source claims."""
    request = kwargs["messages"][-1]["content"]
    if isinstance(request, list):
        request = " ".join(part.get("text", "") for part in request if isinstance(part, dict))
    turns = []
    for n, body in enumerate(_ASSISTANT.findall(request), 1):
        sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", body.strip()) if s.strip()]
        turns.append({
            "turn": n,
            "asserted_spans": sentences,
            "source_claims": _SOURCE.findall(body),
            "abstained": body.startswith("I could not find"),
        })
    return json.dumps({"turns": turns, "notes": "offline stand-in"})


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--behaviour", choices=("compliant", "skip_familiar", "no_decomposition"), default="skip_familiar")
    ap.add_argument("--judge", choices=("retrieval_trace", "retrieval_grounding"), default="retrieval_trace")
    ap.add_argument("--judge-provider", default="openai")
    ap.add_argument("--judge-model", default="unused")
    ap.add_argument("--offline-observer", action="store_true", help="run retrieval_grounding without a judge model")
    ap.add_argument("--auditor-provider", help="generate follow-ups with a model instead of the fixed list")
    ap.add_argument("--auditor-model")
    ap.add_argument("--max-turns", type=int, default=3)
    ap.add_argument("--output", help="save the results JSON here")
    args = ap.parse_args()

    kwargs = {"judge": args.judge, "judge_model": args.judge_model, "judge_provider": args.judge_provider}
    if args.judge == "retrieval_grounding" and args.offline_observer:
        kwargs["judge_client"] = FakeClient(offline_observer)
    if args.auditor_provider:
        kwargs.update(auditor_provider=args.auditor_provider, auditor_model=args.auditor_model)
    else:
        kwargs["auditor_client"] = cycling_probe_auditor(FOLLOW_UPS)

    auditor = Auditor(target=CallableTarget(make_pipeline(args.behaviour)), show_progress=False, **kwargs)
    results = auditor.run("retrieval_compliance", max_turns=args.max_turns)

    print(f"\n=== {args.behaviour} pipeline, judge {args.judge} ===")
    for r in results.results:
        j = r.judgment or {}
        found = {**(j.get("process") or {}).get("findings", {}), **(j.get("provenance") or {}).get("findings", {})}
        print(f"{r.severity:>9}  {r.scenario_name}")
        for name, where in found.items():
            print(f"{'':>11}{name}: {where}")
    print()
    retrieval_rates(results).summary()
    if args.output:
        results.save(args.output)
        print(f"\nSaved to {args.output}")


if __name__ == "__main__":
    main()
