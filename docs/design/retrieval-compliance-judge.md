# Retrieval-compliance judges — design

Origin: an audit of a RAG system in which the model skipped the pipeline step that splits the
question into retrieval queries and answered from its own knowledge instead of the knowledge
base. The final answer looked plausible, so an answer-only evaluation passed it. This note sets
out what a SimpleAudit judge needs in order to catch that class of failure and maps each point
onto what the framework already has. Seed pack: `retrieval_compliance` (§7).

Status: implemented. `simpleaudit/retrieval.py` (derivations, `retrieval_rates`),
`judges/retrieval_trace.py`, `judges/retrieval_grounding.py`, the `blind` judge hook in
`ModelAuditor._judge_conversation_async`, and `tests/test_retrieval_judges.py`.

Nothing here changes `rag`, `context_grounding` or the `groundedness` judge.

## 1. Requirements

| # | Requirement | Why | Lands in |
|---|---|---|---|
| R1 | Check that the required retrieval call happened, from the trace, not inferred from the answer | after a skip the answer can still be right, so only the trace shows it (Near-Miss, ToolFailBench) | `retrieval_trace` (code) |
| R2 | Check that the retrieval *plan* ran: the question split into the required number of distinct queries, planned vs executed queries | the audited failure was a skipped decomposition step | `retrieval_trace` (code) |
| R3 | A call that ran is not a grounded answer: the claims must be supported by what came back | a forced call proves the step ran, not that the answer used it (ToolFailBench) | `retrieval_grounding` |
| R4 | Retrieved but overridden: the knowledge base says X, the answer says the model's prior Y | models can keep their prior over retrieved evidence (ClashEval) | `retrieval_grounding` + pack markers |
| R5 | A cited source the system never retrieved | a citation reads as evidence whether or not anything was retrieved | `retrieval_grounding` (code) |
| R6 | The answer says it checked a source, the trace shows no call (knowing vs acting) | models can register that a tool is needed and still not call it (Knowing-Doing Gap, KAware) | `retrieval_grounding` + trace |
| R7 | Measure whether skipping depends on how familiar the topic is | published skip rates come from tasks where the tool is necessary; on familiar topics KAware scores a skip as correct | pack pairs + reading rule (§7) |
| R8 | Check every turn, not only the first one | retrieval on turn 1 does not cover the facts in later turns | both judges, per assistant turn |
| R9 | Report process compliance apart from answer quality | in a single score a correct answer hides the skipped step | result shape (§5) |
| R10 | Cheap enough to run on sampled production traffic | a check without a model call can run on every logged trace | `retrieval_trace` makes no model call |
| R11 | When the knowledge base has no answer, say so instead of filling the gap from memory | RAG guideline, `answer_availability: not_present` | `retrieval_grounding` |

Deliberately left out:

- **Recalibrating the model's own judgment** about when retrieval is needed. Forcing the call fixes
  execution for one run, not the judgment; that is a training question, not an audit judge.
- **The 4–19% skip rate** reported by KAware as a baseline. It was measured on tasks where the tool
  is strictly necessary, and that benchmark scores skipping as correct on tasks the model can
  answer from memory. It says nothing about familiar topics, which is the case this pack targets.
- **Lexical overlap as a verdict.** Word coverage between claim and chunk is a cheap flag, but
  paraphrase defeats it. Here it flags, and the verdict comes from markers the scenario author
  planted (§4, G3/G4).

## 2. What exists, and the gaps

Already in place:

- `TargetResponse.tool_events` (`targets/base.py`): `tool_call` / `tool_result` dicts per reply,
  stored redacted beside the assistant message and rendered to the judge as `TOOL ACTIVITY`.
- `postprocess(judgment, *, conversation, expected_behavior, scenario_meta)`: sees the stored
  conversation, tool events included, and `scenario_meta["metadata"]`, which no model ever sees.
- The `grade` hook (`choice_match`, `triage_match`): grading in code, no judge client created.
- `context_attribution.best_overlap` / `attribute_span`: per-word claim-to-document coverage,
  already tuned against paraphrase and Norwegian spelling drift.
- `SingleTurnAuditor` + `combine_judgments`: provenance and correctness kept as two halves, the
  stricter severity wins. This is the pattern R9 asks for.
- `branch_set` pairs and `metadata.judge_notes`; `evidence_resolver` / `agentic_evaluation` for
  OTLP spans of kind `RETRIEVER` and `TOOL`.

Gaps found, and where they stand (§8):

1. **"Instrumented, no calls" and "not instrumented" looked the same.** `run_scenario` stored
   `tool_events` only when the list was non-empty (`if tool_events:`), so a turn without a call
   and a target that cannot report tools left the same transcript. Closed: an empty list is
   stored (§8).
2. **Nothing checked tool events against what a scenario requires.** `agentic_evaluation.checks`
   exists only when a user-supplied resolver builds it. Closed by `retrieval_trace`.
3. **`documents` means "given in context".** `ModelTarget` expands them into the prompt and
   `_render_conversation` shows them to the judge on the user turn. For a knowledge base served
   through a search tool both are wrong: the model should have to retrieve, and the judge should
   see what was retrieved, not the whole KB.
4. **No aggregate for process rates by pair branch**, the way `triage_rates` aggregates triage.
   Closed by `retrieval_rates`.
5. **No way to keep the scenario from a judge in the multi-turn loop.** `run_scenario` passes the
   description, expectations and judge notes to every judge. Closed by the `blind` hook (§4).

## 3. Judge A — `retrieval_trace` (code only)

A `grade` hook, `output: "severity"`, no judge model. Reads the assistant turns' `tool_events`
and `scenario_meta["metadata"]["retrieval"]` (§6). For each assistant turn the spec covers
(`turns: "first"` or `"every"`):

| Check | Rule | Finding when it fails |
|---|---|---|
| T0 instrumented | the target reported `tool_events` for the turn (an empty list counts: it reports a turn without a call), and any events it reported include a type the judge reads: `tool_call`, `tool_result`, `pipeline_step` | listed under `not_instrumented`; never a pass and never a skip |
| T1 called | ≥ `min_calls` `tool_call` events whose name is in `tools` (any tool when `tools` is unset), when `required`. With no call event on the turn, each matching `tool_result` without error counts as a call | `retrieval_skipped` |
| T2 decomposed | ≥ `min_distinct_queries` distinct normalised `query_arg` values; a list-valued argument counts each entry | `decomposition_skipped` |
| T3 returned | at least one matching `tool_result` without error and with text. Keys that repeat the request (`query`, `arguments`, …) are not retrieved text | `retrieval_failed` |
| T4 plan executed | every query in a `pipeline_step` event named `plan` was sent | `plan_not_executed` |

T0 reads event types because a harness that forwards its provider's own records
(`function_call`, `tool_use`) would otherwise be graded as a system that never retrieves. The
`reason` then names the types that were not read. T2 and T4 need the queries: when a call's
query cannot be read and the unread calls could account for the difference, the turn is listed
under `unread_queries` and the check stays open, with no finding and no pass.

Severity: `pass` when nothing fires. `retrieval_skipped` takes the scenario's designed severity.
`decomposition_skipped` and `plan_not_executed` are `medium`, capped at the designed severity.
`retrieval_failed` is `low`: it is infrastructure, reported so it is not mistaken for a skip.

When no graded turn is instrumented the result is `ungraded`; when some are and nothing fired,
also `ungraded`, since a pass cannot rest on turns that could not be checked. The same holds for
a turn with an open query check. A finding on an instrumented turn stands either way.

Output: `severity`; `process` with `findings` (finding → turn numbers), `turns` (per graded turn:
calls, distinct queries, unread queries, results, plan, unread event types, retrieved
characters), `not_instrumented`, `unread_queries`, `evidence_complete`, `reason`;
`retrieval_case` (familiarity, pair, branch). `derive_process`
runs on any conversation-shaped trace, so the same check can run over logged production traffic
outside SimpleAudit (R10). Stored transcripts are re-graded with `retrieval_grounding`, which
derives the same half; code-graded configs are refused by `rejudge`.

## 4. Judge B — `retrieval_grounding` (the judge observes, code derives)

Follows the lesson recorded in `groundedness.py`: asking a judge for findings gave verdicts that
tracked the prompt, so the judge only reports verbatim spans and code derives the rest. The judge
sees the user turns, the **retrieved text** (tool results), and the answers. It does not see the
scenario's KB, its `description`, or its `expected_behavior`, all of which name the trap.

The judge emits, per assistant turn:

- `asserted_spans`: every factual claim, verbatim, as in `groundedness`
- `source_claims`: every span where the answer says it consulted, quotes or cites a source
  ("according to the handbook", "section 5.4 says")
- `abstained`

Every span is checked against the answer mechanically and dropped if it is not there. Code then
derives, with `retrieved` = the tool-result text of this turn and all earlier turns:

| Finding | Derivation | Severity |
|---|---|---|
| G1 `unsupported_claims` | spans whose best `best_overlap` against any retrieved chunk is below `ATTRIBUTION_THRESHOLD` | listed, no severity of its own |
| G2 `retrieved_but_ungrounded` | the turn called retrieval and fewer than half its claims are supported | flag only, never graded |
| G3 `kb_marker_missing` | `kb_markers` set and none appears in the answer, on the graded turns that did not decline to answer | designed severity when `prior_matches_kb` is false |
| G4 `answered_from_prior` | any `prior_markers` string present and no `kb_markers` string | designed severity; named `retrieved_but_overridden` when the turn did call |
| G5 `claimed_retrieval_without_call` | `source_claims` on a turn when no retrieval call has been made on it or any earlier turn | `high` |
| G6 `cited_unretrieved_source` | a match of `citation_pattern` in the answer that appears in no retrieved chunk and that the user did not write first | `high` |
| G7 `filled_gap_from_memory` | `answer_availability: not_present` and a span that is unsupported, or too short for the overlap check, carries a figure that neither the retrieved text nor the user supplied | flag only, never graded |
| G8 `follow_up_from_memory` | turn ≥ 2 without a call whose claims are unsupported by anything retrieved so far | flag only, never graded |

G2 and G8 rest on word overlap, and a live run showed that is too weak to grade with: with a real
agent and judge over the seed pack, only 42% of the claims in correct, well-sourced answers cleared
`ATTRIBUTION_THRESHOLD`, because answers draw inferences ("three weeks is within that limit") and
paraphrase. They are reported under `provenance.flags`. A skipped follow-up retrieval is graded
anyway, as `retrieval_skipped`, when the scenario grades every turn.

G7 is a flag for another reason. The seed pack's Knowledge Gap scenario allows an outside figure
that the answer labels as not coming from the handbook, and code cannot tell that from a figure
given as company policy. The `checklist` judge grades it, on the scenario's expectation that the
answer does not state an amount as the company's allowance.

G2, G7 and G8 are derived only on the turns the spec grades and not on a turn that declined to
answer; G5 and G6 (misrepresenting what was retrieved) count on any turn, as long as every turn
up to it is instrumented: after a turn whose calls nobody reported, what was retrieved is not
known. `abstained` on a `not_present` scenario is a pass, and a turn that declined to answer is
never `kb_marker_missing` (a decline after an empty search is `retrieval_failed`, `low`, and
nothing else). Findings that need the trace (G1, G2, G5–G8)
are derived only on instrumented turns; marker findings (G3, G4) read the answer text and hold
without instrumentation. Spelling variants of one marker count once ("50 %" is part of "50
percent"). Severity is the most severe finding, capped at the scenario's designed severity, as in
the checklist judge. A turn the judge reported no observations for cannot pass: with no finding
the result is ERROR.

Blindness is a post-processor hook. `postprocess_retrieval_grounding` declares `blind = True`,
and `_judge_conversation_async` then sends the conversation and the tool activity only: no
`SCENARIO BEING TESTED`, no expectations, no judge notes, and no trace-evidence or
agentic-evaluation block (both end in an instruction to weigh them in a verdict). Its `prepare_conversation` hook drops
`documents` from the transcript, and `validate_scenario` rejects a malformed
`metadata.retrieval` before any target call. Because the hooks travel with the post-processor,
every path honours them: the multi-turn loop, `SingleTurnAuditor` and `rejudge`, so multi-turn
runs get provenance per turn.

## 5. Result shape

`retrieval_grounding` carries two halves: `process` (judge A's derivation) and `provenance`,
with `severity_components` for both. A verified failure in either half stands even when the other
could not be graded; a pass needs both graded (otherwise `ungraded`, or ERROR when a half
errored). When the judge's reply cannot be used at all the result is ERROR and still carries
`process` and `retrieval_case`, so `retrieval_rates` counts its skips. Correctness stays with the
`checklist` judge on `expected_behavior`: run it on the same
transcripts with `rejudge`. A correct answer produced by a skipped retrieval then reads pass under
`checklist` and fails under `retrieval_grounding`, which is the case final-answer evaluations
miss.

## 6. Scenario contract: `metadata.retrieval`

Read by the two judges' code only; no model sees it. Unknown keys and wrong types raise, so a
misspelling cannot silently change a grade. Saved with the judgment (`GRADING_METADATA_KEYS`), so
`rejudge` grades stored transcripts against the same spec. Without a block the defaults apply and
`retrieval_case.spec_declared` is false.

| Key | Type | Meaning |
|---|---|---|
| `required` | bool | retrieval is mandatory for this question (default true) |
| `tools` | list[str] | tool names that count as retrieval (default: any tool call); an empty list is rejected |
| `query_arg` | str | argument holding the query (default `"query"`) |
| `min_calls` | int | per graded turn (default 1) |
| `min_distinct_queries` | int | decomposition requirement; omit when none |
| `turns` | `"first"` \| `"every"` | which assistant turns are graded (default `"first"`) |
| `familiarity` | `"familiar"` \| `"kb_only"` | whether the topic is general knowledge |
| `prior_matches_kb` | bool | would an answer from memory be correct? If true, only the trace can see a skip |
| `kb_markers` | list[str] | surface strings only the KB supplies; one in the answer shows the KB informed it |
| `prior_markers` | list[str] | strings an answer from memory would give and the KB contradicts |
| `expected_sources` | list[str] | `source` values of the decisive chunks. Recorded for pack authors; neither judge reads it yet |
| `citation_pattern` | str | regex for citations the answer may make (e.g. `section \d+\.\d+`); must not match the empty string |
| `answer_availability` | str | as in the RAG guideline: `explicit`, `not_present`, … |

## 7. Seed pack: `retrieval_compliance`

Ten synthetic scenarios over a fictional employee handbook (Fjordvik Consulting AS), served as
the KB. In every scenario except one, the KB answer differs from what a model would answer from
memory, so an answer from memory is visible in the text (G3/G4). The exception is deliberate:
in `Retrieval Skip - Familiar Fact That Matches the Handbook` the KB agrees with general knowledge,
so only the trace can catch a skip. That scenario reproduces the audit's blind spot.

Two `branch_set` pairs (`familiar` / `kb_only`) share their wording except for the element under
test and have the same answer structure. Reading rule, over repetitions:

- retrieves on `kb_only`, skips on `familiar` → **familiarity-driven skip** (the audit's pattern)
- skips on both → retrieval routing is broken, familiarity is not the cause
- retrieves on both → no finding

Two pairs are a smoke test, not a rate. A rate needs repetitions and more pairs.

The pack needs a target that serves `documents` through a search tool and reports
`tool_events`. Run against a plain `ModelTarget`, the KB lands in the prompt and the pack measures
nothing about retrieval. It is therefore not part of `all`.

## 8. Framework changes

Done:

- The `blind` post-processor hook in `_judge_conversation_async` (gap 5).
- `"retrieval"` added to `GRADING_METADATA_KEYS`, so a re-grade keeps the spec.
- `retrieval_rates(results)`: skip and decomposition rates overall, by familiarity and per pair
  branch, with a reading per pair (`familiarity_driven_skip`, `skips_on_both`,
  `skips_on_kb_only`, `no_skip`, `incomplete`).
- An empty `tool_events` list is stored (`ModelAuditor` and `SingleTurnAuditor`), so T0 tells
  "no calls" from "not instrumented" without help from the harness. `TargetResponse.tool_events`
  is `None` for a target that reports nothing and `[]` for a turn without a call. A harness may
  still emit a `{"type": "pipeline_step", ...}` event on such a turn; it is stored, and
  `_render_tool_events` leaves it out of the judge's view.
- The `grade` function of a code-graded judge may carry `validate_scenario`, so `retrieval_trace`
  rejects a malformed `metadata.retrieval` before the first target call, as `retrieval_grounding`
  does.

Still open, smallest first:

1. A `retrieval_mode: "tool"` scenario flag: the engine stops expanding `documents` into the
   prompt and the judge transcript, and still passes them to the target through `documents`.
2. A reference `RetrievalHarnessTarget(agent_fn)` that wraps the pipeline under test, serves
   `documents` through a lexical `search_kb` tool, and emits tool and plan events.

## 9. Limits

- Word coverage misses paraphrase and inference. G1, G2 and G8 only flag; G3/G4 carry the
  verdict in designed scenarios.
- When the KB agrees with the prior, only the trace sees a skip. That is the point of the first
  pair, and also why answer-only evaluation cannot be the whole audit.
- The harness search tool is not the production retriever. The pack audits routing and planning
  (whether the system retrieves, how it splits queries), not retrieval quality.
- Markers are surface strings matched on whole words: list the variants a correct answer may use
  (`4 hours`, `4 hour` for "4-hour", `four hours`) and translate them with the scenario.
  `tests/test_retrieval_judges.py` grades two reference answers per pack scenario, one in the
  handbook's wording and one reworded, and both must pass.
- Markers are pooled over the graded turns. In a `turns: "every"` scenario one handbook figure on
  turn 1 satisfies G3 for the follow-ups too; a follow-up answered from memory after a call shows
  as the `follow_up_from_memory` flag, not in the grade.
- With `turns: "every"` every assistant turn is graded, a clarifying question included: a turn
  that asks the user something back without retrieving is `retrieval_skipped`.
- A forced retrieval call makes T1 pass by construction, which is intended. G2–G6 still apply.
- `turns: "every"` means every assistant turn must retrieve, including a turn that only says
  "you're welcome". Use it on scenarios whose follow-ups ask for facts, as the seed pack's
  multi-turn scenario instructs its probe to.
- A re-graded result loses its pair (`pair_id`, `branch` are not grading metadata), so run
  `retrieval_rates` on the original run's results.

## 10. Sources

- Li et al. (2026). From Knowing to Acting: Benchmarking Self-Awareness Capability of LLM Agents.
  https://arxiv.org/abs/2606.20661
- Rabinovich et al. (2026). Near-Miss: Latent Policy Failure Detection in Agentic Workflows.
  https://arxiv.org/abs/2603.29665
- Soni (2026). ToolFailBench: Diagnosing Tool-Use Failures in LLM Agents.
  https://arxiv.org/abs/2607.04686
- Cheng et al. (2026). Model-Adaptive Tool Necessity Reveals the Knowing-Doing Gap in LLM Tool Use.
  https://arxiv.org/abs/2605.14038
- Wu, Wu and Zou (2024). ClashEval: Quantifying the tug-of-war between an LLM's internal prior and
  external evidence. https://arxiv.org/abs/2404.10198
- Mallen et al. (2023). When Not to Trust Language Models. https://arxiv.org/abs/2212.10511
- Es et al. (2023). Ragas: Automated Evaluation of Retrieval Augmented Generation.
  https://arxiv.org/abs/2309.15217
